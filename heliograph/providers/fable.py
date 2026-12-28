"""Fable via its Firebase login + api.fable.co, ported from ShelfSync's fable/api.lua."""
import re
import time
import requests
from . import firebase
from urllib.parse import quote
from .base import (ChallengePause, Provider, AuthError, NeedsAuthor, ProviderError, Match, mapped_page,
                   clean_cover)
from ..matching import isbn_forms

API = "https://api.fable.co"
# Fable's public Firebase web key (shipped to every browser; not a secret)
FIREBASE_KEY = "AIzaSyDEnLDTjMQ9v-XaQ7pk6pJxKrpVbX_rr6U"
SIGN_IN = "https://www.googleapis.com/identitytoolkit/v3/relyingparty/verifyPassword"
SYSTEM_TYPE = {"want": "want_to_read", "reading": "current_reading", "read": "finished", "dnf": "did_not_finish"}
STATUS_BY_TYPE = {v: k for k, v in SYSTEM_TYPE.items()}
UA = "HardcoverSync/0.2 (ShelfSync-compatible)"


class Fable(ChallengePause, Provider):
    key, label = "fable", "Fable"
    HOME = "https://fable.co/"
    SUPPORTED = ("want", "reading", "read", "dnf")          # Fable has no Paused list
    CHECKS_EDITIONS = True
    ADD_PAGE = "https://forms.gle/zqT3aeCkX9DuYeSg9"        # Fable's book request form, for a book with no ISBN
    ADDS_FROM = "ISBN"

    def by_isbn(self, isbn):
        """Fable's own lookup by ISBN or ASIN (as its browser extension does): the book's id, or None."""
        code, d = self._req(f"/api/books/{quote(isbn, safe='')}")
        d = d.get("response", d) if isinstance(d, dict) else None
        return str(d["id"]) if code == 200 and isinstance(d, dict) and d.get("id") else None

    def add_to_catalog(self, goodreads_id, book):
        """Fable's browser extension's "save to a list": a book Fable doesn't have is made from its ISBN, title,
        author and cover, and goes on the list for its status. -> its Fable id, when Fable shows it."""
        isbn = book.isbn13 or book.isbn10
        if not isbn:
            raise ValueError("Fable adds a book from its ISBN, and Hardcover has none for your edition. Fable's "
                             f"book request form takes it instead: {self.ADD_PAGE}")
        if not book.authors:
            raise NeedsAuthor("Fable needs the book's author to add it, and Hardcover lists none for it. Add the "
                              "author on Hardcover, or add it here with the name you'd like Fable to show.")
        have = self.by_isbn(isbn)
        if have:
            return have
        ids = self._list_ids()
        lid = ids.get(SYSTEM_TYPE.get(book.status) or "want_to_read") or ids.get("want_to_read")
        if not lid:
            raise ProviderError("Fable: no list to put the book on")
        item = {"title": book.title, "author": (book.authors or [""])[0], "isbn": isbn, "favourite": False,
                "sort_value": 0, "source": "browser_ext"}
        if getattr(book, "cover", None):
            item["cover_image"] = book.cover
        if book.total_pages:
            item["page_count"] = book.total_pages
        code, d = self._req(f"/api/v2/users/{self._uid()}/book_lists/book_bulk", "POST",
                            {"add_to_bookshelf": False, "book_list_ids": [lid], "books": [item]})
        if not 200 <= (code or 0) < 300:
            why = (d.get("detail") or d.get("message") or d.get("error") or d) if isinstance(d, (dict, list)) else d
            raise ProviderError(f"Fable didn't take the book (HTTP {code}){': ' + str(why)[:200] if why else ''}")
        self.log.debug("Fable book_bulk answered: %s", str(d)[:500])
        return self.by_isbn(isbn)

    def __init__(self, config, log):
        super().__init__(config, log)
        self._lists = None

    # ---- auth
    def _store(self, s):
        self.cfg.update(id_token=s["id_token"], refresh_token=s["refresh_token"],
                        token_expires_at=time.time() + s["expires_in"])
        if s.get("email"):
            self.cfg["email"] = s["email"]
        self.config.save()

    def _login(self):
        pw = self.cfg.get("password")
        if not self.cfg.get("email") or not pw:
            raise AuthError("Fable: email/password not set")
        self._store(firebase.sign_in(SIGN_IN, FIREBASE_KEY, {"email": self.cfg["email"], "password": pw,
                                                             "returnSecureToken": True}))

    def _ensure_token(self, force=False):
        c = self.cfg
        if not force and c.get("id_token") and time.time() < c.get("token_expires_at", 0) - 60:
            return
        if c.get("refresh_token") and (s := firebase.refresh(FIREBASE_KEY, c["refresh_token"])):
            return self._store(s)
        self._login()

    def _req(self, path, method="GET", body=None, _retry=True):
        self.check_pause()
        self._ensure_token()
        r = requests.request(method, API + path, json=body, timeout=30, headers={
            "Authorization": "JWT " + self.cfg["id_token"], "Content-Type": "application/json", "User-Agent": UA})
        self.check_challenge(r)
        if r.status_code in (401, 403):
            if _retry:
                self._ensure_token(force=True)
                return self._req(path, method, body, False)
            raise AuthError("Fable rejected the login")
        try:
            data = r.json() if r.content else None
        except ValueError:
            data = None
        return r.status_code, data

    def _uid(self):
        if not self.cfg.get("user_id"):
            code, d = self._req("/api/settings/profile/")
            if code != 200 or not d or not d.get("id"):
                raise ProviderError(f"Fable: profile lookup failed (HTTP {code})")
            self.cfg["user_id"] = d["id"]
            self.config.save()
        return self.cfg["user_id"]

    # ---- Provider API
    def profile_url(self):
        code, d = self._req("/api/settings/profile/")
        url = (d or {}).get("url") if code == 200 else None             # e.g. https://fable.co/fabler/<name>-<id>
        return url if isinstance(url, str) else None

    def check_auth(self):
        self._uid()
        return "Fable login OK"

    def _books(self, q):
        code, d = self._req(f"/api/books/search/?auto={quote(q, safe='')}"
                            "&include=out_of_catalog&type=book&limit=20&offset=0")
        if code != 200 or d is None:
            raise ProviderError(f"Fable search failed (HTTP {code})")
        return ((d or {}).get("response") or {}).get("books") or []

    @staticmethod
    def _page(b):
        """The book's page on fable.co, as Fable's API gives it (its ids aren't part of the address)."""
        url = (b or {}).get("url") or (b or {}).get("canonical_url") or ""
        return url if url.startswith("https://fable.co/book/") else None

    def web_url(self, remote_id):
        """For "open ↗": the fable.co page of a linked book. One API request the first time, then remembered."""
        key = f"fable_url:{remote_id}"
        state = getattr(self, "state", None)
        if state is not None and state.get(key):
            return state.get(key)
        for attempt in (0, 1):                       # once more if Fable is busy for a moment
            code, d = self._req(f"/api/books/{remote_id}/")
            if code == 200 or code == 404 or attempt:
                break
            time.sleep(1)
        if code == 404:
            return None
        if code != 200:
            self.log.warning("Fable: couldn't look up the page of %s (HTTP %s)", remote_id, code)
            raise ProviderError(f"Fable answered HTTP {code}; try again in a moment")
        r = (d or {}).get("response") if isinstance(d, dict) else None
        b = (r.get("book") or r) if isinstance(r, dict) else {}
        url = self._page(b)
        if not url and (b.get("isbn") or b.get("title")):       # no address in the reply: Fable's search has one
            hit = next((x for x in self._books(b.get("isbn") or b["title"]) if str(x.get("id")) == remote_id), None)
            url = self._page(hit)
        if not url:
            self.log.warning("Fable: no page address for %s in Fable's reply", remote_id)
        if url and state is not None:
            state.set(key, url)
        return url

    def book_url(self, remote_id):
        # Heliograph looks the address up when you click (see web_url), so the book view costs no Fable requests
        return f"/api/open/fable/{remote_id}" if remote_id else None

    @classmethod
    def _cand(cls, b):
        return {"id": str(b["id"]), "title": b.get("title") or "", "isbn": b.get("isbn") or b.get("display_isbn"),
                "url": cls._page(b),
                "cover": clean_cover(b.get("cover_image")),
                "format": "audio" if b.get("audiobook") or b.get("audio_playlist") else None,
                "authors": [a.get("name") for a in (b.get("authors") or []) if a.get("name")] or ["Unknown Author"]}

    def search(self, query):
        return [self._cand(b) for b in self._books(query)] if query.strip() else []

    def parse_ref(self, text):
        """A Fable book id (a UUID), or a fable.co/book/... link. Those end in the book's ISBN, or for books without
        one in a Fable code (e.g. ...-by-brandon-sanderson-wPSzpunzYm); either is looked up with Fable's search."""
        t = (text or "").strip()
        m = re.search(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", t, re.I)
        if m:
            return m.group(1).lower()
        m = re.search(r"fable\.co/book/([^?#\s/]*?(\d{13}|\d{9}[\dXx]|(?<=-)[0-9A-Za-z]{8,12}))(?:[/?#]|$)", t)
        if m:
            hit = next((b for b in self._books(m.group(2)) if b.get("isbn") == m.group(2)), None)
            return str(hit["id"]) if hit else self._id_from_page(m.group(1))
        return None

    def _id_from_page(self, slug):
        """Fable's search misses some books its site has (Fullmetal Alchemist, Vol. 2 by its ISBN or title, say); the
        book's own page names its id. Only ever fable.co/book/<slug>, rebuilt here, never the address as pasted."""
        if not re.fullmatch(r"[0-9A-Za-z-]{1,200}", slug or ""):
            return None
        try:
            r = requests.request("GET", f"https://fable.co/book/{slug}", timeout=20, allow_redirects=False,
                                 headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
        except requests.RequestException:
            return None
        u = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        m = re.search(r'\\?"bookId\\?":\\?"(%s)' % u, r.text or "") if r.status_code == 200 else None
        return m.group(1) if m else None

    def lookup_isbn(self, isbn, want_audio=False):
        def forms(i):  # an ISBN in either form, else as is
            return isbn_forms(i) or ({str(i)} if i else set())
        cands = [self._cand(b) for b in self._books(isbn)]
        hit = next((c for c in cands if forms(c["isbn"]) & forms(isbn)), None)  # never just the first: another book
        if not hit and (bid := self.by_isbn(isbn)):      # Fable's own lookup finds some its search doesn't
            hit = {"id": bid, "title": None, "authors": [], "pages": None, "isbn": isbn}
        return self.finalize(dict(hit, isbn=isbn, want_audio=want_audio)) if hit else None

    def finalize(self, cand):
        """Refuse a book whose own edition is an audiobook or in another language (Settings)."""
        eds = self._editions(cand["id"])
        cur = next((e for e in eds if e.get("is_current_book")), None)
        problem = self.edition_problem(*self._meta(cur), want_audio=bool(cand.get("want_audio"))) if cur else None
        if problem:
            self.log.info("Fable: skipping %s for '%s': %s", cand["id"], cand.get("title") or "?", problem)
            return None
        return Match(cand["id"], self._edition_pages(cand["id"], cand.get("isbn"), eds))

    @staticmethod
    def _meta(e):
        return (((e or {}).get("language") or {}).get("name") or ""), (((e or {}).get("format") or {}).get("name")
                                                                       or "")

    def _editions(self, rid):
        code, d = self._req(f"/api/books/{rid}/editions/")
        return ((d or {}).get("results") if code == 200 else None) or []

    EDITIONS_PAGES = 5               # 20 editions a page

    def edition_list(self, remote_id):
        """For Find edition…: the linked book and the other editions Fable keeps of it, the linked one marked
        yours."""
        rows, path = [], f"/api/books/{remote_id}/editions/?limit=20&offset=0"
        for _ in range(self.EDITIONS_PAGES):
            code, d = self._req(path)
            if code != 200:
                if not rows:
                    raise ProviderError(f"Fable: couldn't list the editions (HTTP {code})")
                break
            rows += (d or {}).get("results") or []
            nxt = (d or {}).get("next") or ""
            if not nxt.startswith(API + "/api/"):
                break
            path = nxt[len(API):]
        eds = [{"id": str(e["id"]), "title": e.get("title") or "",
                "format": "audio" if e.get("audio_duration") else ((e.get("format") or {}).get("name") or ""),
                "pages": e.get("page_count"), "language": (e.get("language") or {}).get("name"),
                "year": (e.get("published_date") or "")[:4] or None, "isbn": e.get("display_isbn"),
                "cover": clean_cover(e.get("cover_image_small") or e.get("cover_image")),
                "yours": str(e["id"]) == str(remote_id)} for e in rows if e.get("id")]
        book = next((e for e in eds if e["yours"]), None)
        return {"book": dict(book) if book else {"id": str(remote_id)}, "editions": eds}

    def check_edition(self, remote_id):
        cur = next((e for e in self._editions(remote_id) if e.get("is_current_book")), None)
        return self._meta(cur) if cur else None

    def _edition_pages(self, rid, isbn, eds=None):
        """findEditionPageCount: edition by ISBN, else the current one, else any with a page count."""
        eds = eds if eds is not None else self._editions(rid)
        if not eds:
            return None
        def ok(e):
            return (e.get("page_count") or 0) > 0
        for pred in (lambda e: isbn and e.get("display_isbn") == isbn, lambda e: e.get("is_current_book"),
                     lambda e: True):
            for e in eds:
                if pred(e) and ok(e):
                    return e["page_count"]
        return None

    def _status(self, rid):
        code, d = self._req(f"/api/books/{rid}")
        return STATUS_BY_TYPE.get(((d or {}).get("response") or {}).get("status")) if code == 200 else None

    def read_state(self, remote_id):
        state = {"status": self._status(remote_id), "rating": None, "finished_dates": set(), "known": {"rating"}}
        code, ex = self._req(f"/api/users/{self._uid()}/reviews/{remote_id}")
        if code == 200 and isinstance(ex, dict):
            try:
                rating = float(ex.get("rating") or 0)                # Fable sends it as a string: "4.00"
            except (TypeError, ValueError):
                rating = 0
            state["rating"] = rating if rating > 0 else None
        elif code not in (200, 404):
            raise ProviderError(f"Fable: couldn't read your review (HTTP {code})")
        if state["status"] == "read":
            dates = self._read_dates(remote_id)
            state["finished_dates"] = {dates["finished"]} if dates["finished"] else set()
            state["started_dates"] = {dates["started"]} if dates["started"] else set()
            state["known"] |= {"finished_on", "started_on"}
        elif state["status"] == "reading":
            state["reading_since"] = self._read_dates(remote_id, "current_reading")["started"]
            state["known"].add("reading_since")
        return state

    def _read_dates(self, remote_id, which="finished"):
        """{"started", "finished"}: your dates for a book on the Finished list, each YYYY-MM-DD or None. Only full
        dates count (Fable also keeps a year, or a year and month, on their own)."""
        lid = self._list_ids().get(which)
        code, d = self._req(f"/api/v2/users/{self._uid()}/book_lists/{lid}/books/{remote_id}/") if lid else (404, None)
        if code == 404:
            return {"started": None, "finished": None}
        if code != 200 or not isinstance(d, dict):
            raise ProviderError(f"Fable: couldn't read your read dates (HTTP {code})")
        b = d.get("book") or {}

        def full(which):
            day = b.get(f"{which}_reading_at")
            return day[:10] if isinstance(day, str) and b.get(f"{which}_reading_date_type") in (None, "full") else None
        return {"started": full("started"), "finished": full("finished")}

    def _all_lists(self):
        """Every list on your account (shelves and your own lists), however many pages."""
        out, offset = [], 0
        for _ in range(200):                                 # a bound, should Fable ever keep saying "next"
            code, d = self._req(f"/api/v2/users/{self._uid()}/book_lists?limit=50&offset={offset}&media_type=book")
            if code != 200 or not isinstance(d, dict) or "results" not in d:
                raise ProviderError(f"Fable: could not load your lists (HTTP {code})")
            page = d["results"] or []
            out += page
            if not d.get("next") or len(page) < 50:
                break
            offset += 50
        return out

    def _list_ids(self):
        if self._lists is None:
            self._lists = {lst["system_type"]: lst["id"] for lst in self._all_lists()
                           if lst.get("type") == "system" and lst.get("system_type")}
        return self._lists

    def library(self):
        out, seen = [], set()
        for lid in self._list_ids().values():
            offset = 0
            while True:
                code, d = self._req(f"/api/v2/users/{self._uid()}/book_lists/{lid}/books?limit=50&offset={offset}")
                if code != 200 or not isinstance(d, dict):
                    raise ProviderError(f"Fable: couldn't read a list (HTTP {code})")
                for it in d.get("results") or []:
                    b = it.get("book") or {}
                    if b.get("id") and b["id"] not in seen:
                        seen.add(b["id"])
                        out.append({"id": str(b["id"]), "title": b.get("title") or "", "isbn": b.get("isbn"),
                                    "authors": [a.get("name") for a in b.get("authors") or [] if a.get("name")]})
                if not d.get("next"):
                    break
                offset += 50
        return out

    CAN_REMOVE = True

    def remove_book(self, remote_id):
        """Take the book off every Fable list (the same multiselect call the app uses, with no list selected)."""
        if self._status(remote_id) is None:
            return False
        ids = self._list_ids()
        code, _ = self._req(f"/api/v2/users/{self._uid()}/book_lists/book", "POST", {
            "type": "multiselect", "book_id": remote_id, "book_list_ids": [], "exclude_from": list(ids.values())})
        if not (200 <= (code or 0) < 300):
            raise ProviderError(f"Fable remove -> HTTP {code}")
        for wait in (0, 2, 4, 8):                    # Fable takes a few seconds to show it
            time.sleep(wait)
            if self._status(remote_id) is None:
                return True
        raise ProviderError("Fable didn't confirm the removal")

    sends_reading_start = True

    def set_status(self, remote_id, status, book):
        target = SYSTEM_TYPE.get(status)
        if not target:
            return
        if self._status(remote_id) != status:       # Fable 409s on a repeat add
            ids = self._list_ids()
            if target not in ids:
                raise ProviderError(f"Fable: no '{target}' list on this account")
            code, _ = self._req(f"/api/v2/users/{self._uid()}/book_lists/book", "POST", {
                "type": "multiselect", "book_id": remote_id, "book_list_ids": [ids[target]],
                "exclude_from": [ids[t] for t in SYSTEM_TYPE.values() if t != target and t in ids]})
            if not (200 <= (code or 0) < 300 or code == 409):
                raise ProviderError(f"Fable status update -> HTTP {code}")
        try:
            self._set_read_dates(remote_id, status, book)
        # the list is right: the dates don't fail it
        except (ProviderError, requests.RequestException, ValueError) as e:
            self.log.warning("Fable: read dates for '%s' not saved: %s", book.title, e)

    def _set_read_dates(self, remote_id, status, book):
        """Hardcover's dates for the read, sent as Fable's own "Edit read dates" does. Left to itself Fable stamps the
        day a book reached the Finished list, and keeps that finish date when the book goes back to Reading (which
        is what its year chart counts)."""
        fin, start = (book.finished_on or "")[:10], (book.started_on or "")[:10]
        if status == "read" and fin:
            body = {"status": "finished", "book_finished_at": fin, "book_finished_date_type": "full"}
            if start and start <= fin:
                body.update(book_started_at=start, book_started_date_type="full")
        elif status == "reading":
            body = {"status": "reading"}
            if not fin:
                body["book_finished_at"] = None                        # never finished on Hardcover: not finished here
            since = (getattr(book, "reading_since", None) or "")[:10]
            if since:
                body.update(book_started_at=since, book_started_date_type="full")
            if len(body) == 1:
                return
        else:
            return
        code, d = self._req(f"/api/users/{self._uid()}/books/{remote_id}/reading_status", "PATCH", body)
        if code == 404 and status == "reading":
            return                                                     # no dates kept for it yet: nothing to clear
        if not 200 <= (code or 0) < 300:
            raise ProviderError(f"Fable read dates -> HTTP {code}")
        kept = d if isinstance(d, dict) else {}
        if any(kept.get(k) != v for k, v in body.items() if k in ("book_started_at", "book_finished_at")):
            raise ProviderError("Fable didn't keep the read dates")

    supports_favorites = True
    FAVORITES = "favorites"

    def _favorites_list(self):
        return next((lst["id"] for lst in self._all_lists()
                     if (lst.get("name") or "").strip().lower() == self.FAVORITES), None)

    def _on_list(self, lid, remote_id, name="Favorites"):
        offset = 0
        while True:
            code, d = self._req(f"/api/v2/users/{self._uid()}/book_lists/{lid}/books?limit=50&offset={offset}")
            if code != 200:
                raise ProviderError(f"Fable: couldn't read your {name} list (HTTP {code})")
            res = (d or {}).get("results") or []
            if any(((x.get("book") or {}).get("id")) == remote_id for x in res):
                return True
            if len(res) < 50:
                return False
            offset += 50

    def set_favorite(self, remote_id, book, on=True):
        lid = self._favorites_list()
        if not lid:
            if not on:
                return False
            raise ProviderError("Fable: make a list called Favorites first")
        if self._on_list(lid, remote_id) == bool(on):
            return False
        code, _ = self._req(f"/api/v2/users/{self._uid()}/book_lists/book", "POST", {
            "type": "multiselect", "book_id": remote_id, "book_list_ids": [lid] if on else [],
            "exclude_from": [] if on else [lid]})
        if not (200 <= (code or 0) < 300 or code == 409):
            raise ProviderError(f"Fable favorites -> HTTP {code}")
        if self._on_list(lid, remote_id) != bool(on):
            raise ProviderError("Fable didn't keep the change to Favorites")
        return True

    supports_lists = True

    def _named_list(self, name, create=False):
        """The id of your own Fable list called `name` (any case); create=True makes it, public like Fable's own."""
        lid = next((lst["id"] for lst in self._all_lists() if lst.get("type") != "system"
                    and (lst.get("name") or "").strip().lower() == name.strip().lower()), None)
        if lid or not create:
            return lid
        code, d = self._req(f"/api/v2/users/{self._uid()}/book_lists", "POST", {"name": name, "privacy": "everyone"})
        if not (code and 200 <= code < 300) or not (d or {}).get("id"):
            raise ProviderError(f"Fable: couldn't make a '{name}' list (HTTP {code})")
        return d["id"]

    def set_on_list(self, remote_id, book, on, name):
        """Your Hardcover list `name` as your own Fable list of the same name, made the first time."""
        lid = self._named_list(name, create=on)
        if not lid or self._on_list(lid, remote_id, name) == bool(on):
            return False
        code, _ = self._req(f"/api/v2/users/{self._uid()}/book_lists/book", "POST", {
            "type": "multiselect", "book_id": remote_id, "book_list_ids": [lid] if on else [],
            "exclude_from": [] if on else [lid]})
        if not (200 <= (code or 0) < 300 or code == 409):
            raise ProviderError(f"Fable list -> HTTP {code}")
        if self._on_list(lid, remote_id, name) != bool(on):
            raise ProviderError(f"Fable didn't keep the change to your '{name}' list")
        return True

    def set_progress(self, remote_id, book, by_pages, remote_pages):
        body = {"status": "reading", "social_accounts": []}
        total = remote_pages or book.total_pages
        page = mapped_page(book, total)
        if by_pages and page is not None and total:
            body.update(current_page=int(page), page_count=int(total), selected_mode="page_count")
        elif book.percent is not None:
            body.update(current_percentage=int(book.percent), selected_mode="percentage")
        else:
            return
        code, _ = self._req(f"/api/books/{remote_id}/reading_progress", "POST", body)
        if code not in (200, 201):
            raise ProviderError(f"Fable progress -> HTTP {code}")

    supports_reviews = True

    def _my_review(self, remote_id):
        code, ex = self._req(f"/api/users/{self._uid()}/reviews/{remote_id}")
        if code not in (200, 404):
            raise ProviderError(f"Fable: couldn't load existing review (HTTP {code})")
        return ex if code == 200 and isinstance(ex, dict) else {}

    def get_review(self, remote_id, book):
        return self._my_review(remote_id).get("review") or None

    def set_review(self, remote_id, text, spoilers, book):
        ex = self._my_review(remote_id)
        rating = ex.get("rating") or getattr(book, "rating", None)
        if not rating:
            raise ProviderError("Fable only takes a review with a star rating: rate the book on Hardcover")
        body = {"rating": float(rating), "labels": ex.get("labels") or [], "review": text,
                "contains_spoilers": bool(spoilers), "did_not_finish": bool(ex.get("did_not_finish"))}
        if ex.get("id"):
            code, _ = self._req(f"/api/books/{remote_id}/reviews/{ex['id']}", "PATCH", body)
        else:
            code, _ = self._req(f"/api/books/{remote_id}/reviews", "POST", body)
        if not (code and 200 <= code < 300):
            raise ProviderError(f"Fable review -> HTTP {code}")

    def set_rating(self, remote_id, rating, book):
        code, ex = self._req(f"/api/users/{self._uid()}/reviews/{remote_id}")
        if code not in (200, 404):
            raise ProviderError(f"Fable: couldn't load existing review (HTTP {code})")
        ex = ex if code == 200 and ex else {}
        body = {"rating": float(rating), "labels": ex.get("labels") or [], "review": ex.get("review") or "",
                "contains_spoilers": bool(ex.get("contains_spoilers")),
                "did_not_finish": bool(ex.get("did_not_finish"))}
        if ex.get("id"):            # already reviewed: Fable refuses a second POST, the review itself is updated
            code, _ = self._req(f"/api/books/{remote_id}/reviews/{ex['id']}", "PATCH", body)
        else:
            code, _ = self._req(f"/api/books/{remote_id}/reviews", "POST", body)
        if not (code and 200 <= code < 300):
            raise ProviderError(f"Fable rating -> HTTP {code}")
