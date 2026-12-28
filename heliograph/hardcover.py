"""Hardcover GraphQL client (official API). Hardcover is the source of truth: syncing only reads it. It writes only
when you press a button for it (Want to read, Tools → Hardcover cleanup) or turn on a BookOrbit option that says so
(owned books, reviews): add_want_to_read, add_owned, set_review, set_edition and set_read_dates.
Field names follow the ones ShelfSync's own Hardcover provider queries."""
import json
import time
from dataclasses import dataclass, field
from typing import Optional
import requests

API = "https://api.hardcover.app/v1/graphql"
STATUS = {1: "want", 2: "reading", 3: "read", 4: "paused", 5: "dnf"}
AUDIO_FORMAT = 2       # editions.reading_format_id: 1 Read, 2 Listened, 4 Ebook
FORMAT_NAMES = {1: "Print", 2: "Audiobook", 3: "Print", 4: "Ebook"}

UB_FIELDS = """
  id book_id edition_id status_id rating updated_at review_raw review_slate review_has_spoilers
  book { id slug title pages cached_image contributions { contribution author { name } } }
  edition { reading_format_id audio_seconds cached_image }
  user_book_reads(order_by: {id: desc}, limit: 1) { id progress_pages progress_seconds started_at finished_at }
  open_read: user_book_reads(where: {finished_at: {_is_null: true}}, order_by: {id: desc}, limit: 1) {
  id progress_pages progress_seconds started_at finished_at }
  last_finished: user_book_reads(where: {finished_at: {_is_null: false}}, order_by: {finished_at: desc}) {
  id started_at finished_at }
"""


EDITION = """id pages isbn_10 isbn_13 title contributions { contribution author { name } }
  book { contributions { contribution author { name } } }"""


GOODREADS_PLATFORM = 1           # Hardcover's id for Goodreads, for books added from there


class HardcoverError(Exception):
    pass


class HardcoverDailyLimit(HardcoverError):
    """Hardcover's daily request allowance is used up: waiting a few seconds won't help."""
    def __init__(self, seconds, limit=None):
        self.seconds = seconds
        h, m = divmod(max(1, round(seconds / 60)), 60)
        super().__init__(f"Hardcover's daily limit{f' of {limit} requests' if limit else ''} is used up; "
                         f"it resets in {f'{h}h ' if h else ''}{m}m")


@dataclass
class Book:
    ub_id: int
    title: str
    authors: list = field(default_factory=list)
    isbn13: Optional[str] = None
    isbn10: Optional[str] = None
    status: Optional[str] = None     # want | reading | read | paused | dnf
    pages: Optional[int] = None      # current progress, in pages of the user's edition
    total_pages: Optional[int] = None
    rating: Optional[float] = None   # 0-5
    book_id: Optional[int] = None
    edition_id: Optional[int] = None
    finished_on: Optional[str] = None   # YYYY-MM-DD of the latest read
    started_on: Optional[str] = None    # when that read started, if Hardcover knows
    reads: list = field(default_factory=list)   # finished reads, latest first: [{"id", "started", "finished"}]
    finished_was: Optional[str] = None  # set while sending: the date a service has for the latest read, if it's old
    reading_since: Optional[str] = None # start date of the read in progress (none finished), if Hardcover knows
    audio: bool = False                 # your Hardcover edition is an audiobook ("Listened")
    seconds: Optional[int] = None       # audiobook progress: time listened
    total_seconds: Optional[int] = None # audiobook length
    slug: Optional[str] = None          # the Hardcover book's slug (not stored)
    review: Optional[str] = None        # your Hardcover review, as plain text
    review_spoilers: bool = False
    cover: Optional[str] = None         # cover image URL; "" = Hardcover has none, None = not looked up yet
    hydrated: bool = False
    edition_title: Optional[str] = None # your edition's own title; and the book's editors (neither is stored)
    editors: list = field(default_factory=list)
    updated_at: Optional[str] = None    # when Hardcover last changed it (progress included), ISO

    @property
    def timed(self):
        """An audiobook whose progress Hardcover keeps as time listened: it's synced as a percentage."""
        return bool(self.audio and self.seconds is not None and self.total_seconds)

    @property
    def percent(self):
        if self.timed:
            return max(0, min(100, int(self.seconds * 100 / self.total_seconds + 0.5)))
        if self.pages is not None and self.total_pages:
            return max(0, min(100, int(self.pages * 100 / self.total_pages + 0.5)))
        return None

    @property
    def position(self):
        """How far along you are, as progress is tracked: the percentage for timed audiobooks, else the page."""
        return self.percent if self.timed else self.pages


def review_text(ub):
    """Your review as plain text. Where Hardcover's plain copy has run its paragraphs together ("Loved it.Sad end."),
    the breaks come back from its structured copy."""
    raw, slate = (ub.get("review_raw") or "").strip(), ub.get("review_slate")

    def text(node):
        if not isinstance(node, dict):
            return ""
        return str(node.get("text") or "") + "".join(text(c) for c in node.get("children") or [])
    doc = slate.get("document") if isinstance(slate, dict) else None
    blocks = [text(c).strip() for c in (doc.get("children") or [])] if isinstance(doc, dict) else []
    blocks = [b for b in blocks if b]
    if len(blocks) > 1 and raw == "".join(blocks):
        return "\n\n".join(blocks)
    return raw or None


def book_from_ub(ub: dict) -> Book:
    book = ub.get("book") or {}
    read, open_read, last = ((ub.get(k) or [{}])[0] for k in ("user_book_reads", "open_read", "last_finished"))
    if open_read and read.get("finished_at") and STATUS.get(ub.get("status_id")) in ("reading", "paused"):
        read = open_read                       # an older read was added after the one you're in the middle of
    authors = []
    for c in book.get("contributions") or []:
        role = (c.get("contribution") or "").strip().lower()
        if c.get("author") and role in ("", "author"):      # not narrators / illustrators / translators
            authors.append(c["author"]["name"])
    fin = read.get("finished_at")
    done = read if fin and fin >= (last.get("finished_at") or "") else last                        # the latest by date
    reads_done = [{"id": r.get("id"), "started": (r.get("started_at") or "")[:10] or None,
                   "finished": r["finished_at"][:10]} for r in ub.get("last_finished") or [] if r.get("finished_at")]
    ed = ub.get("edition") or {}
    asked = "cached_image" in book or "cached_image" in ed      # only queries that ask for covers can say there's none
    cover = (image_url(ed.get("cached_image")) or image_url(book.get("cached_image")) or "") if asked else None
    return Book(ub_id=ub["id"], title=book.get("title") or "", authors=authors, status=STATUS.get(ub.get("status_id")),
                pages=read.get("progress_pages"), total_pages=book.get("pages") or None, rating=ub.get("rating"),
                book_id=ub.get("book_id"), edition_id=ub.get("edition_id"), finished_on=done.get("finished_at") or None,
                started_on=done.get("started_at") or None, reads=reads_done,
                reading_since=(read.get("started_at") or None) if read and not read.get("finished_at") else None,
                audio=(ub.get("edition") or {}).get("reading_format_id") == AUDIO_FORMAT,
                seconds=read.get("progress_seconds"),
                total_seconds=(ub.get("edition") or {}).get("audio_seconds") or None, slug=book.get("slug"),
                review=review_text(ub),
                review_spoilers=bool(ub.get("review_has_spoilers")), cover=cover, updated_at=ub.get("updated_at"),)


# most browsers can't show these (1984's edition cover is a TIFF)
NOT_FOR_BROWSERS = (".tif", ".tiff", ".heic", ".heif")


def web_image(url):
    """True for an https image URL a browser can show."""
    return (isinstance(url, str) and url.startswith("https://")
            and not url.lower().split("?")[0].endswith(NOT_FOR_BROWSERS))


def image_url(img):
    """The https URL in a Hardcover cached_image (a dict, or the same as a JSON string), if a browser can show it;
    else None, so the book's own cover is used instead of the edition's."""
    if isinstance(img, str):
        try:
            img = json.loads(img)
        except ValueError:
            return None
    url = img.get("url") if isinstance(img, dict) else None
    return (url if web_image(url) else None)


class HardcoverClient:
    def __init__(self, token: str, session=None):
        """session: hardcover_login.Session, which keeps the token fresh when you signed in instead of pasting one."""
        self.session = session
        if session:
            token = session.token()
        token = self._bare(token)
        if not token:
            raise HardcoverError("Hardcover isn't connected yet (Settings → Hardcover)")
        self.token = token
        self._uid = None
        self.username = None
        self._ed_cache = {}

    @staticmethod
    def _bare(token):
        token = (token or "").strip()
        return token[7:].strip() if token.lower().startswith("bearer ") else token      # the account page shows it so

    def add_want_to_read(self, book_id):
        """Put a book on your Want to Read shelf (a new user_book). Only when you press the button for it."""
        return self.add_book({"book_id": int(book_id), "status_id": 1})

    def add_book(self, fields):
        """A new book in your library, from UserBookCreateInput's fields. -> its user_book id."""
        res = self._q("""mutation($o: UserBookCreateInput!) { insert_user_book(object: $o) { id error } }""",
                      {"o": fields})["insert_user_book"]
        if not res or res.get("error") or not res.get("id"):
            raise HardcoverError(f"Hardcover didn't add it: {(res or {}).get('error') or 'no response'}")
        return res["id"]

    def edition_details(self, ub_id):
        """What a service's own add-a-book form asks for, from your Hardcover edition: title, ISBN, pages, format,
        dates, language, publisher, cover."""
        d = self._q("""query($id: Int!) { user_books(where: {id: {_eq: $id}}) {
            book { title release_year }
            edition { title pages audio_seconds release_date isbn_13 isbn_10 edition_format reading_format { format }
                      language { language } publisher { name } cached_image } } }""", {"id": int(ub_id)})
        row = (d.get("user_books") or [{}])[0]
        bk, ed = row.get("book") or {}, row.get("edition") or {}
        return {"title": ed.get("title") or bk.get("title"), "pages": ed.get("pages"),
                "seconds": ed.get("audio_seconds"),
                "published": (ed.get("release_date") or "")[:10] or None,
                "year": bk.get("release_year") or (int(ed["release_date"][:4]) if ed.get("release_date") else None),
                "isbn": ed.get("isbn_13") or ed.get("isbn_10"),
                "format": (ed.get("reading_format") or {}).get("format"),
                "binding": ed.get("edition_format"), "language": (ed.get("language") or {}).get("language"),
                "publisher": (ed.get("publisher") or {}).get("name"), "cover": image_url(ed.get("cached_image"))}

    def formats(self, goodreads_ids=(), isbns=()):
        """The format Hardcover gives other sites' editions, for the edition pickers: {Goodreads id or ISBN:
        reading_format_id}. One request; whatever Hardcover doesn't know is left out."""
        gids, isbns = sorted({str(x) for x in goodreads_ids if x}), sorted({str(x) for x in isbns if x})
        if not gids and not isbns:
            return {}
        d = self._q("""query($g: [String!], $i: [String!]) {
            book_mappings(where: {platform_id: {_eq: 1}, external_id: {_in: $g}}) { external_id
              edition { reading_format_id } }
            editions(where: {_or: [{isbn_13: {_in: $i}}, {isbn_10: {_in: $i}}]}, limit: 200) {
              isbn_13 isbn_10 reading_format_id } }""", {"g": gids, "i": isbns})
        out = {}
        for m in d.get("book_mappings") or []:
            f = (m.get("edition") or {}).get("reading_format_id")
            if f:
                out[m["external_id"]] = f
        for e in d.get("editions") or []:
            for k in (e.get("isbn_13"), e.get("isbn_10")):
                if k and e.get("reading_format_id"):
                    out[k] = e["reading_format_id"]
        return out

    def credits(self, ub_id):
        """Everyone credited on your copy of the book, authors or not (a "Brand", an illustrator...), as Hardcover
        lists them."""
        d = self._q("""query($id: Int!) { user_books(where: {id: {_eq: $id}}) {
            book { contributions { contribution author { name } } }
            edition { contributions { contribution author { name } } } } }""", {"id": int(ub_id)})
        rows = (d.get("user_books") or [{}])[0] if d.get("user_books") else {}
        people = [c for part in ("edition", "book") for c in ((rows.get(part) or {}).get("contributions") or [])]
        return list(dict.fromkeys(c["author"]["name"] for c in people if (c.get("author") or {}).get("name")))

    def add_to_catalog(self, goodreads_id):
        """Add a book Hardcover doesn't have, from its Goodreads page (Hardcover's own import). -> (book id, edition id
        or None). The same page twice gives the same book."""
        res = self._q("""mutation($b: CreateBookFromPlatformInput!) {
            upsert_book(book: $b) { id edition_id errors } }""",
                      {"b": {"external_id": str(goodreads_id), "platform_id": GOODREADS_PLATFORM}})["upsert_book"]
        if not res or res.get("errors") or not res.get("id"):
            raise HardcoverError(f"Hardcover didn't add it: {(res or {}).get('errors') or 'no response'}")
        return res["id"], res.get("edition_id")

    def _q(self, query, variables=None):
        renewed = False
        for attempt in range(4):
            if self.session and not renewed:
                self.token = self._bare(self.session.token())
            r = requests.post(API, json={"query": query, "variables": variables or {}}, timeout=30, headers={
                "authorization": f"Bearer {self.token}", "content-type": "application/json",
                "user-agent": "HardcoverSync/0.3"})
            if r.status_code == 429:               # Hardcover allows ~60 req/min, and 5,000 a day
                try:
                    wait = int(r.headers.get("Retry-After") or 0)
                except ValueError:
                    wait = 0
                if wait > 120:                     # the daily allowance, not the per-minute one
                    raise HardcoverDailyLimit(wait, r.headers.get("X-Ratelimit-Daily-Limit"))
                time.sleep(10 * (attempt + 1))
                continue
            if r.status_code == 401 and self.session and not renewed:      # ended early: renew it once, then ask again
                renewed, fresh = True, self._bare(self.session.token(rejected=self.token))
                if fresh != self.token:
                    self.token = fresh
                    continue
            if r.status_code == 401:
                raise HardcoverError("Hardcover rejected the token (expired or wrong)")
            if r.status_code == 403 and "insufficient_scope" in r.text:
                raise HardcoverError("Heliograph's Hardcover sign-in isn't allowed to do that yet. Sign in to "
                                     "Hardcover again (Settings → Hardcover) to allow it")
            if r.status_code == 403:
                raise HardcoverError("Hardcover refused the request (HTTP 403): the token is wrong or expired, "
                                     "or the query isn't allowed")
            r.raise_for_status()
            j = r.json()
            if j.get("errors"):
                raise HardcoverError(str(j["errors"])[:400])
            return j["data"]
        raise HardcoverError("Hardcover rate limit; try again later")

    @property
    def user_id(self):
        if self._uid is None:
            me = self._q("query { me { id username } }")["me"]
            me = me[0] if isinstance(me, list) else me
            self._uid, self.username = me["id"], me.get("username")
        return self._uid

    def _books(self, where):
        out, offset = [], 0
        q = f"""query($w: user_books_bool_exp!, $o: Int!) {{
          user_books(where: $w, order_by: {{id: asc}}, limit: 100, offset: $o) {{ {UB_FIELDS} }} }}"""
        while True:
            rows = self._q(q, {"w": where, "o": offset})["user_books"]
            out += [book_from_ub(r) for r in rows]
            if len(rows) < 100:
                return out
            offset += 100

    def fetch_library(self):
        return self._books({"user_id": {"_eq": self.user_id}})

    # ---- your "Owned" list: what Hardcover shows as books you own (user_books.owned isn't connected to it)
    def list_books(self, slug):
        """One of your lists by slug ("owned", "favorites"): (its id, {book id: list_book id}); (None, {}) if none."""
        d = self._q("""query($s: String!) { me { lists(where: {slug: {_eq: $s}}) { id list_books { id book_id } } }
            }""",
                    {"s": slug})
        me = d["me"][0] if isinstance(d.get("me"), list) else d.get("me") or {}
        lst = (me.get("lists") or [None])[0]
        if not lst:
            return None, {}
        return lst["id"], {lb["book_id"]: lb["id"] for lb in lst.get("list_books") or []}

    def lists_with_books(self):
        """Every list of yours: [{"slug", "name", "books": {book ids}}]."""
        d = self._q("query { me { lists(order_by: {name: asc}) { slug name list_books { book_id } } } }")
        me = (d.get("me") or [{}])[0] if isinstance(d.get("me"), list) else d.get("me") or {}
        return [{"slug": x["slug"], "name": x["name"], "books": {lb["book_id"] for lb in x.get("list_books") or []}}
                for x in me.get("lists") or []]

    def my_lists(self):
        """Every list of yours with its entries: [{"id", "slug", "name", "books": {book id: list_book id}}]."""
        d = self._q("query { me { lists(order_by: {name: asc}) { id slug name list_books { id book_id } } } }")
        me = (d.get("me") or [{}])[0] if isinstance(d.get("me"), list) else d.get("me") or {}
        return [{"id": x["id"], "slug": x["slug"], "name": x["name"],
                 "books": {lb["book_id"]: lb["id"] for lb in x.get("list_books") or []}} for x in me.get("lists") or []]

    def create_list(self, name):
        """A new list of yours called `name`, only you can see (you can share it on Hardcover). -> its id."""
        r = self._q("mutation($o: ListInput!) { insert_list(object: $o) { id errors } }",
                    {"o": {"name": name, "privacy_setting_id": 3, "ranked": False}})["insert_list"] or {}
        if r.get("errors") or not r.get("id"):
            raise HardcoverError(f"Hardcover didn't make the list '{name}': {r.get('errors') or 'no id'}")
        return r["id"]

    def add_to_list(self, list_id, book_id):
        """Put a book on one of your lists. -> the new entry's id."""
        r = self._q("mutation($o: ListBookInput!) { insert_list_book(object: $o) { id } }",
                    {"o": {"list_id": int(list_id), "book_id": int(book_id)}})["insert_list_book"] or {}
        if not r.get("id"):
            raise HardcoverError("Hardcover didn't add the book to the list")
        return r["id"]

    def take_off_list(self, list_book_id):
        """Take one entry off a list (by the entry's id, as my_lists gives it)."""
        r = self._q("mutation($i: Int!) { delete_list_book(id: $i) { id } }", {"i": int(list_book_id)})
        if not (r.get("delete_list_book") or {}).get("id"):
            raise HardcoverError("Hardcover didn't take the book off the list")

    def book_ids(self, slugs):
        """{slug: Hardcover book id} for the slugs Hardcover knows."""
        out, slugs = {}, sorted({s for s in slugs if s})
        for i in range(0, len(slugs), 100):
            d = self._q("query($s: [String!]) { books(where: {slug: {_in: $s}}) { id slug } }", {"s": slugs[i:i + 100]})
            out.update({b["slug"]: b["id"] for b in d.get("books") or []})
        return out

    def owned_list(self):
        """(the Owned list's id, {book id: list_book id}); (None, {}) if your account has no Owned list."""
        return self.list_books("owned")

    def add_owned(self, book_id, edition_id=None):
        """Put a book on your Owned list. -> True if it was added, False if it was already there. Verifies."""
        list_id, have = self.owned_list()
        if not list_id:
            raise HardcoverError("Your Hardcover account has no Owned list")
        if int(book_id) in have:
            return False
        obj = {"list_id": list_id, "book_id": int(book_id)}
        if edition_id:
            obj["edition_id"] = int(edition_id)
        self._q("mutation($o: ListBookInput!) { insert_list_book(object: $o) { id } }", {"o": obj})
        for wait in self.LIST_SETTLE:                  # Hardcover can take a moment to show the new entry
            if int(book_id) in self.owned_list()[1]:
                return True
            time.sleep(wait)
        if int(book_id) in self.owned_list()[1]:
            return True
        raise HardcoverError("Hardcover didn't add the book to your Owned list")

    LIST_SETTLE = (1, 2, 4)                            # seconds between re-reads after adding to a list

    def fetch_reviewed(self):
        return self._books({"user_id": {"_eq": self.user_id}, "has_review": {"_eq": True}})

    def fetch_reading(self):
        return self._books({"user_id": {"_eq": self.user_id}, "status_id": {"_eq": 2}})

    def fetch_one(self, ub_id):
        rows = self._books({"user_id": {"_eq": self.user_id}, "id": {"_eq": int(ub_id)}})
        return rows[0] if rows else None

    def fetch_some(self, ub_ids):
        return self._books({"user_id": {"_eq": self.user_id}, "id": {"_in": [int(i) for i in ub_ids]}})

    def fetch_updated_since(self, iso_ts):
        if not iso_ts:
            return self.fetch_library()
        return self._books({"user_id": {"_eq": self.user_id}, "updated_at": {"_gt": iso_ts}})

    def cover_url(self, b: Book):
        """Cover of the user's edition (else the book), for the web UI only. None if unavailable."""
        key = ("e", b.edition_id) if b.edition_id else ("b", b.book_id)
        if key not in self._ed_cache.setdefault("covers", {}):
            try:
                url = self.covers([b]).get(b.ub_id) or None
            except Exception:
                url = None
            self._ed_cache["covers"][key] = url
        return self._ed_cache["covers"][key]

    def covers(self, books):
        """{ub_id: cover URL or ""} for several books in one request: the cover of your edition, else the book's."""
        eds = sorted({b.edition_id for b in books if b.edition_id})
        bks = sorted({b.book_id for b in books if b.book_id})
        if not eds and not bks:
            return {b.ub_id: "" for b in books}
        d = self._q("""query($e: [Int!], $b: [Int!]) {
          editions(where: {id: {_in: $e}}) { id cached_image }
          books(where: {id: {_in: $b}}) { id cached_image } }""", {"e": eds, "b": bks})
        ed_img = {r["id"]: image_url(r.get("cached_image")) for r in d.get("editions") or []}
        bk_img = {r["id"]: image_url(r.get("cached_image")) for r in d.get("books") or []}
        return {b.ub_id: ed_img.get(b.edition_id) or bk_img.get(b.book_id) or "" for b in books}

    # ---- edition cleanup: the only place Heliograph writes to Hardcover, and only when you press Apply
    def edition_cleanup(self, language):
        """Your books whose Hardcover edition is in another language, each with editions of the same book in
        `language` (most-used first) and a suggestion: the most-used one in the same reading format."""
        want = (language or "").strip().lower()
        if not want:
            return []
        q = """query($u: Int!, $o: Int!) { user_books(where: {user_id: {_eq: $u}}, order_by: {id: asc}, limit: 100,
            offset: $o) {
          id book_id book { title }
          edition { id title reading_format_id edition_format language { language } } } }"""
        rows, offset = [], 0
        while True:
            page = self._q(q, {"u": self.user_id, "o": offset})["user_books"]
            rows += page
            if len(page) < 100:
                break
            offset += 100
        eq = """query($b: Int!, $l: String!) { editions(where: {book_id: {_eq: $b}, language: {language: {_eq: $l}}},
          order_by: {users_count: desc_nulls_last}, limit: 8) { id title reading_format_id edition_format pages isbn_13
          users_count } }"""
        out = []
        for r in rows:
            e = r.get("edition") or {}
            lang = ((e.get("language") or {}).get("language") or "").strip()
            if not lang or lang.lower() == want:
                continue
            cands = self._q(eq, {"b": r["book_id"], "l": language.strip()})["editions"]
            same = [c for c in cands if c.get("reading_format_id") == e.get("reading_format_id")]
            out.append({"id": r["id"], "title": (r.get("book") or {}).get("title") or e.get("title") or "",
                        "current": {"id": e.get("id"), "title": e.get("title"), "language": lang,
                                    "format": FORMAT_NAMES.get(e.get("reading_format_id"), ""),
                                    "edition_format": e.get("edition_format")},
                        "candidates": [{"id": c["id"], "title": c.get("title"),
                                        "format": FORMAT_NAMES.get(c.get("reading_format_id"), ""),
                                        "edition_format": c.get("edition_format"), "pages": c.get("pages"),
                                        "isbn": c.get("isbn_13"), "users": c.get("users_count")} for c in cands],
                        "suggested": (same or cands or [{}])[0].get("id")})
        return out

    def set_review(self, ub_id, text):
        """Your review of one of your Hardcover books, from Markdown (Hardcover turns it into its own format)."""
        self.update_book(ub_id, {"review_markdown": text}, "the review")

    def update_book(self, ub_id, fields, what="the change"):
        """Set some of UserBookUpdateInput's fields on one of your books; the rest stay as they are."""
        res = self._q("""mutation($id: Int!, $o: UserBookUpdateInput!) { update_user_book(id: $id, object: $o) { id
            error } }""",
                      {"id": int(ub_id), "o": fields})["update_user_book"]
        if not res or res.get("error"):
            raise HardcoverError(f"Hardcover refused {what}: {(res or {}).get('error') or 'no response'}")

    def save_read(self, ub_id, read_id, fields):
        """Write one read as DatesReadInput's fields (read_id None: add one). An update replaces the whole record."""
        if read_id is None:
            res = self._q("""mutation($id: Int!, $o: DatesReadInput!) { insert_user_book_read(user_book_id: $id,
                user_book_read: $o) { id error } }""", {"id": int(ub_id), "o": fields})["insert_user_book_read"]
        else:
            res = self._q("""mutation($id: Int!, $o: DatesReadInput!) { update_user_book_read(id: $id, object: $o) { id
                error } }""", {"id": int(read_id), "o": fields})["update_user_book_read"]
        if not res or res.get("error"):
            raise HardcoverError(f"Hardcover refused the change: {(res or {}).get('error') or 'no response'}")
        return res.get("id")

    def set_edition(self, ub_id, edition_id, language=None):
        """Point one of your Hardcover books (and any reading session on the old edition) at another edition of the
        same book. Checks the edition really belongs to that book (and is in `language`, if given) before writing."""
        q = """query($id: Int!, $e: Int!) {
          user_books(where: {id: {_eq: $id}}) { id user_id book_id edition_id
            user_book_reads { id edition_id started_at finished_at progress_pages progress_seconds } }
          editions(where: {id: {_eq: $e}}) { id book_id language { language } } }"""
        d = self._q(q, {"id": int(ub_id), "e": int(edition_id)})
        ub, ed = (d.get("user_books") or [None])[0], (d.get("editions") or [None])[0]
        if not ub or ub.get("user_id") != self.user_id:
            raise HardcoverError("That book isn't in your Hardcover library")
        if not ed or ed["book_id"] != ub["book_id"]:
            raise HardcoverError("That edition belongs to a different book")
        got = ((ed.get("language") or {}).get("language") or "")
        if language and got.lower() != language.strip().lower():
            raise HardcoverError(f"That edition is {got or 'of unknown language'}, not {language}")
        old = ub["edition_id"]
        res = self._q("""mutation($id: Int!, $e: Int!) { update_user_book(id: $id, object: {edition_id: $e}) { id error
            } }""",
                      {"id": int(ub_id), "e": int(edition_id)})["update_user_book"]
        if not res or res.get("error"):
            raise HardcoverError(f"Hardcover refused the change: {(res or {}).get('error') or 'no response'}")
        moved = 0
        for rd in ub.get("user_book_reads") or []:
            if rd.get("edition_id") != old or old == int(edition_id):
                continue
            # the update takes the whole record: send the existing dates and progress back unchanged
            obj = {k: rd.get(k) for k in ("started_at", "finished_at", "progress_pages", "progress_seconds")}
            obj["edition_id"] = int(edition_id)
            r2 = self._q("""mutation($id: Int!, $o: DatesReadInput!) { update_user_book_read(id: $id, object: $o) { id
                error } }""",
                         {"id": rd["id"], "o": obj})["update_user_book_read"]
            if not r2 or r2.get("error"):
                raise HardcoverError("Edition changed, but a reading session wasn't: "
                                     f"{(r2 or {}).get('error') or 'no response'}")
            moved += 1
        for key in (("e", old), ("e", int(edition_id))):
            self._ed_cache.pop(key, None)
            self._ed_cache.get("covers", {}).pop(key, None)
        return {"old": old, "new": int(edition_id), "reads_moved": moved}

    # ---- reading dates (from Goodreads): read everything, write one read at a time when you press Apply
    def reading_dates(self):
        """Every book in your library with its edition ISBNs and all its reads (oldest first)."""
        q = """query($u: Int!, $o: Int!) { user_books(where: {user_id: {_eq: $u}}, order_by: {id: asc}, limit: 100,
            offset: $o) {
          id status_id book { title contributions { contribution author { name } } } edition { isbn_10 isbn_13 }
          user_book_reads(order_by: {id: asc}) { id started_at finished_at } } }"""
        out, offset = [], 0
        while True:
            page = self._q(q, {"u": self.user_id, "o": offset})["user_books"]
            for ub in page:
                b = book_from_ub(ub)
                ed = ub.get("edition") or {}
                out.append({"id": ub["id"], "title": b.title, "authors": b.authors, "status": b.status,
                            "isbns": [i for i in (ed.get("isbn_13"), ed.get("isbn_10")) if i],
                            "reads": [{"id": r["id"], "started": r.get("started_at"), "finished": r.get("finished_at")}
                                      for r in ub.get("user_book_reads") or []]})
            if len(page) < 100:
                return out
            offset += 100

    def set_read_dates(self, ub_id, read_id, started, finished, was=None):
        """Set one read's start and finish dates (read_id None: add a read). `was` = the (started, finished) you
        were shown; if Hardcover has something else now, nothing is written."""
        q = """query($id: Int!) { user_books(where: {id: {_eq: $id}}) { id user_id edition_id
          user_book_reads { id edition_id started_at finished_at progress_pages progress_seconds } } }"""
        ub = (self._q(q, {"id": int(ub_id)}).get("user_books") or [None])[0]
        if not ub or ub.get("user_id") != self.user_id:
            raise HardcoverError("That book isn't in your Hardcover library")
        if read_id is None:
            obj = {"started_at": started, "finished_at": finished, "edition_id": ub.get("edition_id")}
        else:
            rd = next((r for r in ub.get("user_book_reads") or [] if r["id"] == int(read_id)), None)
            if not rd:
                raise HardcoverError("That read is no longer on the book in Hardcover")
            if was is not None and (rd.get("started_at"), rd.get("finished_at")) != tuple(was):
                raise HardcoverError("Hardcover's dates changed since the scan: scan again")
            # the update takes the whole record: send the rest back unchanged
            obj = {k: rd.get(k) for k in ("edition_id", "progress_pages", "progress_seconds")}
            obj.update(started_at=started, finished_at=finished)
        return self.save_read(ub_id, read_id, obj)

    def read_progress(self, ub_ids):
        """{user_book id: percent} of each book's open read (the one in progress), for the ids given."""
        if not ub_ids:
            return {}
        rows = self._q("""query($i: [Int!]) { user_books(where: {id: {_in: $i}}) { id
            user_book_reads(where: {finished_at: {_is_null: true}}, order_by: {id: desc}, limit: 1) { progress } } }""",
                       {"i": [int(i) for i in ub_ids]}).get("user_books") or []
        return {r["id"]: float((r["user_book_reads"] or [{}])[0].get("progress") or 0) for r in rows}

    def hydrate_many(self, books):
        """hydrate() for many books: their editions fetched 100 per query instead of one query each."""
        ids = list(dict.fromkeys(b.edition_id for b in books
                                 if not b.hydrated and b.edition_id and ("e", b.edition_id) not in self._ed_cache))
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            rows = self._q("query($ids: [Int!]) { editions(where: {id: {_in: $ids}}) { %s } }" % EDITION,
                           {"ids": chunk}).get("editions") or []
            got = {r["id"]: r for r in rows}
            for e in chunk:
                self._ed_cache[("e", e)] = got.get(e) or {}
        for b in books:
            self.hydrate(b)

    def hydrate(self, b: Book):
        """Fill ISBNs and the user's edition page count (one cached query), as the plugin's editions do."""
        if b.hydrated:
            return
        key = ("e", b.edition_id) if b.edition_id else ("b", b.book_id)
        if key not in self._ed_cache and key[1]:
            if b.edition_id:
                q = "query($id: Int!) { editions(where: {id: {_eq: $id}}) { %s } }" % EDITION
            else:
                q = """query($id: Int!) { editions(where: {book_id: {_eq: $id}, _or: [{reading_format_id: {_is_null:
                    true}},
                       {reading_format_id: {_neq: 2}}]}, order_by: {users_count: desc_nulls_last}, limit: 1)
                       { %s } }""" % EDITION
            rows = self._q(q, {"id": key[1]}).get("editions") or []
            self._ed_cache[key] = rows[0] if rows else {}
        ed = self._ed_cache.get(key) or {}
        b.isbn13, b.isbn10 = ed.get("isbn_13") or b.isbn13, ed.get("isbn_10") or b.isbn10
        if ed.get("pages"):
            b.total_pages = ed["pages"]
        b.edition_title = ed.get("title") or None
        people = (ed.get("contributions") or []) + ((ed.get("book") or {}).get("contributions") or [])
        b.editors = list(dict.fromkeys(c["author"]["name"] for c in people if c.get("author")
                                       and "editor" in (c.get("contribution") or "").lower()))
        b.hydrated = True
