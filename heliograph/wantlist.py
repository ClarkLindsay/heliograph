"""BookOrbit books that aren't in your Hardcover library -> your Hardcover Want to Read (an option, off by default).

A book goes on once: take it off on Hardcover and it stays off. Left out, with the reason told: books you've started,
finished or rated in BookOrbit (they aren't books to read), books BookOrbit hasn't matched to Hardcover, and matches
whose title or author says it's a different book. A few go at each sync, so your services get them gradually."""
import json
import re
import time
import unicodedata

from . import bookorbit, matching
from .backup import authors_of
from .hardcover import HardcoverDailyLimit

EVERY = 3600                     # how often BookOrbit is looked at for new books
PAST = "started, finished or rated in BookOrbit"        # left out, but nothing to fix: you're past wanting to read it
PER_SYNC = 2                     # books put on Want to Read at each sync: each one is several requests to every
                                 # service
UNREAD = (None, "unread", "want_to_read")
VARIOUS = {"various", "various authors", "unknown", "unknown author", "anonymous"}
QUERY = """query($s: [String!]) { books(where: {slug: {_in: $s}}) { id slug title
  contributions { contribution author { name } } } }"""
EDITIONS = """query($i: [Int!], $n: [String!]) {
  editions(where: {_or: [{id: {_in: $i}}, {isbn_13: {_in: $n}}, {isbn_10: {_in: $n}}]}) {
    id title isbn_13 isbn_10 book_id } }"""
SPELLING = {"volume": "vol", "versus": "vs"}


def _load(engine):
    st = dict({"at": 0, "queue": [], "left": [], "done": [], "sure": [], "added": 0, "error": None,
               "waiting": None},
              **json.loads(engine.state.get("bo_want") or "{}"))
    st["left"] = [(list(x) + [None, None])[:4] for x in st["left"]]          # kept before it had BookOrbit's id
    return st


def _save(engine, st):
    engine.state.set("bo_want", json.dumps(st))


def _words(title):
    """A title's words, with the spellings that differ between catalogs made the same (Vol./Volume, Color/Colour)."""
    t = (title or "").replace("æ", "ae").replace("Æ", "ae").replace("œ", "oe")
    t = "".join("-" if unicodedata.category(c) == "Pd" else c for c in unicodedata.normalize("NFKD", t)
                if not unicodedata.combining(c))
    return [re.sub(r"our$", "or", SPELLING.get(w, w)) for w in matching.match_tokens(t)
            if w not in ("the", "a", "an", "and")]


def _short_forms(title):
    """The title without its subtitle, and the part after a series name ("Series: The Title")."""
    out, after = [_words(matching.main_title(title))], (title or "").partition(":")[2]
    if sum(1 for w in _words(after) if len(w) > 3 and not w.isdigit()) >= 2:
        out.append(_words(after))
    return out


def _same_author(names, hc_names):
    """How alike the authors are, 0 to 1 (None when one side names nobody). A middle name may be an initial there, or
    left out: "Ann Beth Author", "Ann B. Author"."""
    def ends(name):
        w = matching.match_tokens(name)
        return (w[0], w[-1]) if len(w) > 1 and len(w[0]) > 1 else None
    by = matching.author_similarity(names, hc_names)
    if by is not None and {ends(n) for n in names} & {ends(n) for n in hc_names} - {None}:
        return 1.0
    return by


def same_book(title, authors, hc_title, hc_authors):
    """Whether BookOrbit's book and the Hardcover book it's matched to look like one book. Either title may leave off
    a subtitle or a series name; a different word or number ("Vol. 3", "Vol. 4") makes it another book."""
    names = [a for a in authors or [] if str(a).strip().lower() not in VARIOUS]
    a, b, by = _words(title), _words(hc_title), _same_author(names, hc_authors)
    if a == b:
        return bool(a) and (by is None or by >= matching.MIN_AUTHOR_SIMILARITY or len(a) >= 3)
    if by is None or by < matching.MIN_AUTHOR_SIMILARITY:
        return False
    if a in _short_forms(hc_title) or b in _short_forms(title):
        return True
    short, full = sorted((a, b), key=len)
    rest = list(full)
    for w in short:                                      # every word of one in the other, with hardly any more
        if w not in rest:
            return False
        rest.remove(w)
    return len(short) >= 0.8 * len(full) and not any(c.isdigit() for w in rest for c in w)


def _names(bo):
    return [a if isinstance(a, str) else (a or {}).get("name") or "" for a in bo.get("authors") or []]


def _isbns(*values):
    return {i for v in values for i in matching.isbn_forms(v)}


def fits(bo, row, eds):
    """Whether Hardcover's book is BookOrbit's: the same ISBN, or the title and author (of the book, or of the edition
    BookOrbit picked: some books have another title there)."""
    title, names, authors = bo.get("title") or "", _names(bo), authors_of(row)
    theirs, isbns = [e for e in eds if e["book_id"] == row["id"]], _isbns(bo.get("isbn13"), bo.get("isbn10"))
    return (any(isbns & _isbns(e.get("isbn_13"), e.get("isbn_10")) for e in theirs)
            or any(same_book(title, names, t, authors) for t in
                   [row.get("title")] + [e.get("title") for e in theirs if str(e["id"]) == _edition(bo)]))


def _edition(bo):
    return str(bo.get("hardcoverEditionId") or "")


def sort_out(books, here, done, ids, rows, eds=(), sure=()):
    """(to add: [[Hardcover book id, edition id, title]], left out: [[title, why, Hardcover id you can say is right,
    BookOrbit's id]]) for BookOrbit's `books`. here: ids in your Hardcover library; done: ids that had their
    turn; ids: {slug: id}; rows: {slug: Hardcover book}; eds: Hardcover's editions with your books' ids and
    ISBNs; sure: [title, id] pairs you said are the same book."""
    queue, left, seen, mine = [], [], set(), {}
    for e in eds:
        mine.setdefault(e["book_id"], []).append(e)
    for bo in books:
        slug, title = str(bo.get("hardcoverId") or ""), bo.get("title") or "?"
        known = ids.get(slug)
        if known in here or known in done:
            continue
        if not slug:
            left.append([title, "BookOrbit hasn't matched it to Hardcover", None, bo["id"]])
        elif bookorbit.bo_status(bo) not in UNREAD or bo.get("readingProgress") or bo.get("rating"):
            left.append([title, PAST, None, bo["id"]])
        elif slug not in rows:
            left.append([title, "BookOrbit's match is a page Hardcover no longer has", None, bo["id"]])
        elif [title, known] not in sure and not fits(bo, rows[slug], mine.get(known, ())):
            by = ", ".join(authors_of(rows[slug])[:2])
            theirs = f"“{rows[slug].get('title')}”" + (f" by {by}" if by else "")
            left.append([title, f"matched to {theirs} on Hardcover", known, bo["id"]])
        elif known not in seen:
            seen.add(known)
            ed = next((e["id"] for e in mine.get(known, ()) if str(e["id"]) == _edition(bo)), None)
            queue.append([known, ed, title])                 # an edition of another book would be refused
    return queue, sorted(left, key=lambda x: x[0].lower())


def look(engine):
    """Work out what would go on Want to Read. Only reads, from BookOrbit and Hardcover."""
    with engine.want_lock:
        return _look(engine)


def _look(engine):
    st, hc = _load(engine), engine.hc()
    every, aside = engine.bookorbit().books(), engine._bo_aside()
    books = [b for b in every if str(b["id"]) not in aside]      # set aside in the BookOrbit tool: you've seen it
    here = {b.book_id for b in engine.state.books() if b.book_id}
    if not here:
        raise ValueError("Your Hardcover library hasn't been read yet: wait for the first sync")
    ids = json.loads(engine.state.get("bo_slug_ids") or "{}")
    settled = here | set(st["done"])
    new = [b for b in books if b.get("hardcoverId") and ids.get(str(b["hardcoverId"])) not in settled]
    slugs, rows, eds = sorted({str(b["hardcoverId"]) for b in new}), {}, {}
    for i in range(0, len(slugs), 100):
        rows.update({r["slug"]: r for r in hc._q(QUERY, {"s": slugs[i:i + 100]}).get("books") or []})
    ids.update({s: r["id"] for s, r in rows.items()})
    engine.state.set("bo_slug_ids", json.dumps(ids))
    for i in range(0, len(new), 100):
        part = new[i:i + 100]
        eds.update({e["id"]: e for e in hc._q(EDITIONS, {
            "i": sorted({int(_edition(b)) for b in part if _edition(b).isdigit()}),
            "n": sorted({n for b in part for n in _isbns(b.get("isbn13"), b.get("isbn10"))})}).get("editions") or []})
    queue, left = sort_out(books, here, set(st["done"]), ids, rows, list(eds.values()), st["sure"])
    # a BookOrbit book that's in your library had its turn: taken off on Hardcover later, it isn't put back
    had = {ids.get(str(b.get("hardcoverId") or "")) for b in books} & here
    st.update(at=time.time(), queue=queue, left=left, done=sorted(set(st["done"]) | had), error=None)
    _save(engine, st)
    engine.bookorbit_show_left(every)
    return st


def left_out(engine):
    """{BookOrbit's id: (why, the Hardcover id you can say is right)} of the ones to fix in the BookOrbit tool, while
    the option is on."""
    if not engine.config["bookorbit"].get("want_to_read"):
        return {}
    return {x[3]: (x[1], x[2]) for x in _load(engine)["left"] if x[3] is not None and x[1] != PAST}


def chosen(engine):
    """The matches you picked or said are right: [[BookOrbit's title, Hardcover book id]]."""
    return _load(engine)["sure"]


def you_matched(engine, title, book_id):
    """You matched this book in the BookOrbit tool: that's settled, and the next sync looks at it again."""
    with engine.want_lock:
        st = _load(engine)
        if [title, book_id] not in st["sure"]:
            st["sure"].append([title, book_id])
        st["at"] = 0
        _save(engine, st)


def maybe_run(engine):
    """After each sync, with the option on: look at BookOrbit once an hour, and put the next few books on."""
    c = engine.config["bookorbit"]
    if engine.dry or not (c.get("url") and c.get("api_key") and c.get("want_to_read")):
        return
    with engine.want_lock:
        _run(engine)


def _on_shelves(hc, ids):
    """Which of these books are on one of your Hardcover shelves right now (adding one of them again would move it)."""
    rows = hc._q("""query($u: Int!, $b: [Int!]) {
      user_books(where: {user_id: {_eq: $u}, book_id: {_in: $b}}) { book_id } }""", {"u": hc.user_id, "b": ids})
    return {r["book_id"] for r in rows["user_books"]}


def _run(engine):
    st = _load(engine)
    try:
        if time.time() - st["at"] >= EVERY:
            st = _look(engine)
        resting = next((p.label for p in engine.providers if p.enabled and p.resting()), None)
        if resting != st["waiting"]:
            st["waiting"] = resting
            _save(engine, st)
            if resting and st["queue"]:
                engine.log.info("BookOrbit: no more books on Want to Read until %s lets Heliograph in again", resting)
        if not st["queue"] or resting:
            return
        hc, n, now = engine.hc(), 0, st["queue"][:PER_SYNC]
        there = _on_shelves(hc, [q[0] for q in now])
        for book_id, edition_id, title in now:
            if book_id not in there:
                try:
                    hc.add_book(dict({"book_id": book_id, "status_id": 1},
                                     **({"edition_id": edition_id} if edition_id else {})))
                except HardcoverDailyLimit:
                    raise
                except Exception as e:                   # this one is tried again after the next look
                    engine.log.warning("Want to Read: couldn't add '%s' to Hardcover: %s", title, e)
                    st["left"].append([title, f"not added, tried again later: {str(e)[:120]}", None, None])
                    st["queue"].pop(0)
                    _save(engine, st)
                    continue
                n += 1
                st["added"] += 1
            st["queue"].pop(0)
            st["done"].append(book_id)
            _save(engine, st)                            # after each one: a restart never adds a book twice
        if n:
            engine.log.info("BookOrbit: put %d book(s) on your Hardcover Want to Read, %d to go", n, len(st["queue"]))
    except Exception as e:
        st.update(error=str(e)[:200], at=st["at"] or time.time())
        _save(engine, st)
        raise


def its_right(engine, title, book_id):
    """You looked: this left-out book and the Hardcover book it's matched to are the same."""
    with engine.want_lock:
        st = _load(engine)
        hit = next((x for x in st["left"] if x[0] == title and x[2] and x[2] == book_id), None)
        if not hit:
            raise KeyError("That book isn't on the list any more")
        st["left"].remove(hit)
        st["sure"].append([title, book_id])
        if book_id not in {q[0] for q in st["queue"]}:
            st["queue"].append([book_id, None, title])
        _save(engine, st)
        engine.bookorbit_left_settled(hit[3])
    return view(engine)


def _issues(engine, st):
    """The BookOrbit tool's books to fix, the one list Settings and Tools both show; a left-out book the tool hasn't
    listed yet (it's mid-scan) is added."""
    try:
        out = engine.bookorbit_open_issues()
    except Exception:
        out = []
    have = {x["id"] for x in out}
    for t, w, i, bo in st["left"]:
        if w != PAST and bo not in have:
            out.append({"key": str(bo), "id": bo, "title": t, "fix": "want", "label": "Left off Want to Read",
                        "problem": w, "same": i, "want_left": True})
    return out


def view(engine):
    """For Settings: what's been put on, what's still to go, and what's left out and why."""
    st = _load(engine)
    return {"on": bool(engine.config["bookorbit"].get("want_to_read")), "at": st["at"] or None, "added": st["added"],
            "to_go": [q[2] for q in st["queue"]],
            "left": [{"title": t, "why": w, "id": i} for t, w, i, _bo in st["left"] if w != PAST],
            "issues": _issues(engine, st),
            "past": [x[0] for x in st["left"] if x[1] == PAST],
            "per_sync": PER_SYNC, "waiting": st["waiting"], "error": st["error"]}
