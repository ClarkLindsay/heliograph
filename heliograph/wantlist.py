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
PER_SYNC = 5                     # books put on Want to Read at each sync
UNREAD = (None, "unread", "want_to_read")
VARIOUS = {"various", "various authors", "unknown", "unknown author", "anonymous"}
QUERY = """query($s: [String!]) { books(where: {slug: {_in: $s}}) { id slug title
  contributions { contribution author { name } } } }"""


def _load(engine):
    return dict({"at": 0, "queue": [], "left": [], "done": [], "sure": [], "added": 0, "error": None},
                **json.loads(engine.state.get("bo_want") or "{}"))


def _save(engine, st):
    engine.state.set("bo_want", json.dumps(st))


def _words(title):
    """A title's words, with the spellings that differ between catalogs made the same (Vol./Volume, Color/Colour)."""
    t = (title or "").replace("æ", "ae").replace("Æ", "ae").replace("œ", "oe").replace("–", "-").replace("—", "-")
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))
    return [re.sub(r"our$", "or", "vol" if w == "volume" else w) for w in matching.match_tokens(t)
            if w not in ("the", "a", "an", "and")]


def _short_forms(title):
    """The title without its subtitle, and the part after a series name ("Series: The Title")."""
    out, after = [_words(matching.main_title(title))], (title or "").partition(":")[2]
    if sum(1 for w in _words(after) if len(w) > 3 and not w.isdigit()) >= 2:
        out.append(_words(after))
    return out


def same_book(title, authors, hc_title, hc_authors):
    """Whether BookOrbit's book and the Hardcover book it's matched to look like one book. Either title may leave off
    a subtitle or a series name; a different word or number ("Vol. 3", "Vol. 4") makes it another book."""
    names = [a for a in authors or [] if str(a).strip().lower() not in VARIOUS]
    a, b, by = _words(title), _words(hc_title), matching.author_similarity(names, hc_authors)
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


def sort_out(books, here, done, ids, rows, sure=()):
    """(to add: [[Hardcover book id, edition id, title]], left out: [[title, why, book id you can say is right]]) for
    BookOrbit's `books`. here: ids in your Hardcover library; done: ids that had their turn; ids: {slug: id};
    rows: {slug: Hardcover book}; sure: [title, id] pairs you said are the same book."""
    queue, left, seen = [], [], set()
    for bo in books:
        slug, title = str(bo.get("hardcoverId") or ""), bo.get("title") or "?"
        known = ids.get(slug)
        if known in here or known in done:
            continue
        if not slug:
            left.append([title, "BookOrbit hasn't matched it to Hardcover", None])
        elif bookorbit.bo_status(bo) not in UNREAD or bo.get("readingProgress") or bo.get("rating"):
            left.append([title, "started, finished or rated in BookOrbit", None])
        elif slug not in rows:
            left.append([title, "BookOrbit's match is a page Hardcover no longer has", None])
        elif ([title, rows[slug]["id"]] not in sure
              and not same_book(title, _names(bo), rows[slug].get("title"), authors_of(rows[slug]))):
            by = ", ".join(authors_of(rows[slug])[:2])
            theirs = f"“{rows[slug].get('title')}”" + (f" by {by}" if by else "")
            left.append([title, f"matched to {theirs} on Hardcover", rows[slug]["id"]])
        elif rows[slug]["id"] not in seen:
            seen.add(rows[slug]["id"])
            queue.append([rows[slug]["id"], bo.get("hardcoverEditionId"), title])
    return queue, sorted(left, key=lambda x: x[0].lower())


def look(engine):
    """Work out what would go on Want to Read. Only reads, from BookOrbit and Hardcover."""
    with engine.want_lock:
        return _look(engine)


def _look(engine):
    st, hc = _load(engine), engine.hc()
    books = engine.bookorbit().books()
    here = {b.book_id for b in engine.state.books() if b.book_id}
    if not here:
        raise ValueError("Your Hardcover library hasn't been read yet: wait for the first sync")
    ids = json.loads(engine.state.get("bo_slug_ids") or "{}")
    settled = here | set(st["done"])
    slugs = sorted({str(b.get("hardcoverId")) for b in books if b.get("hardcoverId")
                    and ids.get(str(b["hardcoverId"])) not in settled})
    rows = {}
    for i in range(0, len(slugs), 100):
        rows.update({r["slug"]: r for r in hc._q(QUERY, {"s": slugs[i:i + 100]}).get("books") or []})
    ids.update({s: r["id"] for s, r in rows.items()})
    engine.state.set("bo_slug_ids", json.dumps(ids))
    queue, left = sort_out(books, here, set(st["done"]), ids, rows, st["sure"])
    eds = sorted({int(q[1]) for q in queue if str(q[1] or "").isdigit()})
    of = {}
    for i in range(0, len(eds), 100):                    # an edition of another book would be refused
        of.update({e["id"]: e["book_id"] for e in
                   hc._q("query($i: [Int!]) { editions(where: {id: {_in: $i}}) { id book_id } }",
                         {"i": eds[i:i + 100]}).get("editions") or []})
    for q in queue:
        q[1] = int(q[1]) if str(q[1] or "").isdigit() and of.get(int(q[1])) == q[0] else None
    # a BookOrbit book that's in your library had its turn: taken off on Hardcover later, it isn't put back
    had = {ids.get(str(b.get("hardcoverId") or "")) for b in books} & here
    st.update(at=time.time(), queue=queue, left=left, done=sorted(set(st["done"]) | had), error=None)
    _save(engine, st)
    return st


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
        if not st["queue"]:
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
                    st["left"].append([title, f"not added, tried again later: {str(e)[:120]}", None])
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
    return view(engine)


def view(engine):
    """For Settings: what's been put on, what's still to go, and what's left out and why."""
    st = _load(engine)
    return {"on": bool(engine.config["bookorbit"].get("want_to_read")), "at": st["at"] or None, "added": st["added"],
            "to_go": [q[2] for q in st["queue"]], "left": [{"title": t, "why": w, "id": i} for t, w, i in st["left"]],
            "per_sync": PER_SYNC, "error": st["error"]}
