"""BookOrbit metadata cleanup: give every book in your BookOrbit library the right Hardcover book and edition, so
BookOrbit's own Hardcover sync logs your reading against the edition you actually have.

Rules (set by you):
- English editions only, and BookOrbit's language field is normalised to one code ("eng").
- The edition follows your files: an ebook file -> Hardcover's ebook edition; only audio files -> the audiobook
  edition; neither -> print. A book is never put on an audiobook edition when it has an ebook (or there's a print
  one) and audio isn't all you have. When you add an ebook later, the audiobook edition is swapped for the ebook one.
- Wrong links (the Hardcover book isn't this book) are replaced, using the smart matcher's rules.

Nothing is written to BookOrbit until you apply a change (except the ebook swap above, if you turn it on).
"""
import re
import requests

from . import matching, smartmatch
from .hardcover import image_url

EBOOK = {"epub", "kepub", "mobi", "azw3", "azw", "pdf", "fb2", "djvu", "cbz", "cbr", "cb7"}
AUDIO = {"m4b", "mp3", "m4a", "opus", "ogg", "flac", "aac", "wav"}
LANGUAGE = "eng"
ENGLISH = {"eng", "en", "english", "en-us", "en-gb", "en_us", "en_gb", "en-ca", "en-au"}
FORMAT = {1: "print", 2: "audio", 3: "print", 4: "ebook"}         # Hardcover reading_format_id
WANT = {"ebook": (4, 1, 3), "audio": (2, 1, 3, 4), "print": (1, 3, 4)}   # preferred formats, best first


class BookOrbitError(Exception):
    pass


class BookOrbitClient:
    def __init__(self, url, api_key, timeout=60, only=None):
        """only: the ids of the BookOrbit libraries whose books Heliograph works with (None: every library). Books of
        the others are left out of books() and shelf_books(), so nothing of theirs reaches Hardcover."""
        self.url, self.key, self.timeout = (url or "").rstrip("/"), (api_key or "").strip(), timeout
        self.only = None if only is None else {int(i) for i in only}
        if not self.url or not self.key:
            raise BookOrbitError("Set the BookOrbit URL and API key in Settings first")

    def _req(self, method, path, **kw):
        try:
            r = requests.request(method, self.url + path, timeout=self.timeout,
                                 headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
                                 **kw)
        except requests.RequestException as e:
            raise BookOrbitError(f"BookOrbit unreachable at {self.url}: {e}")
        if r.status_code in (401, 403):
            raise BookOrbitError("BookOrbit refused the API key")
        if r.status_code >= 400:
            raise BookOrbitError(f"BookOrbit {method} {path.split('?')[0]} -> HTTP {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else None

    def me(self):
        return self._req("GET", "/api/v1/auth/me")

    def thumbnail(self, book_id, version=None):
        """(image bytes, content type) of a book's cover thumbnail, or None. For the web UI, which can't send the
        key."""
        try:
            r = requests.get(f"{self.url}/api/v1/books/{int(book_id)}/thumbnail", timeout=20,
                             params={"t": version} if version else None,
                             headers={"Authorization": f"Bearer {self.key}"})
        except requests.RequestException:
            return None
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
        if (r.status_code != 200 or not ctype.startswith("image/") or ctype == "image/svg+xml"
                or len(r.content) > 5_000_000):
            return None
        return r.content, ctype

    def books(self):
        """Every book of the libraries Heliograph works with."""
        if self.only is not None and not self.only:
            return []
        names = self._names_to_ask()
        if names:
            try:
                out = self._all_books({"type": "group", "join": "AND", "rules": [
                    {"type": "rule", "field": "library", "operator": "includesAny", "value": names}]})
                if out:
                    return out
            except BookOrbitError:
                pass                                 # an older BookOrbit without this filter, or it's really down:
        return self._all_books()                     # asking for everything tells which

    def _names_to_ask(self):
        """The names of the libraries in `only`, for BookOrbit's filter (it goes by name): a big library that isn't
        synced then isn't read at all. None when everything has to be asked for: every library is synced, or their
        names aren't certain. Read each time, as a library may have been renamed."""
        if self.only is None:
            return None
        try:
            libs = {int(x["id"]): x.get("name") for x in self.libraries()}
        except (BookOrbitError, AttributeError, KeyError, TypeError, ValueError):
            return None
        names = [libs.get(i) for i in sorted(self.only)]
        return names if all(names) and len(names) <= 20 and set(libs) - self.only else None

    def _all_books(self, where=None):
        out, page = [], 0
        while True:
            ask = {"pagination": {"page": page, "size": 100}}
            if where:
                ask["filter"] = where
            d = self._req("POST", "/api/v1/books/query", json=ask) or {}
            items = d.get("items") or []
            out += items
            if len(items) < 100 or (d.get("total") is not None and len(out) >= d["total"]):
                return self.mine(out)                    # a short page is the last, whether or not a total is sent
            page += 1

    def libraries(self):
        """Your BookOrbit libraries: [{"id", "name", ...}]."""
        d = self._req("GET", "/api/v1/libraries") or []
        return d if isinstance(d, list) else d.get("items") or []

    def mine(self, books):
        """The books of the libraries Heliograph works with. A book without a library id (an older BookOrbit) stays."""
        if self.only is None:
            return books
        return [b for b in books if b.get("libraryId") is None or int(b["libraryId"]) in self.only]

    def shelves(self):
        """Your BookOrbit shelves and smart shelves ("collections" and "smart-scopes" in its API), each with a "key":
        the shelf's id, or "s:" and the id for a smart shelf. [{"key", "id", "name", "bookCount", "smart", ...}]"""
        out = [dict(s, key=str(s.get("id")), smart=False) for s in self._req("GET", "/api/v1/collections") or []]
        try:
            smart = self._req("GET", "/api/v1/smart-scopes") or []
        except BookOrbitError:
            smart = []                                   # an older BookOrbit, or a key that can't see them
        return out + [dict(s, key=f"s:{s.get('id')}", smart=True) for s in smart]

    def shelf_books(self, key):
        """Every book on one shelf or smart shelf (by its key), however many pages. A smart shelf's books are worked
        out by BookOrbit from its rules each time. Uses the query route, the one BookOrbit lets an API key read."""
        kind, sid = ("smart-scopes", str(key)[2:]) if str(key).startswith("s:") else ("collections", str(key))
        out, page = [], 0
        while True:
            d = self._req("POST", f"/api/v1/{kind}/{int(sid)}/books/query",
                          json={"pagination": {"page": page, "size": 100}}) or {}
            items = d.get("items") or []
            out += items
            if len(items) < 100 or (d.get("total") is not None and len(out) >= d["total"]) or page > 500:
                return self.mine(out)
            page += 1

    def update(self, book_id, fields):
        return self._req("PATCH", f"/api/v1/books/{int(book_id)}/metadata", json=fields)

    def version(self):
        """BookOrbit's version as a tuple, e.g. (3, 12, 0); None if it doesn't say."""
        v = str((self._req("GET", "/api/v1/app-info") or {}).get("version") or "")
        nums = re.findall(r"\d+", v)[:3]
        return tuple(int(n) for n in nums) + (0,) * (3 - len(nums)) if nums else None

    def cover(self, book_id, medium):
        """A book's full-size ebook or audio cover as bytes, or None when it has none of that kind."""
        try:
            r = requests.get(f"{self.url}/api/v1/books/{int(book_id)}/cover", timeout=self.timeout,
                             params={"medium": medium, "strict": "true"},
                             headers={"Authorization": f"Bearer {self.key}"})
        except requests.RequestException as e:
            raise BookOrbitError(f"BookOrbit unreachable at {self.url}: {e}")
        return r.content if r.status_code == 200 and len(r.content) <= 30_000_000 else None

    def upload_cover(self, book_id, medium, data):
        """Replace a book's ebook or audio cover with a JPEG. BookOrbit keeps it as a custom cover."""
        try:
            r = requests.post(f"{self.url}/api/v1/books/{int(book_id)}/cover", timeout=self.timeout,
                              params={"medium": medium},
                              headers={"Authorization": f"Bearer {self.key}"},
                              files={"file": ("cover.jpg", data, "image/jpeg")})
        except requests.RequestException as e:
            raise BookOrbitError(f"BookOrbit unreachable at {self.url}: {e}")
        if r.status_code in (401, 403):
            raise BookOrbitError("BookOrbit refused the API key (it needs permission to edit metadata)")
        if r.status_code >= 400:
            raise BookOrbitError(f"BookOrbit wouldn't take the cover: HTTP {r.status_code}: {r.text[:200]}")

    def set_rating(self, book_id, rating):
        """Your star rating: half steps from 0.5 to 5, or None to clear it. Half stars need BookOrbit 3.12.0+, whose
        Hardcover sync sends them as they are (before that it sent the rounded whole star back to Hardcover)."""
        return self._req("PATCH", f"/api/v1/books/{int(book_id)}/personal-rating", json={"rating": rating})

    def hardcover_settings(self):
        return self._req("GET", "/api/v1/hardcover/settings") or {}

    def book(self, book_id):
        return self._req("GET", f"/api/v1/books/{int(book_id)}")

    def progress(self, book_id):
        """Your reading position in each of the book's files: [{fileId, percentage, updatedAt, ...}]."""
        return self._req("GET", f"/api/v1/books/{int(book_id)}/progress") or []

    def sync_state(self, book_id):
        """BookOrbit's own Hardcover sync for the book: {lastSyncedAt, syncError, ...}."""
        return self._req("GET", f"/api/v1/hardcover/books/{int(book_id)}/sync-state") or {}

    def set_note(self, book_id, text):
        """The book's "Personal Review" (BookOrbit calls it the personal note)."""
        return self._req("PATCH", f"/api/v1/books/{int(book_id)}/personal-note", json={"note": text})


BO_STATUS = {"read": "read", "reading": "reading", "want": "want_to_read"}


CAWPILE = {                      # what BookOrbit calls the seven scores, in order
    "fiction": ("Characters", "Atmosphere", "Writing", "Plot", "Intrigue", "Logic", "Enjoyment"),
    "nonfiction": ("Credibility", "Authenticity", "Writing", "Personal impact", "Intrigue", "Logic", "Enjoyment"),
}
CAWPILE_LINE = re.compile(r"CAWPILE \d+(?:\.\d)?/10: " + r"\d+, ".join(
    f"(?:{a}|{b}) " for a, b in zip(CAWPILE["fiction"], CAWPILE["nonfiction"])) + r"\d+")


def cawpile_line(rating):
    """"CAWPILE 8.4/10: Characters 9, Atmosphere 8, ..." from a book's `cawpile` (BookOrbit 3.13.0+), or None when
    the book isn't scored."""
    names = CAWPILE.get(rating.get("variant")) if isinstance(rating, dict) else None
    scores = rating.get("scores") if names else None
    if not isinstance(scores, dict):
        return None
    got = [scores.get(k) for k in "cawpile"]
    if not all(type(s) is int and 1 <= s <= 10 for s in got):
        return None
    tenths = (sum(got) * 20 + 7) // 14                       # the mean to one decimal, rounded as BookOrbit does
    score = "10" if tenths == 100 else f"{tenths // 10}.{tenths % 10}"
    return f"CAWPILE {score}/10: " + ", ".join(f"{n} {s}" for n, s in zip(names, got))


def without_cawpile(text):
    """A review without a CAWPILE line at its end."""
    text = (text or "").strip()
    head, _, last = text.rpartition("\n")
    return head.strip() if CAWPILE_LINE.fullmatch(last.strip()) else text


def bo_status(book):
    return ((book.get("readStatus") or {}).get("status")) or None


def out_of_step(bo, hc_book):
    """Why BookOrbit's own Hardcover sync would change something if it ran for this book now, or None.
    It sends BookOrbit's status, its edition, and its start/finish dates when it has them (a blank date isn't
    sent); a book BookOrbit hasn't marked at all isn't synced."""
    rs = bo.get("readStatus") or {}
    st = rs.get("status")
    if not st:
        return None
    def day(x):
        return (x or "")[:10] or None
    if st != BO_STATUS.get(hc_book.status):
        return f"BookOrbit says {st.replace('_', ' ')}, Hardcover says {hc_book.status}"
    if day(rs.get("finishedAt")) and day(rs.get("finishedAt")) != day(hc_book.finished_on):
        return (f"BookOrbit's finish date is {day(rs.get('finishedAt'))}, "
                f"Hardcover's {day(hc_book.finished_on) or 'none'}")
    if day(rs.get("startedAt")) and day(rs.get("startedAt")) != day(hc_book.started_on):
        return f"BookOrbit's start date is {day(rs.get('startedAt'))}, Hardcover's {day(hc_book.started_on) or 'none'}"
    ed = bo.get("hardcoverEditionId")
    if ed and hc_book.edition_id and str(ed) != str(hc_book.edition_id):
        return f"BookOrbit's Hardcover edition is {ed}, your Hardcover library has {hc_book.edition_id}"
    return None


# ---------------------------------------------------------------- what a book is
def kind(book):
    """ebook / audio / print, from the files BookOrbit has for it."""
    fmts = {(f.get("format") or "").lower() for f in book.get("files") or []
            if f.get("role") in (None, "primary", "content")}
    if fmts & EBOOK:
        return "ebook"
    if fmts & AUDIO:
        return "audio"
    return "print"


def is_english(lang):
    return (lang or "").strip().lower() in ENGLISH


def signature(book):
    """What a scan checked: if none of it changes, the book needn't be checked again."""
    return "|".join(str(x or "") for x in (kind(book), book.get("hardcoverId"), book.get("hardcoverEditionId"),
                                           book.get("language")))


# ---------------------------------------------------------------- Hardcover lookups (read-only)
class HardcoverLookup:
    """Cached Hardcover reads for the planner."""

    def __init__(self, hc):
        self.hc, self._eds, self._books = hc, {}, {}

    def book(self, ref):
        """A Hardcover book by slug or numeric id: {id, slug, title, authors} or None."""
        key = str(ref)
        if key not in self._books:
            where = {"id": {"_eq": int(key)}} if key.isdigit() else {"slug": {"_eq": key}}
            rows = self.hc._q("""query($w: books_bool_exp!) { books(where: $w, limit: 1) { id slug title
                contributions { contribution author { name } } } }""", {"w": where})["books"]
            self._books[key] = _book(rows[0]) if rows else None
        return self._books[key]

    def editions(self, book_id):
        """The most-used editions of each reading format (a popular book has hundreds; the top 25 per format is
        plenty)."""
        if book_id not in self._eds:
            fields = ("id title isbn_13 isbn_10 reading_format_id edition_format users_count pages release_date "
                      "cached_image language { language }")
            def part(name, fmt):
                return (f"{name}: editions(where: {{book_id: {{_eq: $b}}, reading_format_id: {{_eq: {fmt}}}}}, "
                        f"order_by: {{users_count: desc_nulls_last}}, limit: 25) {{ {fields} }}")
            d = self.hc._q(f"query($b: Int!) {{ {part('p', 1)} {part('a', 2)} {part('e', 4)} {part('u', 3)} }}",
                           {"b": int(book_id)})
            rows = d["p"] + d["a"] + d["e"] + d["u"]
            self._eds[book_id] = [{"id": e["id"], "title": e.get("title"), "isbn13": e.get("isbn_13"),
                                   "isbn10": e.get("isbn_10"),
                                   "reading_format_id": _format_id(e), "edition_format": e.get("edition_format"),
                                   "users": e.get("users_count") or 0, "pages": e.get("pages"),
                                   "language": (e.get("language") or {}).get("language"),
                                   "year": (e.get("release_date") or "")[:4] or None,
                                   "cover": image_url(e.get("cached_image"))} for e in rows]
            for e in self._eds[book_id]:
                e["format"] = FORMAT.get(e["reading_format_id"])
        return self._eds[book_id]

    def mapped_editions(self, book_id, platform_id):
        """The book's editions Hardcover links to another site (platform 1: Goodreads), most read first, each with
        that site's ids for it: [{"ids": [...], "title", "format", ...}]."""
        d = self.hc._q("""query($b: Int!, $p: Int!) { editions(where: {book_id: {_eq: $b},
            book_mappings: {platform_id: {_eq: $p}}}, order_by: {users_count: desc_nulls_last}, limit: 100) {
              id title isbn_13 isbn_10 reading_format_id edition_format pages release_date cached_image
              language { language } publisher { name }
              book_mappings(where: {platform_id: {_eq: $p}}) { external_id } } }""",
                       {"b": int(book_id), "p": int(platform_id)})
        return [{"ids": [str(m["external_id"]) for m in e.get("book_mappings") or [] if m.get("external_id")],
                 "title": e.get("title") or "", "format": FORMAT.get(_format_id(e)),
                 "edition_format": e.get("edition_format"), "pages": e.get("pages"),
                 "language": (e.get("language") or {}).get("language"),
                 "publisher": (e.get("publisher") or {}).get("name"), "year": (e.get("release_date") or "")[:4] or None,
                 "isbn": e.get("isbn_13") or e.get("isbn_10"), "cover": image_url(e.get("cached_image"))}
                for e in d.get("editions") or []]

    def by_isbn(self, isbn):
        rows = self.hc._q("""query($i: String!) { editions(where: {_or: [{isbn_13: {_eq: $i}}, {isbn_10: {_eq: $i}}]},
            limit: 1)
            { id book { id slug title contributions { contribution author { name } } } } }""", {"i": isbn})["editions"]
        return _book(rows[0]["book"]) if rows and rows[0].get("book") else None

    def search(self, title, authors):
        q = f"{title} {' '.join(authors[:1])}".strip()
        found = (self.hc._q("""query($q: String!) { search(query: $q, query_type: "Book", per_page: 10) { results }
            }""",
                            {"q": q}).get("search") or {}).get("results")   # Hardcover sends null for some queries
        hits = (found.get("hits") if isinstance(found, dict) else None) or []
        out = []
        for h in hits:
            d = h.get("document") or {}
            if d.get("id"):
                out.append({"id": int(d["id"]), "slug": d.get("slug"), "title": d.get("title") or "",
                            "authors": d.get("author_names") or [], "users": d.get("users_count") or 0,
                            "pages": d.get("pages"), "isbns": [str(i) for i in d.get("isbns") or []],
                            "cover": (d.get("image") or {}).get("url") if isinstance(d.get("image"), dict) else None})
        return out

    def edition(self, edition_id):
        """One edition by id, with its book: (edition, book) or (None, None)."""
        rows = self.hc._q("""query($e: Int!) { editions(where: {id: {_eq: $e}}, limit: 1) { id title isbn_13 isbn_10
            reading_format_id edition_format users_count pages language { language }
            book { id slug title contributions { contribution author { name } } } } }""",
                          {"e": int(edition_id)})["editions"]
        if not rows or not rows[0].get("book"):
            return None, None
        e = rows[0]
        ed = {"id": e["id"], "title": e.get("title"), "isbn13": e.get("isbn_13"), "isbn10": e.get("isbn_10"),
              "reading_format_id": _format_id(e), "edition_format": e.get("edition_format"),
              "users": e.get("users_count") or 0,
              "pages": e.get("pages"), "language": (e.get("language") or {}).get("language")}
        ed["format"] = FORMAT.get(ed["reading_format_id"])
        return ed, _book(e["book"])


HC_URL = re.compile(r"hardcover\.app/books/([^/?#\s]+)(?:/editions/(\d+))?", re.I)


def parse_ref(ref):
    """What you pasted -> ("edition", id) or ("book", slug-or-id). Accepts a Hardcover book or edition URL,
    "edition:123", a slug, or a book id."""
    ref = (ref or "").strip()
    m = HC_URL.search(ref)
    if m:
        return ("edition", m.group(2)) if m.group(2) else ("book", m.group(1))
    m = re.fullmatch(r"(?:edition[:\s#]*)(\d+)", ref, re.I)
    if m:
        return "edition", m.group(1)
    if re.fullmatch(r"[a-z0-9][a-z0-9-]*", ref, re.I):
        return "book", ref.lower() if not ref.isdigit() else ref
    raise ValueError("Paste a Hardcover book or edition URL, a book slug or id, edition:<id>, or a Goodreads link")


def _format_id(e):
    """Hardcover's reading format, corrected by the edition's own label when they disagree ("Kindle Edition" filed
    as print, "Audible Audio" filed as print)."""
    label = (e.get("edition_format") or "").lower()
    if re.search(r"kindle|e-?book|epub|digital|nook|kobo", label) and "audio" not in label:
        return 4
    if re.search(r"audible|audiobook|audio|mp3|cassette|\bcd\b", label):
        return 2
    return e.get("reading_format_id")


def _book(row):
    authors = [c["author"]["name"] for c in row.get("contributions") or []
               if c.get("author") and (c.get("contribution") or "").strip().lower() in ("", "author")]
    return {"id": row["id"], "slug": row.get("slug"), "title": row.get("title") or "", "authors": authors}


def pick_edition(editions, want, isbns=()):
    """The edition to use: English, in the format your files call for (falling back as WANT says); your own ISBN
    first when it fits, else the most used. None if there's no English edition at all."""
    for fmt in WANT[want]:
        same = [e for e in editions if e["reading_format_id"] == fmt]
        # labelled English first; Hardcover often leaves the language blank, so those come next (never another language)
        for pool in ([e for e in same if is_english(e["language"])], [e for e in same if not e["language"]]):
            if pool:
                mine = [e for e in pool if {e["isbn13"], e["isbn10"]} & set(isbns or ())]
                if fmt == 2:                      # a digital audiobook before cassettes and CDs
                    pool = sorted(pool, key=lambda e: bool(re.search(r"cassette|\bcd\b|compact disc|vinyl|mp3 cd",
                                                                      e["edition_format"] or "", re.I)))
                return (mine or pool)[0]
    return None


# ---------------------------------------------------------------- the plan for one book
class Library(dict):
    """{Hardcover slug or book id (str): the edition in your Hardcover library}, plus `owned`: the books themselves
    ({id, slug, title, authors}), so another Hardcover record of a book you have can be spotted."""
    def __init__(self, *a, owned=(), **kw):
        super().__init__(*a, **kw)
        self.owned = list(owned)


def _first_word(title):
    return (smartmatch._tokens(smartmatch.main_title(title)) or [""])[0]


def owned_match(library, title, authors, matcher, near=False):
    """The one book in your Hardcover library that is this book, or None (none, or more than one that fit).
    near=True: -> (match, strong). A near miss (a subtitle apart, say) comes back with strong=False, for you to
    confirm: "Mistborn" and "Mistborn: Secret History" are different books. Another volume never counts."""
    owned = getattr(library, "owned", None) or []
    first = _first_word(title)
    cands = [o for o in owned if _first_word(o.get("title")) == first]     # cheap filter before the matcher
    ranked = matcher.evaluate(title, authors, cands) if cands else []
    ok = [r for r in ranked if r["ok"]]
    if len(ok) == 1:
        return (ok[0], True) if near else ok[0]["cand"]
    if not near or ok:
        return (None, False) if near else None
    mine = smartmatch._tokens(smartmatch.main_title(title))
    close = [r for r in ranked if not r["blocked"] and r["confidence"] >= smartmatch.SUGGEST
             and not any("volume" in why for why in r["reasons"])
             and smartmatch._tokens(smartmatch.main_title(r["cand"].get("title"))) == mine]   # only a subtitle apart
    return (close[0], False) if len(close) == 1 else (None, False)


def library_edition(library, book):
    """The edition your Hardcover library has for this Hardcover book (the one you read), or None.
    library: {slug or book id (str): edition id}."""
    if not library or not book:
        return None
    return library.get(str(book.get("slug") or "")) or library.get(str(book.get("id") or ""))


def plan_book(bo, look, matcher=None, library=None, chosen=()):
    """-> {"id", "title", "authors", "kind", "changes": {field: value}, "why": [..], "kind_of_fix": str, "problem":
    str|None}. chosen: [title, Hardcover book id] pairs you picked yourself, which aren't questioned."""
    matcher = matcher or smartmatch.Matcher()
    title = bo.get("title") or ""
    authors = list(bo.get("authors") or [])
    isbns = [i for i in (bo.get("isbn13"), bo.get("isbn10")) if i]
    want = kind(bo)
    out = {"id": bo["id"], "title": title, "authors": authors, "kind": want, "changes": {}, "why": [], "problem": None,
           "cover": str(bo.get("coverVersion") or "1") if bo.get("hasCover") else "",
           "isbn13": bo.get("isbn13"), "isbn10": bo.get("isbn10"),
           "source": {k: bo.get(k) for k in ("files", "hardcoverId", "hardcoverEditionId", "language")},
           "current": {"hardcoverId": bo.get("hardcoverId"), "hardcoverEditionId": bo.get("hardcoverEditionId"),
                       "language": bo.get("language")}}
    locked = set(bo.get("lockedFields") or [])

    def fits(hb):
        if not hb:
            return None
        r = matcher.evaluate(title, authors, [hb])[0]
        return r if r["ok"] else None

    def backed(hb):
        """The titles differ, but Hardcover's own editions say it's this book: one has your ISBN, or the one it's
        linked to has your title (Hardcover names some books after another edition)."""
        mine = {f for i in isbns for f in matching.isbn_forms(i)}
        return titled(hb) or any(mine & {f for i in (e["isbn13"], e["isbn10"]) for f in matching.isbn_forms(i)}
                                 for e in look.editions(hb["id"]))

    def titled(hb):
        """The edition it's linked to, when that one has your title. None for an audiobook of an ebook."""
        eid = str(bo.get("hardcoverEditionId") or "")
        return next((e for e in look.editions(hb["id"])
                     if str(e["id"]) == eid and (e["format"] == "audio") == (want == "audio")
                     and fits(dict(hb, title=e["title"] or ""))), None)

    # 1. the Hardcover book: the one in your Hardcover library if it's there (Hardcover can have several records of a
    #    book, and BookOrbit's own sync would add a second entry for another one), else the current link if it's
    #    right, else ISBN, else a search
    current = look.book(bo["hardcoverId"]) if bo.get("hardcoverId") else None
    found, strong = owned_match(library, title, authors, matcher, near=True)
    owned = found["cand"] if found and strong else None
    near = found if found and not strong else None
    book, how = None, None
    if current and [title, current["id"]] in chosen:
        book, how, near = current, "kept", None
    elif current and near and str(near["cand"]["id"]) == str(current["id"]):
        book, how, near = current, "kept", None        # already on your library's record of it: leave it there
    elif current and not (owned and str(owned["id"]) != str(current["id"])) and (fits(current) or backed(current)):
        book, how = current, "kept"
    elif owned:
        book, how = owned, "library"
        if current:
            out["why"].append(f"linked to “{current['title']}”, but your Hardcover library has this book as "
                              f"“{owned['title']}”")
        else:
            out["why"].append(f"in your Hardcover library as “{owned['title']}”")
    else:
        for isbn in isbns:
            hb = look.by_isbn(isbn)
            if fits(hb):
                book, how = hb, "isbn"
                break
        if not book:
            cands = look.search(smartmatch.clean_title(title), authors)
            for c in cands:                     # the search result lists the book's ISBNs: yours among them is evidence
                c["isbn"] = next((i for i in isbns if i in c.get("isbns", ())), None)
            ranked = matcher.evaluate(title, authors, cands, isbns, bo.get("pageCount"))
            def english(c):
                return pick_edition(look.editions(c["id"]), want, isbns) is not None
            best = next((r for r in ranked if r["ok"] and english(r["cand"])), None)
            if best:
                book, how = best["cand"], "search"
            else:
                close = next((r for r in ranked if not r["blocked"] and r["confidence"] >= smartmatch.SUGGEST
                              and english(r["cand"])), None)
                if close:
                    out["suggestion"] = {"id": close["cand"]["id"], "slug": close["cand"].get("slug"),
                                         "title": close["cand"]["title"], "authors": close["cand"]["authors"],
                                         "confidence": round(close["confidence"], 2), "reasons": close["reasons"]}
    if how == "library":
        pass
    elif current and how != "kept":
        out["why"].append(f"linked to “{current['title']}” by {', '.join(current['authors'][:2]) or '?'}, "
                          "which isn't this book")
    elif bo.get("hardcoverId") and not current:
        out["why"].append(f"linked to Hardcover “{bo['hardcoverId']}”, which doesn't exist")

    # a near match in your library (a subtitle apart) that isn't the book chosen: ask instead of linking either
    if near and not (book and str(book["id"]) == str(near["cand"]["id"])):
        c = near["cand"]
        out["suggestion"] = {"id": c["id"], "slug": c.get("slug"), "title": c["title"],
                             "authors": c.get("authors") or [],
                             "confidence": round(near["confidence"], 2),
                             "reasons": ["in your Hardcover library"] + list(near["reasons"])}
        out["why"].append(f"your Hardcover library has “{c['title']}”: is that this book?")
        book = None

    # 2. the edition: a book already in your Hardcover library keeps the edition you read there; otherwise the one
    #    your files call for
    mine = library_edition(library, book)
    if book and mine:
        if str(book.get("slug") or book["id"]) != str(bo.get("hardcoverId") or "") and "hardcoverId" not in locked:
            out["changes"]["hardcoverId"] = book.get("slug") or str(book["id"])
        if str(mine) != str(bo.get("hardcoverEditionId") or "") and "hardcoverEditionId" not in locked:
            out["changes"]["hardcoverEditionId"] = str(mine)
            out["why"].append(f"the edition in your Hardcover library (the one you read): {mine}")
        out["edition"] = {"id": mine}
        out["book"] = book
    elif book:
        ed = pick_edition(look.editions(book["id"]), want, isbns)
        if how == "kept" and not fits(book):
            ed = titled(book) or ed                      # the edition that says it's this book: another may not
        if not ed:
            out["problem"] = "Hardcover has no English edition of it"
        else:
            if str(book.get("slug") or book["id"]) != str(bo.get("hardcoverId") or "") and "hardcoverId" not in locked:
                out["changes"]["hardcoverId"] = book.get("slug") or str(book["id"])
                if not bo.get("hardcoverId"):
                    out["why"].append(f"found on Hardcover by {'ISBN' if how == 'isbn' else 'title and author'}")
            if str(ed["id"]) != str(bo.get("hardcoverEditionId") or "") and "hardcoverEditionId" not in locked:
                out["changes"]["hardcoverEditionId"] = str(ed["id"])
                fmt = {"ebook": "ebook", "audio": "audiobook", "print": "print"}[ed["format"] or "print"]
                if want != (ed["format"] or "print"):
                    note = f" (no English {'ebook' if want == 'ebook' else 'audiobook'} edition on Hardcover)"
                else:
                    note = ""
                out["why"].append(f"{fmt} edition{note}: {ed['edition_format'] or ed['title'] or ed['id']}"
                                  + (f", ISBN {ed['isbn13']}" if ed["isbn13"] else ""))
            out["edition"] = ed
            out["book"] = book
    elif not out.get("suggestion"):
        out["problem"] = "not found on Hardcover"
    elif near:
        out["problem"] = "check the Hardcover book: your library has a similar one"
    else:
        out["problem"] = "no confident match on Hardcover"

    # 3. language
    if (bo.get("language") or "") != LANGUAGE and "language" not in locked:
        if not bo.get("language") or is_english(bo.get("language")):
            out["changes"]["language"] = LANGUAGE
            out["why"].append(f"language “{bo.get('language') or 'none'}” → “{LANGUAGE}”")
        else:
            out["problem"] = out["problem"] or f"language is “{bo['language']}”, not English: check the book"

    c = out["changes"]
    out["fix"] = ("relink" if current and how != "kept" and "hardcoverId" in c else
                  "link" if "hardcoverId" in c else
                  "edition" if "hardcoverEditionId" in c else
                  "language" if c else "ok")
    return out
