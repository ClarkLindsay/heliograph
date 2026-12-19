"""Goodreads via a replayed browser session, ported from ShelfSync's goodreads/api.lua + provider.lua.

Cookie handling:
  * no cookie saved  -> GET  <refresher>/cookie   (the refresher's cached cookie), saved to config
  * signed out       -> POST <refresher>/refresh  (75s timeout), saved, request retried once
  * WAF challenge    -> Goodreads' bot check (AWS WAF, HTTP 202) challenges single requests once traffic has been
                        steady for a while; the next request a few seconds later goes through with the same cookie, and
                        the refresher's /refresh hands back the same aws-waf-token. So a challenge means "slow down":
                        wait and retry the same request, and space requests further apart for a while. The refresher
                        is only the last resort before pausing Goodreads.
  * cookies Goodreads sets mid-session are kept in memory and replayed, except jwt_token (see merge_cookies)
Writes: shelf (/shelf/add_to_shelf), progress (/user_status.json), rating (/review/rate/<id>, quarter stars),
and the "date read" through the Next.js review editor's server action.
"""
import hashlib
import html as htmllib
import json
import re
import time
from urllib.parse import quote, urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from ..matching import isbn_forms
from .base import Provider, AuthError, BotCheck, ProviderError, TryLater, Match, mapped_page, clean_cover

BASE = "https://www.goodreads.com"
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:154.0) Gecko/20100101 Firefox/154.0"
SHELF = {"want": "to-read", "reading": "currently-reading", "read": "read",
         "paused": "paused", "dnf": "did-not-finish"}
REFRESHER_TIMEOUT = 75
REFRESH_TRIES = 3          # attempts at /refresh before giving up on a WAF/expired-session response
REFRESH_WAIT = 10          # seconds between those attempts
MAX_HOPS = 5
WAF_RETRY_WAITS = (10, 30, 60)   # seconds before each retry of a request Goodreads' bot check challenged
PAUSE_STEPS = (1, 4, 16)          # pauses while a page stays blocked, times waf_cooldown_minutes: 15 min, 1 h, 4 h
MY_BOOKS = "/review/list"  # the page its bot check blocks most: a check passed there only counts for a few minutes
SEARCH = "/search"         # blocked the same way. Most books are found without it
PAUSE_LOOK = 60            # seconds between looks for a new cookie during a pause
PACE_MAX = 20.0            # the widest gap between requests that challenges push pacing to (seconds)
PACE_EASE_AFTER = 20       # requests through without a challenge before that gap starts closing again
PAGE_TTL = 120             # a book page fetched for matching is reused by the read-back right after it
JSON = json.JSONDecoder()


# ---------- cookie refresher (github.com/Lyfts/goodreads-cookie-refresher)
REFRESHER_ACCOUNT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")      # the refresher's own rule for ACCOUNTS names


def account_url(base, account):
    """The refresher's base URL for one account: /accounts/<id> in multi-account mode; blank or "default" = the
    original single-account endpoints. A URL that already ends in /accounts/<id> is used as it is."""
    base, acct = (base or "").strip().rstrip("/"), (account or "").strip().lower()
    if not acct or acct == "default" or re.search(r"/accounts/[^/]+$", base):
        return base
    return f"{base}/accounts/{quote(acct, safe='')}"


def refresher_hint(r):
    body = (r.text or "").strip()[:200]
    return {401: "check Cookie Auto-Refresh Token matches the refresher's REFRESHER_AUTH_TOKEN",
            400: "the refresher has several accounts: set Cookie refresher account in Settings",
            404: f"unknown refresher account or wrong URL ({body or 'not found'})",
            503: "the refresher's browser isn't logged in to Goodreads for this account (log in via its noVNC page)",
            }.get(r.status_code, "check the refresher logs")


# ---------- small helpers (ported 1:1 where the plugin has an equivalent)
DROP_COOKIES = {"jwt_token"}     # a 5-minute token every book page sets; a browser works without it, and the plugin,
                                  # its refresher and goodreadskosync all drop it because a stale one gets requests
                                  # rejected


def merge_cookies(header, new):
    jar = {}
    for part in (header or "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            jar[k] = v
    jar.update(new)
    return "; ".join(f"{k}={v}" for k, v in jar.items() if k not in DROP_COOKIES)


def waf_cookie(header):
    """The bot-check part of a Cookie header, or None."""
    m = re.search(r"(?:^|;)\s*aws-waf-token=([^;]+)", header or "")
    return m.group(1).strip() if m else None


def autocomplete_results(items):
    """Search candidates from Goodreads' /book/auto_complete JSON (what its search box asks as you type)."""
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not str(it.get("bookId") or "").isdigit():
            continue
        a = it.get("author") if isinstance(it.get("author"), dict) else {}
        n = it.get("numPages")
        out.append({"id": str(it["bookId"]), "title": it.get("title") or it.get("bookTitleBare") or "",
                    "authors": [a["name"]] if a.get("name") else ["Unknown Author"],
                    "cover": clean_cover(it.get("imageUrl") or "") or None,
                    "pages": int(n) if isinstance(n, (int, float)) and n > 0 else None})
    return out


def _is_goodreads(url):
    p = urlparse(url)
    return p.scheme == "https" and p.netloc.lower() == "www.goodreads.com"


def _sign_in_url(u):
    u = (u or "").lower()
    return "/user/sign_in" in u or "signin" in u


def _sign_in_page(body):
    b = (body or "").lower()
    return "something wrong with your goodreads cookie" in b or ("/user/sign_in" in b and 'name="email"' in b)


def quarter_stars(rating):
    return int(float(rating) * 4 + 1e-9) / 4      # Goodreads takes 0.25-5 in quarter steps


def extract_csrf(html):
    m = (re.search(r'<meta\s+[^>]*name=["\']csrf-token["\']\s+[^>]*content=["\']([^"\']+)["\']', html)
         or re.search(r'<meta\s+[^>]*content=["\']([^"\']+)["\']\s+[^>]*name=["\']csrf-token["\']', html)
         or re.search(r'name=["\']authenticity_token["\']\s+value=["\']([^"\']+)["\']', html))
    return m.group(1) if m else None


def find_book_cache(data, query):
    if not isinstance(data, (dict, list)):
        return None
    if isinstance(data, dict):
        if ((data.get("ROOT_QUERY") or {}).get(query) or {}).get("__ref"):
            return data
        children = data.values()
    else:
        children = data
    for v in children:
        c = find_book_cache(v, query)
        if c:
            return c
    return None


def scripts(html, **attrs):
    """The page's <script> elements, found by a real HTML parser (a regex misses variants like </script >)."""
    return BeautifulSoup(html or "", "html.parser").find_all("script", **attrs)


def script_texts(html, **attrs):
    return [s.string or "" for s in scripts(html, **attrs)]


def book_page_pages(html, book_id):
    """numPages from the page's Apollo cache (findUserBook's scrape)."""
    query = 'getBookByLegacyId({"legacyId":"%s"})' % book_id
    for script in script_texts(html):
        if "getBookByLegacyId" not in script:
            continue
        try:
            data = json.loads(script)
        except ValueError:
            continue
        cache = find_book_cache(data, query)
        if cache:
            ref = cache["ROOT_QUERY"][query]["__ref"]
            n = ((cache.get(ref) or {}).get("details") or {}).get("numPages")
            return int(n) if isinstance(n, (int, float)) and n > 0 else None
    return None


def book_edition_meta(html, book_id):
    """(language, format) of the edition from the book page's Apollo cache; ("", "") if not shown."""
    _, node = book_apollo(html, book_id)
    det = (node or {}).get("details") or {}
    return ((det.get("language") or {}).get("name") or ""), (det.get("format") or "")


def book_apollo(html, book_id):
    query = 'getBookByLegacyId({"legacyId":"%s"})' % book_id
    for script in script_texts(html):
        if "getBookByLegacyId" not in script:
            continue
        try:
            data = json.loads(script)
        except ValueError:
            continue
        cache = find_book_cache(data, query)
        if cache:
            return cache, cache.get(cache["ROOT_QUERY"][query]["__ref"]) or {}
    return None, None


SHELF_STATUS = {"to-read": "want", "currently-reading": "reading", "read": "read",
                "paused": "paused", "did-not-finish": "dnf"}            # the shelves set_status writes them to


def viewer_shelf(html, book_id):
    """The signed-in user's shelf (and rating, if the page carries it) for a book, from the page's Apollo cache."""
    cache, book = book_apollo(html, book_id)
    if cache is None or "viewerShelving" not in book:
        return {"readable": False}
    sh = book["viewerShelving"]
    if sh is None:                                   # JSON null: not on any shelf
        return {"readable": True, "status": None, "rating": None, "rating_known": False}
    node = cache.get((sh or {}).get("__ref")) or sh
    shelf = (node.get("shelf") or {}).get("name")
    if not isinstance(shelf, str) or not shelf:
        return {"readable": False}
    review = node.get("review")
    if isinstance(review, dict) and "__ref" in review:
        review = cache.get(review["__ref"])
    rating, known = None, False
    for holder in (node, review):
        if isinstance(holder, dict) and "rating" in holder:
            known = True
            r = holder["rating"]
            rating = float(r) if isinstance(r, (int, float)) and r > 0 else None
            break
    return {"readable": True, "status": SHELF_STATUS.get(shelf), "rating": rating, "rating_known": known}


def parse_search_results(html):
    """Results as [{id,title,authors,cover}]. The Next.js page keeps each cover in a separate section from its
    title, in the same order, so they're zipped by position (as the plugin does)."""
    kca = [m.start() for m in re.finditer(r'data-testid="book-item-kca://book/', html)]
    out, seen = [], set()
    for idx, m in enumerate(re.finditer(r'data-testid="book-item-title"><a href="/book/show/(\d+)[^"]*">(.*?)</a>',
                                        html, re.S)):
        bid = m.group(1)
        if bid in seen:
            continue
        seen.add(bid)
        a = re.search(r'data-testid="name">([^<]+)</span>', html[m.end(): m.end() + 600])
        cover = None
        if idx < len(kca):
            c = re.search(r'data-testid="responsive-image"[^>]*?src="([^"]+)"', html[kca[idx]: kca[idx] + 1500])
            cover = clean_cover(htmllib.unescape(c.group(1))) if c else None
        out.append({"id": bid, "title": htmllib.unescape(m.group(2)).strip(),
                    "authors": [htmllib.unescape(a.group(1))] if a else ["Unknown Author"], "cover": cover})
    return out


# ---------- Next.js review-editor helpers (date read)
def next_flight(html):
    rows = []
    for script in script_texts(html):
        pos = 0
        while True:
            i = script.find("self.__next_f.push", pos)
            if i < 0:
                break
            a = script.find("[", i + len("self.__next_f.push"))
            if a < 0:
                break
            try:
                payload, end = JSON.raw_decode(script, a)
            except ValueError:
                break
            if isinstance(payload, list) and len(payload) > 1 and payload[0] == 1 and isinstance(payload[1], str):
                rows.append(payload[1])
            pos = end
    return "\n".join(rows) or None


def json_property(text, name, typ=None):
    needle, pos = f'"{name}":', 0
    while True:
        i = text.find(needle, pos)
        if i < 0:
            return None
        j = i + len(needle)
        while j < len(text) and text[j].isspace():
            j += 1
        try:
            value, _ = JSON.raw_decode(text, j)
            if typ is None or isinstance(value, typ):
                return value
        except ValueError:
            pass
        pos = i + len(needle)


def parse_review_state(html):
    flight = next_flight(html)
    if not flight:
        return None
    sessions = json_property(flight, "readingSessions", list) or []
    book_id = ((sessions[0].get("bookId") if sessions and isinstance(sessions[0], dict) else None)
               or (re.search(r'"bookId":"(kca://book/.*?)"', flight) or [None, None])[1]
               or (re.search(r'"id":"(kca://book/.*?)"', flight) or [None, None])[1])
    if not book_id:
        return None
    def first(*names):
        return next((v for n in names if (v := json_property(flight, n, str)) is not None), "")
    return {
        "book_id": book_id, "reading_sessions": sessions,
        "review_text": first("userFormattedText", "reviewText"),
        "private_notes": first("initialPrivateNotes", "privateNotes"),
        "post_to_blog": json_property(flight, "initialPostToBlog", bool) is True,
        "add_to_feed": json_property(flight, "initialAddToUpdateFeed", bool) is not False,
        "spoiler_status": json_property(flight, "spoilerStatus", bool) is True,
        "is_owned_edition": json_property(flight, "isAlreadyOwned", bool) is True,
    }


def chunk_paths(html):
    paths, seen = [], set()
    for tag in scripts(html, src=True):
        src = (tag.get("src") or "").strip()                 # the parser has already decoded &amp; etc.
        mm = re.match(r"^https://www\.goodreads\.com(/_next/static/chunks/[^?#]+)$", src)
        path = mm.group(1) if mm else src
        unrelated = ("/polyfills-" in path or "/webpack-" in path or "/app/not-found-" in path
                     or ("/app/review/edit/" in path and "/error-" in path))
        if (path.startswith("/_next/static/chunks/") and path.endswith(".js") and ".." not in path
                and not unrelated and path not in seen):
            paths.append(path)
            seen.add(path)
    return paths


def find_server_action_id(source, name):
    label, frm = f'"{name}"', 0
    while True:
        at = source.find(label, frm)
        if at < 0:
            return None
        prefix = source[max(0, at - 220): at]
        marker = prefix.rfind("createServerReference")
        if marker >= 0:
            m = re.search(r"createServerReference[^(]*\(\s*[\"']([0-9a-fA-F]+)[\"']", prefix[marker:] + label)
            if m and len(m.group(1)) >= 32:
                return m.group(1)
        frm = at + len(label)


SUMMON = re.compile(r"reviewEditor\.summon\(this,\s*\d+,\s*'(started_at|read_at)',"
                    r"\s*\{value:\s*(?:\"([^\"]*)\"|\{\s*\})\s*,"
                    r"\s*reading_session_id:\s*\"([^\"]+)\"")


def parse_read_list(html):
    """Rows of a 'My Books' table page: each book with its ISBNs and every reading session's start and finish
    (YYYY-MM-DD; Goodreads can also hold just a month or a year)."""
    out = []
    for tr in BeautifulSoup(html, "html.parser").select("tr.bookalike.review"):
        a = tr.select_one("td.field.title a[href*='/book/show/']")
        m = re.search(r"/book/show/(\d+)", a.get("href") or "") if a else None
        if not m:
            continue
        isbns = []
        for f in ("isbn13", "isbn"):
            td = tr.select_one(f"td.field.{f} .value")
            v = re.sub(r"[^0-9Xx]", "", td.get_text() if td else "").upper()
            if len(v) in (10, 13):
                isbns.append(v)
        sessions = {}
        for el in tr.select("td.field.date_started a[onclick], td.field.date_read a[onclick]"):
            mm = SUMMON.search(el.get("onclick") or "")
            if mm:
                which = "started" if mm.group(1) == "started_at" else "finished"
                sessions.setdefault(mm.group(3), {"started": None, "finished": None})[which] = mm.group(2) or None
        out.append({"id": m.group(1), "title": " ".join((a.get("title") or a.get_text(" ", strip=True)).split()),
                    "authors": [" ".join(x.get_text(" ", strip=True).split())
                                for x in tr.select("td.field.author a")][:1],
                    "isbns": isbns, "reads": list(sessions.values())})
    return out


EXCLUSIVE = set(SHELF.values()) | {"to-read", "currently-reading", "read", "did-not-finish", "dnf", "paused", "all"}


def date_parts(v):
    if not isinstance(v, dict):
        return None
    try:
        y, m, d = int(v["year"]), int(v["month"]), int(v["day"])
    except (KeyError, TypeError, ValueError):
        return None
    return (y, m, d) if y >= 1 and 1 <= m <= 12 and 1 <= d <= 31 else None


def prepare_finished_sessions(sessions, book_id, finished, stamp_ms, started=None, was=None):
    """-> (new_sessions, already_has_date, error). `started`: the read's start date, if known. `was`: the finish date
    this same read had before it was corrected on Hardcover."""
    fd = date_parts(finished)
    out = list(sessions)
    for i, s in enumerate(sessions):
        if isinstance(s, dict) and date_parts(s.get("endedDate")) == fd:
            sd = date_parts(s.get("startedDate"))
            if started and (sd is None or sd == fd) and date_parts(started) != fd:
                out[i] = {**s, "startedDate": started}        # no start, or the old same-day placeholder: fill it
                return out, False, None
            return out, True, None
    wd = date_parts(was)
    for i, s in enumerate(sessions):
        if wd and isinstance(s, dict) and date_parts(s.get("endedDate")) == wd:      # corrected: the same read, redated
            keep = date_parts(s.get("startedDate"))
            out[i] = {**s, "startedDate": started or (s["startedDate"] if keep and keep <= fd else None),
                      "endedDate": finished}
            return out, False, None
    for i, s in enumerate(sessions):
        if (isinstance(s, dict) and s.get("bookId") == book_id and s.get("state") == "READING"
                and not date_parts(s.get("endedDate"))
                and not ((date_parts(s.get("startedDate")) or (0, 0, 0)) > fd)):
            out[i] = {**s, "endedDate": finished}
            return out, False, None
    only = sessions[0] if len(sessions) == 1 and isinstance(sessions[0], dict) else None
    if only and not date_parts(only.get("startedDate")) and not date_parts(only.get("endedDate")):
        # the undated read Goodreads makes when a book is shelved as Read: date it rather than add a second read
        out[0] = {**only, "state": "COMPLETED", "startedDate": started, "endedDate": finished}
        return out, False, None
    if len(sessions) >= 25:
        return None, False, "Goodreads already has the maximum number of reading sessions"
    out.append({"__typename": "ReadingSession", "id": f"new-{stamp_ms}", "bookId": book_id,
                "state": "COMPLETED", "startedDate": started, "endedDate": finished})
    return out, False, None


def next_action_ok(response):
    m = re.search(r'"errors":"\$Q(\w+)"', response)
    if not m:
        return True
    row = re.search(r"[\r\n]" + re.escape(m.group(1)) + r":([^\r\n]+)", response)
    if not row:
        return False
    try:
        errors = json.loads(row.group(1))
    except ValueError:
        return False
    return isinstance(errors, list) and not errors


SESSIONS_TTL = 3600        # reading sessions read up front for a health check are trusted this long


class Goodreads(Provider):
    key, label = "goodreads", "Goodreads"
    HOME = "https://www.goodreads.com/"
    SUPPORTED = ("want", "reading", "read", "paused", "dnf")   # paused/dnf are write-only on Goodreads
    CHECKS_EDITIONS = True
    SEARCHES = 2          # each extra search is another request Goodreads' WAF counts

    def __init__(self, config, log):
        super().__init__(config, log)
        self._jar = None          # (saved cookie it belongs to, merged cookie)
        self._action_cache = None
        self._last_request = 0.0  # monotonic time of the last request to Goodreads (pacing)
        self._cooldown_until = 0.0
        self._blocked = None      # (path, pauses so far) while Goodreads keeps challenging that page
        self._paused_with = None  # (saved cookie, its bot-check cookie) when the pause began
        self._looked = 0.0        # monotonic time of the last look for a new one
        self._page_cache = {}     # book id -> (fetched at, response)
        # book pages via /book/show/<id>.xml (see _book_page) until that stops working
        self._xml_pages, self._xml_challenged = True, 0
        self._gap = 0.0           # extra spacing after bot-check challenges (0 = just request_delay_seconds)
        self._calm = 0            # requests through since the last challenge

    def _base_gap(self):
        return max(0.0, float(self.cfg.get("request_delay_seconds") or 0))

    def _pace(self):
        """Keep a steady gap between Goodreads requests. Steady traffic is what sets off its bot check (WAF), so this,
        widened for a while after each challenge (_challenged), is the main way to avoid them."""
        gap = max(self._base_gap(), self._gap)
        wait = self._last_request + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _challenged(self):
        """Goodreads' bot check challenged a request: double the gap between requests (up to PACE_MAX)."""
        self._gap = min(PACE_MAX, max(2 * self._base_gap(), 2 * self._gap, 2.0))
        self._calm = 0
        return self._gap

    def _went_through(self):
        """A request got through: after PACE_EASE_AFTER in a row, close the widened gap by a quarter."""
        self._calm += 1
        if self._gap and self._calm >= PACE_EASE_AFTER:
            self._calm = 0
            self._gap = 0.0 if self._gap * 0.75 <= self._base_gap() else self._gap * 0.75

    def _wait(self, seconds, why):
        self.waiting_on = why                             # shown in "busy" messages
        try:
            time.sleep(seconds)
        finally:
            self.waiting_on = None

    def _check_cooldown(self, url=""):
        left = self._cooldown_until - time.monotonic()
        page = self._one_page()
        if left > 0 and page and not urlparse(url).path.startswith(page):
            return                                        # only that page is blocked: the rest goes on
        if left > 0 and not self._new_cookie():
            mins = int(left // 60) + 1
            when = f"{mins} min" if mins < 60 else f"{mins // 60} h" + (f" {mins % 60} min" if mins % 60 else "")
            raise BotCheck(f"Goodreads: pausing after a WAF challenge that waiting and the refresher couldn't clear; "
                           f"trying again in {when}", self._todo())

    def _pause(self, path, minutes):
        """Leave Goodreads alone, for longer each time the same page is still blocked. -> the minutes."""
        n = self._blocked[1] if self._blocked else 0
        minutes *= PAUSE_STEPS[min(n, len(PAUSE_STEPS) - 1)]
        self._blocked = (path, n + 1)
        saved = self.cfg.get("cookie") or ""
        self._paused_with, self._looked = (saved, waf_cookie(saved)), time.monotonic()
        self._cooldown_until = time.monotonic() + minutes * 60
        return minutes

    def _new_cookie(self):
        """During a pause: True, ending it, once there's a cookie with a new bot-check part (someone opened Goodreads
        in the refresher's browser) or one you pasted. Asks the refresher only, never Goodreads."""
        old, waf = self._paused_with or ("", None)
        if (self.cfg.get("cookie") or "") == old:
            if time.monotonic() - self._looked < PAUSE_LOOK or not self.refresher_endpoint()[0]:
                return False
            self._looked = time.monotonic()
            if waf_cookie(self._refresher(False)) in (None, waf):
                self._paused_with = (self.cfg.get("cookie") or "", waf)
                return False
        self.log.info("Goodreads: there's a new cookie, so trying again now")
        self.end_pause()
        return True

    def _one_page(self):
        """My Books or search, when that's the page being blocked: Goodreads' other pages still work then. None
        when it's any other page."""
        return next((x for x in (MY_BOOKS, SEARCH) if self._blocked and self._blocked[0].startswith(x)), None)

    def resting(self):
        return self._cooldown_until > time.monotonic() and not self._one_page()

    def end_pause(self):
        """Try Goodreads again now."""
        self._cooldown_until = 0.0

    def try_now(self):
        """Test login: don't wait for a pause to run out, and if it's still blocked, the next pause is no longer."""
        if self._blocked and self._cooldown_until > time.monotonic():
            self._blocked = (self._blocked[0], self._blocked[1] - 1)
        self.end_pause()

    def _todo(self):
        own = self.refresher_endpoint()[2] == "yours"
        if own:
            return ("Your login is fine. Open the cookie refresher's browser window (its noVNC page, usually port "
                    "7900), click My Books and wait for your shelves to load. Then press Settings → Goodreads → "
                    "Test login within a few minutes: Goodreads only accepts the check for that long.")
        if self.refresher_endpoint()[0]:
            return "Your login is fine. Ask your admin to open My Books in the cookie refresher's browser window."
        return ("Your login is fine. Open My Books on Goodreads in your browser, then copy its cookie again into "
                "Settings → Goodreads.")

    # ---- cookie plumbing
    # set by the hub for non-admin users: () -> {"url", "token", "account"} | {"error"} | None
    shared_refresher = None

    def refresher_endpoint(self):
        """(base URL incl. /accounts/<id> if any, token, where it came from), or (None, None, reason).
        Your own Cookie Auto-Refresh URL wins; otherwise the admin's refresher, with the account the admin assigned you
        (the refresher can't tell callers apart, so users never pick that account themselves)."""
        own = (self.cfg.get("cookie_refresh_url") or "").strip().rstrip("/")
        if own:
            return (account_url(own, self.cfg.get("cookie_refresh_account")), self.cfg.get("cookie_refresh_token"),
                    "yours")
        shared = self.shared_refresher() if self.shared_refresher else None
        if not shared:
            return None, None, "no Cookie Auto-Refresh URL configured"
        if shared.get("error"):
            return None, None, shared["error"]
        return account_url(shared["url"], shared["account"]), shared.get("token"), "shared"

    def refresher_version(self):
        """-> (version or None, problem or None). The version comes from the refresher's /health, when it reports one
        (goodreads-cookie-refresher 1.1.1 doesn't yet; its version is only in the Docker image label)."""
        base, tok, source = self.refresher_endpoint()
        if not base:
            return None, source
        try:
            r = requests.get(base + "/health", headers={"X-Auth-Token": tok} if tok else {}, timeout=5)
            body = r.json() if r.status_code == 200 else {}
        except (requests.RequestException, ValueError) as e:
            return None, f"unreachable ({type(e).__name__})"
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        v = body.get("version") if isinstance(body, dict) else None
        return (str(v).lstrip("v") if v else None), None

    def _refresher(self, force):
        base, tok, source = self.refresher_endpoint()
        if not base:
            if source != "no Cookie Auto-Refresh URL configured":
                self.log.warning("Goodreads cookie refresher: %s", source)
            return None
        url = base + ("/refresh" if force else "/cookie")
        try:
            r = requests.request("POST" if force else "GET", url, headers={"X-Auth-Token": tok} if tok else {},
                                 timeout=REFRESHER_TIMEOUT if force else 10)
        except requests.RequestException as e:
            self.log.warning("Goodreads cookie refresher %s unreachable: %s", url, e)
            return None
        cookie = r.text.strip() if r.status_code == 200 else ""
        if not cookie:
            self.log.warning("Goodreads refresher %s returned HTTP %s - %s", url, r.status_code, refresher_hint(r))
            return None
        self.cfg["cookie"] = cookie
        self.config.save()
        return cookie

    def _refresh_with_retry(self):
        """The refresher can time out while its browser is busy (or sitting behind a WAF page); give it a few
        chances."""
        tries, wait = REFRESH_TRIES, REFRESH_WAIT
        try:
            for i in range(tries):
                # shown in "busy" messages
                self.waiting_on = f"waiting for the cookie refresher, attempt {i + 1}/{tries}"
                fresh = self._refresher(True)
                if fresh:
                    return fresh
                if i + 1 < tries:
                    self.log.info("Goodreads: cookie refresh failed, trying again in %ds (%d/%d)", wait, i + 2, tries)
                    time.sleep(wait)
            return None
        finally:
            self.waiting_on = None

    def _current_cookie(self):
        saved = self.cfg.get("cookie") or self._refresher(False) or ""
        if self._jar and self._jar[0] == saved:
            return self._jar[1]
        self._jar = (saved, merge_cookies(saved, {}))     # a pasted cookie may carry a jwt_token
        return self._jar[1]

    def _headers(self, custom=None):
        h = {"User-Agent": self.cfg.get("user_agent") or UA,
             "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
             "Accept-Language": "en-US,en;q=0.9", "Referer": BASE + "/", "Sec-Fetch-Site": "same-origin",
             "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1",
             "Upgrade-Insecure-Requests": "1", "DNT": "1"}
        h.update(custom or {})
        return h

    def _req(self, method, url, data=None, params=None, headers=None, challenge_ok=False, refusal_ok=False):
        """One Goodreads request, redirects followed. challenge_ok=True hands a bot-check challenge back to the caller
        (which has another way to get the page) instead of waiting it out. refusal_ok=True hands back a refusal (its
        r.refused is True), which may only mean that the form token sent with it is out of date."""
        self._check_cooldown(url)
        if method != "GET":
            self._page_cache.clear()                      # a write may change what the cached pages show
            self._sessions = None
        cookie = self._current_cookie()
        if not cookie:
            raise AuthError("Goodreads: no cookie set and the refresher gave none")
        sent_saved = self.cfg.get("cookie", "")
        refreshed, retries, hops, cur, meth = False, 0, 0, url, method
        r = None
        while True:
            first = hops == 0                             # the body and query go with the request itself, retries
            h = {**self._headers(headers), "Cookie": cookie}   # included, not with the redirects it leads to
            self._pace()
            r = requests.request(meth, cur, headers=h, data=data if first else None,
                                 params=params if first else None, allow_redirects=False, timeout=30)
            if _is_goodreads(cur) and r.cookies.get_dict():
                cookie = merge_cookies(cookie, r.cookies.get_dict())
                if self.cfg.get("cookie", "") == sent_saved:
                    self._jar = (sent_saved, cookie)
            loc = r.headers.get("location")
            waf = (bool(r.headers.get("x-amzn-waf-action")) or r.status_code == 202) and _is_goodreads(cur)
            expired = _is_goodreads(cur) and (r.status_code in (401, 403) or _sign_in_url(loc) or _sign_in_url(cur)
                                              or _sign_in_page(r.text))
            if waf:
                gap = self._challenged()
                if challenge_ok:
                    break
                # a challenge is for this one request: wait, then try again (not when the page was already blocked
                # before the last pause, and not My Books: waiting doesn't help there)
                path = urlparse(cur).path
                known = path.startswith(MY_BOOKS) or (self._blocked and self._blocked[0] == path)
                if retries < len(WAF_RETRY_WAITS) and not known:
                    wait = WAF_RETRY_WAITS[retries]
                    retries += 1
                    self.log.info("Goodreads: bot check (WAF challenge) on %s; retrying in %ds, and spacing requests "
                                  "%gs apart for a while", urlparse(cur).path, wait, gap)
                    self._wait(wait, f"Goodreads' bot check asked to slow down; retrying in {wait}s")
                    continue
            if expired and not waf and refusal_ok:
                break
            if waf or expired:
                if not refreshed:
                    refreshed = True
                    self.log.info("Goodreads: %s, asking the cookie refresher",
                                  "still blocked by its bot check" if waf else "expired session")
                    if waf:
                        self.waiting_on = "waiting for the cookie refresher"
                        try:
                            fresh = self._refresher(True)
                        finally:
                            self.waiting_on = None
                    else:
                        fresh = self._refresh_with_retry()
                    if fresh and fresh != cookie:
                        cookie, self._jar = merge_cookies(fresh, {}), (fresh, merge_cookies(fresh, {}))
                        sent_saved = fresh
                        continue
                if waf:
                    mins = max(0.0, float(self.cfg.get("waf_cooldown_minutes") or 0))
                    if mins:                              # stop instead of retrying into the same challenge
                        mins = self._pause(urlparse(cur).path, mins)
                        self.log.warning("Goodreads: still challenged after %d tries - "
                                         "leaving Goodreads alone for %g min",
                                         retries + 1, mins)
                    raise BotCheck("Goodreads is asking for a browser check (WAF challenge)", self._todo())
                base, _, why = self.refresher_endpoint()
                raise AuthError("Goodreads rejected the cookie (signed out)" + ("" if base else f"; {why}"))
            self._went_through()
            if self._blocked and self._blocked[0] == urlparse(cur).path:
                self._blocked = None                      # other pages can get through while this one is blocked
            is_redirect = r.status_code in (301, 302, 303, 307, 308) or (r.status_code == 200 and loc and loc != cur)
            if is_redirect and loc and hops < MAX_HOPS and meth in ("GET", "HEAD"):
                nxt = urljoin(cur, loc)
                if not _is_goodreads(nxt):
                    break
                cur, hops = nxt, hops + 1
                continue
            break
        r.final_url, r.refused = cur, bool(expired and not waf)
        return r

    # ---- what My Books is needed for: the form token every change is sent with, and your user id. Both last as long as
    # the Goodreads session, so they're kept (restarts included) rather than opening that page, the one its bot check
    # blocks most, before each change.
    def _session(self):
        """Which Goodreads session the cookie belongs to (a fingerprint)."""
        m = re.search(r"(?:^|;)\s*_session_id2=([^;]+)", self._current_cookie() or "")
        own = m.group(1).strip() if m else self.cfg.get("cookie") or ""
        return hashlib.sha256(own.encode()).hexdigest()[:16]

    def _remembered(self):
        """-> (form token, user id) kept for this session; None for what isn't known."""
        kept = str(self.cfg.get("session_info") or "").split(" ", 2)
        if len(kept) == 3 and kept[0] == self._session():
            return kept[2] or None, kept[1].strip("-") or None
        return None, None

    def _my_books(self):
        """Open My Books and keep what it tells. -> (the response, form token, user id)"""
        r = self._req("GET", BASE + "/review/list")          # redirects to /review/list/<your user id>
        tok = extract_csrf(r.text)
        m = re.search(r"/review/list/(\d+)", getattr(r, "final_url", "") or "")
        uid = m.group(1) if m else None
        if tok:
            info = f"{self._session()} {uid or '-'} {tok}"
            if self.cfg.get("session_info") != info:
                self.cfg["session_info"] = info
                self.config.save()
        return r, tok, uid

    def _csrf_token(self, fresh=False):
        tok = None if fresh else self._remembered()[0]
        # My Books, not the homepage: "/" is behind Goodreads' bot check (WAF) far more often, and both carry the token
        tok = tok or self._my_books()[1]
        if not tok:
            raise ProviderError("Goodreads: CSRF token not found on My Books")
        return tok

    def _user_id(self):
        uid = self._remembered()[1] or self._my_books()[2]
        if not uid:
            raise ProviderError("Couldn't find your Goodreads user id: check the Goodreads login in Settings")
        return uid

    def _post(self, url, data, custom, params=None, ok_codes=()):
        r = self._req("POST", url, data=data, params=params, refusal_ok=True,
                      headers={**custom, "X-CSRF-Token": self._csrf_token()})
        if r.refused:                                    # the kept token has run out, or the login has: a new one tells
            r = self._req("POST", url, data=data, params=params,
                          headers={**custom, "X-CSRF-Token": self._csrf_token(fresh=True)})
        if not (200 <= r.status_code < 300 or r.status_code in ok_codes):
            raise ProviderError(f"Goodreads POST {urlparse(url).path} -> HTTP {r.status_code}")
        return r

    XHR = {"X-Requested-With": "XMLHttpRequest", "Origin": BASE, "Sec-Fetch-Site": "same-origin",
           "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}

    EDITIONS_ON_HARDCOVER = 1        # its own editions page sets off its bot check; Hardcover links to each edition

    def book_url(self, remote_id):
        return f"{BASE}/book/show/{remote_id}"

    def parse_ref(self, text):
        m = re.search(r"/book/show/(\d+)", text or "") or re.fullmatch(r"\s*(\d+)\s*", text or "")
        return m.group(1) if m else None

    # ---- lookup
    def profile_url(self):
        uid = self._remembered()[1] or self._my_books()[2]
        return f"{BASE}/user/show/{uid}" if uid else None

    def library(self):
        from ..dates import gr_author
        return [{"id": r["id"], "title": r["title"], "authors": [gr_author(a) for a in r["authors"]],
                 "isbn": (r["isbns"] or [None])[0], "isbns": r["isbns"]} for r in self.reading_dates()]

    def reading_dates(self, progress=None):
        """Every book on your Goodreads shelves with its reading sessions, from the 'My Books' table, 100 a page."""
        uid, out = self._user_id(), []
        for page in range(1, 201):
            r = self._req("GET", f"{BASE}/review/list/{uid}", params={
                "shelf": "#ALL#", "per_page": "100", "view": "table", "sort": "date_added", "order": "a",
                "page": str(page)})
            if r.status_code != 200:
                raise ProviderError(f"Goodreads 'My Books' page {page} -> HTTP {r.status_code}")
            rows = parse_read_list(r.text)
            out += rows
            if progress:
                progress(len(out))
            if len(rows) < 100:
                break
        return out

    def refresher_status(self):
        """One line about the cookie refresher (for the Test button), or None if none is set up."""
        base, tok, source = self.refresher_endpoint()
        if not base:
            return None if source == "no Cookie Auto-Refresh URL configured" else f"refresher: {source}"
        try:
            r = requests.get(base + "/health", headers={"X-Auth-Token": tok} if tok else {}, timeout=10)
        except requests.RequestException as e:
            return f"refresher unreachable ({e.__class__.__name__})"
        if r.status_code != 200:
            return f"refresher HTTP {r.status_code}: {refresher_hint(r)}"
        try:
            h = r.json()
        except ValueError:
            return "refresher answered, but not with its status"
        who = h.get("account") or "default"
        return (f"refresher account '{who}' logged in" if h.get("logged_in") else
                f"refresher account '{who}' is NOT logged in: log in to Goodreads in its noVNC window "
                f"titled [ShelfSync: {who}]") + (" (shared by the admin)" if source == "shared" else "")

    def check_auth(self):
        r = self._my_books()[0]
        if r.status_code == 200 and "csrf-token" in r.text:
            extra = self.refresher_status()
            return "Goodreads cookie OK" + (f"; {extra}" if extra else "")
        raise AuthError(f"Goodreads: unexpected response checking the session (HTTP {r.status_code})")

    def _book_page(self, book_id, keep=False):
        """The book page. Matching keeps the page (keep=True) so the read-back that follows right after uses
        it instead of fetching it again; that read-back consumes it, so later reads always see a fresh page.

        /book/show/<id>.xml serves the very same page, and Goodreads' bot check leaves it alone: measured on
        2026-12-04 at about a page a second, 40 of 90 plain pages were challenged and none of 90 .xml ones. Book pages
        are most of what Heliograph loads, so they go there; if that address ever stops serving the book page, back
        to the plain one for good (until a restart)."""
        hit = self._page_cache.pop(str(book_id), None)
        if hit and time.monotonic() - hit[0] < PAGE_TTL:
            return hit[1]
        r = x = None
        if self._xml_pages:
            x = self._req("GET", f"{BASE}/book/show/{book_id}.xml", challenge_ok=True)
            if x.status_code == 200 and "getBookByLegacyId" in x.text:
                r, self._xml_challenged = x, 0
        if r is None:
            r = self._req("GET", f"{BASE}/book/show/{book_id}")
            if x is not None and x.status_code == 202:
                self._xml_challenged = getattr(self, "_xml_challenged", 0) + 1
            if x is not None and r.status_code == 200 and "getBookByLegacyId" in r.text and (
                    x.status_code == 200 or getattr(self, "_xml_challenged", 0) >= 3):
                # not the page the plain address serves, or challenged 3 times running
                self._xml_pages = False
                self.log.warning("Goodreads: the .xml book page stopped working (HTTP %s); using the regular page, "
                                 "which Goodreads' bot check challenges more often", x.status_code)
        if keep and r.status_code == 200:
            if len(self._page_cache) > 20:
                self._page_cache.clear()
            self._page_cache[str(book_id)] = (time.monotonic(), r)
        return r

    def _pages(self, book_id):
        try:
            r = self._book_page(book_id, keep=True)
            return book_page_pages(r.text, book_id) if r.status_code == 200 else None
        except (requests.RequestException, ProviderError):
            return None

    def _autocomplete(self, query):
        """Candidates from Goodreads' autocomplete, or None if it didn't answer with them (the caller then uses the
        search page). A few KB of JSON instead of a page, and Goodreads' bot check left it alone in testing on
        2026-12-04: none of 45 autocompletes challenged, against 18 of 45 searches sent in between. By ISBN it gave the
        shelved edition for 20 of 20 books; by title and author, the linked edition was among its few results for 19 of
        20."""
        r = self._req("GET", BASE + "/book/auto_complete", params={"format": "json", "q": query}, challenge_ok=True,
                      headers={"Accept": "application/json, text/javascript, */*; q=0.01",
                               "X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Mode": "cors",
                               "Sec-Fetch-Dest": "empty"})
        if r.status_code != 200:
            return None
        try:
            items = r.json()
        except ValueError:
            return None
        return autocomplete_results(items) if isinstance(items, list) else None

    def search_book(self, title, authors):
        """A book's first search goes to autocomplete; if it has nothing, the search page. Later searches for the
        same book, and Find edition…, use the search page, which lists more results."""
        query = " ".join([title] + list(authors))
        return self._autocomplete(query) or self.search(query)

    def search(self, query):
        try:
            r = self._req("GET", BASE + SEARCH, params={"q": query})
        except BotCheck as e:
            if self._one_page() != SEARCH or self._blocked[1] > len(PAUSE_STEPS):
                raise                                     # blocked for hours: worth telling you about
            raise TryLater("Goodreads' search page is blocked by its bot check for now; this book is tried again "
                           "at the next syncs") from e
        if r.status_code != 200:
            raise ProviderError(f"Goodreads search failed (HTTP {r.status_code})")
        m = re.search(r"/book/show/(\d+)", r.final_url)      # an exact single match redirects to the book page
        if m:
            ld = next(iter(script_texts(r.text, type="application/ld+json")), "")
            t = re.search(r'"name":"(.*?)","image"', ld)
            a = re.search(r'"author":\[\{"@type":"Person","name":"(.*?)"', ld)
            if not t:
                return []
            img = re.search(r'"image":"(.*?)","bookFormat"', ld)
            return [{"id": m.group(1), "title": htmllib.unescape(t.group(1)),
                     "authors": [htmllib.unescape(a.group(1))] if a else ["Unknown Author"],
                     "cover": clean_cover(htmllib.unescape(img.group(1))) if img else None}]
        return parse_search_results(r.text)

    def lookup_isbn(self, isbn, want_audio=False):
        """Autocomplete first; its hit counts only if the book page shows that ISBN (the search page, the fallback,
        sends an exact ISBN straight to its edition)."""
        hit = (self._autocomplete(isbn) or [None])[0]
        if hit and self._shows_isbn(hit["id"], isbn):
            return self.finalize(dict(hit, want_audio=want_audio))
        res = self.search(isbn)
        if len(res) == 1 or (res and self._shows_isbn(res[0]["id"], isbn)):    # one = sent straight to the edition
            return self.finalize(dict(res[0], want_audio=want_audio))
        return None

    def _shows_isbn(self, book_id, isbn):
        """Does the book's page carry this ISBN? (The page is kept: finalize() reuses it.)"""
        r = self._book_page(book_id, keep=True)
        _, node = book_apollo(r.text, book_id) if r.status_code == 200 else (None, None)
        det = (node or {}).get("details") or {}
        return bool(isbn_forms(isbn) & (isbn_forms(det.get("isbn")) | isbn_forms(det.get("isbn13"))))

    def finalize(self, cand):
        """Refuse audiobook / other-language editions (Settings), so find() moves on to the next candidate."""
        try:
            r = self._book_page(cand["id"], keep=True)
        except (requests.RequestException, ProviderError):
            return Match(cand["id"], None)
        if r.status_code != 200:
            return Match(cand["id"], None)
        problem = self.edition_problem(*book_edition_meta(r.text, cand["id"]), want_audio=bool(cand.get("want_audio")))
        if problem:
            self.log.info("Goodreads: skipping %s for '%s': %s", cand["id"], cand.get("title") or "?", problem)
            return None
        return Match(cand["id"], book_page_pages(r.text, cand["id"]))

    def check_edition(self, remote_id):
        r = self._book_page(remote_id)
        if r.status_code != 200:
            raise ProviderError(f"Goodreads book page HTTP {r.status_code}")
        return book_edition_meta(r.text, remote_id)

    def normalize_rating(self, rating):
        return quarter_stars(rating)

    def read_state(self, remote_id):
        r = self._book_page(remote_id)
        if r.status_code != 200:
            raise ProviderError(f"Goodreads book page HTTP {r.status_code}")
        v = viewer_shelf(r.text, remote_id)
        if not v["readable"]:
            raise ProviderError("Couldn't read your shelf from the Goodreads book page")
        state = {"status": v["status"], "rating": v["rating"], "finished_dates": set(),
                 "known": {"rating"} if v["rating_known"] else set()}
        kept = self.__dict__.get("_sessions")
        if v["status"] == "read" and kept and time.monotonic() - kept[0] < SESSIONS_TTL and str(remote_id) in kept[1]:
            # sessions read up front (prefetch_read_states): no editor needed
            from ..dates import full
            reads = kept[1][str(remote_id)]
            state["finished_dates"] = {r["finished"] for r in reads if full(r.get("finished"))}
            state["started_dates"] = {r["started"] for r in reads if full(r.get("started"))}
            state["known"] |= {"finished_on", "started_on"}
        elif (v["status"] == "reading" and kept and time.monotonic() - kept[0] < SESSIONS_TTL
              and str(remote_id) in kept[1]):
            from ..dates import full
            open_ = [r for r in kept[1][str(remote_id)] if not r.get("finished")]
            if len(open_) == 1:
                state["reading_since"] = open_[0]["started"] if full(open_[0].get("started")) else None
                state["known"].add("reading_since")
        elif v["status"] == "read":
            ed = self._req("GET", f"{BASE}/review/edit/{remote_id}")
            rs = parse_review_state(ed.text) if ed.status_code == 200 else None
            if rs:
                state["known"].add("finished_on")
                for sess in rs["reading_sessions"]:
                    d = date_parts(sess.get("endedDate")) if isinstance(sess, dict) else None
                    if d:
                        state["finished_dates"].add(f"{d[0]:04d}-{d[1]:02d}-{d[2]:02d}")
        return state

    def prefetch_read_states(self):
        """Before read_state() on many books (the health check): every shelf's reading sessions from 'My Books', 100
        books a page, so each book needs only its book page. Kept for SESSIONS_TTL; any write forgets them."""
        self._sessions = (time.monotonic(), {str(r["id"]): r.get("reads") or [] for r in self.reading_dates()})

    # ---- writes
    CAN_REMOVE = True

    def _shelved(self, remote_id):
        r = self._book_page(remote_id)
        if r.status_code != 200:
            raise ProviderError(f"Goodreads book page HTTP {r.status_code}")
        v = viewer_shelf(r.text, remote_id)
        if not v["readable"]:
            raise ProviderError("Couldn't read your shelf from the Goodreads book page")
        return v["status"]

    def remove_book(self, remote_id):
        """"Remove from my books": deletes the shelving (and its review/rating) for this book."""
        if self._shelved(remote_id) is None:
            return False
        r = self._post(BASE + f"/review/destroy/{remote_id}", {"_method": "post"}, {
            **self.XHR, "Referer": f"{BASE}/book/show/{remote_id}", "Accept": "text/javascript, text/html, */*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
                       ok_codes=(200, 201, 302, 303))
        self._page_cache.clear()
        if self._shelved(remote_id) is not None:
            raise ProviderError(f"Goodreads didn't confirm the removal (HTTP {r.status_code})")
        return True

    def set_status(self, remote_id, status, book):
        self._post(BASE + "/shelf/add_to_shelf", {"book_id": remote_id, "name": SHELF[status], "a": ""}, {
            **self.XHR, "X-Prototype-Version": "1.7", "Referer": BASE + "/",
            "Accept": "text/javascript, text/html, application/xml, text/xml, */*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})
        if status == "read" and book.finished_on:     # Hardcover's finish date; none there = none invented here
            try:
                self.set_date_finished(remote_id, book.finished_on, book.started_on,
                                       getattr(book, "finished_was", None))
            except (ProviderError, requests.RequestException, ValueError) as e:
                self.log.warning("Goodreads: finish date for '%s' not saved: %s", book.title, e)
        since = (getattr(book, "reading_since", None) or "")[:10]
        if status == "reading" and since:
            try:
                self.set_reading_start(remote_id, since)
            except (ProviderError, requests.RequestException, ValueError) as e:
                self.log.warning("Goodreads: start date for '%s' not saved: %s", book.title, e)

    sends_reading_start = True

    def set_reading_start(self, book_id, since):
        """The start date of the reading session in progress (Goodreads makes one when a book goes on Currently
        Reading). Your other sessions are sent back as they are; no session is made here."""
        edit_url = f"{BASE}/review/edit/{book_id}"
        r = self._req("GET", edit_url)
        state = parse_review_state(r.text) if r.status_code == 200 else None
        if not state:
            raise ProviderError(f"couldn't read the Goodreads review editor (HTTP {r.status_code})")
        old = state["reading_sessions"]
        open_ = [n for n, s in enumerate(old) if isinstance(s, dict) and not date_parts(s.get("endedDate"))]
        if len(open_) != 1:
            return                                        # none in progress, or more than one: nothing to choose from
        n, (y, m, d) = open_[0], (int(x) for x in since.split("-"))
        if date_parts(old[n].get("startedDate")) == (y, m, d):
            return
        new = [dict(s) for s in old]
        new[n]["startedDate"] = {"__typename": "NullableDate", "year": y, "month": m, "day": d}
        self._save_sessions(edit_url, r, state, new, "start date")

    def _save_sessions(self, edit_url, page, state, sessions, what):
        """Save reading sessions through the review editor's own save action, the rest of the review as it was."""
        action = self._action_id(page.text, edit_url)
        if not action:
            raise ProviderError("couldn't identify Goodreads' review-save action")
        book_id = edit_url.rsplit("/", 1)[1]
        payload = {"bookId": state["book_id"], "reviewText": state["review_text"],
                   "spoilerStatus": state["spoiler_status"],
                   "isOwnedEdition": state["is_owned_edition"], "privateNotes": state["private_notes"],
                   "postToBlog": state["post_to_blog"], "addToUpdateFeed": False, "readingSessions": sessions,
                   "initialReadingSessions": state["reading_sessions"]}
        tree = ('["",{"children":["review",{"children":["edit",{"children":[["id","%s","d"],'
                '{"children":["__PAGE__",{},null,null]},null,null]}]},null,null]},null,null,true]' % book_id)
        resp = self._req("POST", edit_url,
                         data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
                         headers={"Accept": "text/x-component", "Content-Type": "text/plain;charset=UTF-8",
                                  "Next-Action": action, "Next-Router-State-Tree": quote(tree, safe=""),
                                  "Referer": edit_url, "Origin": BASE, "Sec-Fetch-Site": "same-origin",
                                  "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        if resp.status_code != 200 or not next_action_ok(resp.text):
            raise ProviderError(f"Goodreads didn't confirm the {what} (HTTP {resp.status_code})")

    def set_progress(self, remote_id, book, by_pages, remote_pages):
        page = mapped_page(book, remote_pages)
        if by_pages and page is not None:
            field, val = "user_status[page]", page
        elif book.percent is not None:
            field, val = "user_status[percent]", book.percent
        else:
            return
        self._post(BASE + "/user_status.json",
                   {"user_status[book_id]": remote_id, field: val, "user_status[body]": ""},
                   {**self.XHR, "Accept": "*/*", "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})

    def set_rating(self, remote_id, rating, book):
        stars = quarter_stars(rating)
        if not 0.25 <= stars <= 5:
            self.log.warning("Goodreads: rating %s out of range, skipped", rating)
            return
        self._post(BASE + f"/review/rate/{remote_id}", "",
                   {"X-Requested-With": "XMLHttpRequest", "Accept": "*/*", "Origin": BASE,
                    "Referer": BASE + f"/review/edit/{remote_id}",
                    "Content-Type": "application/x-www-form-urlencoded"},
                   params={"no_lightbox": "true", "queue": "false", "stars_click": "true",
                           "rating": f"{stars:g}", "ref": "undefined"})

    def clear_rating(self, remote_id, book):
        """Take your stars off, as the site's "Clear rating" does (a rating of 0). True once the book page shows
        none."""
        self._post(BASE + f"/review/rate/{remote_id}", "",
                   {"X-Requested-With": "XMLHttpRequest", "Accept": "*/*", "Origin": BASE,
                    "Referer": BASE + f"/review/edit/{remote_id}",
                    "Content-Type": "application/x-www-form-urlencoded"},
                   params={"no_lightbox": "true", "queue": "false", "stars_click": "true", "rating": "0",
                           "ref": "undefined"})
        self._page_cache.pop(str(remote_id), None)
        now = self.read_state(remote_id) or {}
        return "rating" in (now.get("known") or ()) and now.get("rating") is None

    # ---- review text (the review editor's save action, everything else sent back unchanged)
    supports_reviews = True

    def _review_editor(self, book_id):
        edit_url = f"{BASE}/review/edit/{book_id}"
        r = self._req("GET", edit_url)
        if r.status_code != 200:
            raise ProviderError(f"review editor HTTP {r.status_code}")
        state = parse_review_state(r.text)
        if not state:
            raise ProviderError("couldn't read the Goodreads review editor state")
        return edit_url, r.text, state

    def get_review(self, remote_id, book):
        return self._review_editor(remote_id)[2]["review_text"] or None

    supports_favorites = True

    def _favorites_shelf(self):
        name = (self.cfg.get("favorites_shelf") or "favorites").strip().lower()
        return re.sub(r"[^a-z0-9_-]+", "-", name).strip("-") or "favorites"

    def _on_shelf(self, shelf, remote_id):
        """Is the book on this shelf of yours? Its review editor says so; My Books only if the editor can't be read."""
        r = self._req("GET", f"{BASE}/review/edit/{remote_id}")
        flight = (next_flight(r.text) if r.status_code == 200 else None) or ""
        tags = json_property(flight, "taggings", list)
        names = [((t.get("tag") or {}).get("name") if isinstance(t, dict) else None) for t in tags or []]
        if tags is not None and all(isinstance(n, str) for n in names):
            return shelf in [n.lower() for n in names]
        if '"viewerShelving":null' in flight:
            return False                                  # on none of your shelves
        return self._listed_on_shelf(shelf, remote_id)

    def _listed_on_shelf(self, shelf, remote_id):
        uid = self._user_id()
        for page in range(1, 51):
            r = self._req("GET", f"{BASE}/review/list/{uid}", params={
                "shelf": shelf, "per_page": "100", "view": "table", "page": str(page)})
            if r.status_code != 200:
                raise ProviderError(f"Goodreads shelf '{shelf}' -> HTTP {r.status_code}")
            # a shelf that doesn't exist (yet) shows your whole library: only a real one is marked as the selected shelf
            if page == 1 and not re.search(r'class="selectedShelf"[^>]*[?&;]tag=' + re.escape(shelf) + r'(?:&|")',
                                           r.text):
                return False
            rows = parse_read_list(r.text)
            if any(str(x["id"]) == str(remote_id) for x in rows):
                return True
            if len(rows) < 100:
                return False
        return False

    def set_favorite(self, remote_id, book, on=True):
        return self._set_shelf(self._favorites_shelf(), remote_id, on)

    supports_lists = True

    def set_on_list(self, remote_id, book, on, name):
        shelf = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-")[:35]
        if not shelf:
            raise ProviderError(f"Goodreads can't have a shelf called '{name}'")
        if shelf in EXCLUSIVE:                         # these say where a book is in your reading, not a list
            shelf += "-list"
        return self._set_shelf(shelf, remote_id, on)

    def _set_shelf(self, shelf, remote_id, on):
        if self._on_shelf(shelf, remote_id) == bool(on):
            return False
        self._post(BASE + "/shelf/add_to_shelf", {"book_id": remote_id, "name": shelf, "a": "" if on else "remove"}, {
            **self.XHR, "X-Prototype-Version": "1.7", "Referer": BASE + "/",
            "Accept": "text/javascript, text/html, application/xml, text/xml, */*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"})
        self._page_cache.clear()
        if self._on_shelf(shelf, remote_id) != bool(on):
            raise ProviderError(f"Goodreads didn't keep the change to your '{shelf}' shelf")
        return True

    supports_owned = True

    def set_owned(self, remote_id, book, owned=True):
        """Goodreads' "I own a copy of this edition" (the edition Heliograph linked), set in the review editor with
        everything else sent back as it is."""
        try:
            edit_url, html, state = self._review_editor(remote_id)
        except ProviderError:
            if self._shelved(remote_id) is None:       # no shelving, nothing to edit
                raise ProviderError("it isn't on your Goodreads shelves (Goodreads only marks a shelved book as owned; "
                                    "check it's linked to the edition on your shelves)") from None
            raise
        if bool(state["is_owned_edition"]) == bool(owned):
            return False
        action = self._action_id(html, edit_url)
        if not action:
            raise ProviderError("couldn't identify Goodreads' review-save action")
        payload = {"bookId": state["book_id"], "reviewText": state["review_text"],
                   "spoilerStatus": state["spoiler_status"],
                   "isOwnedEdition": bool(owned), "privateNotes": state["private_notes"],
                   "postToBlog": state["post_to_blog"], "addToUpdateFeed": state["add_to_feed"],
                   "readingSessions": state["reading_sessions"], "initialReadingSessions": state["reading_sessions"]}
        tree = ('["",{"children":["review",{"children":["edit",{"children":[["id","%s","d"],'
                '{"children":["__PAGE__",{},null,null]},null,null]}]},null,null]},null,null,true]' % remote_id)
        resp = self._req("POST", edit_url,
                         data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
                         headers={"Accept": "text/x-component", "Content-Type": "text/plain;charset=UTF-8",
                                  "Next-Action": action, "Next-Router-State-Tree": quote(tree, safe=""),
                                  "Referer": edit_url, "Origin": BASE, "Sec-Fetch-Site": "same-origin",
                                  "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        if resp.status_code != 200 or not next_action_ok(resp.text):
            raise ProviderError(f"Goodreads didn't confirm the change to owned (HTTP {resp.status_code})")
        after = self._review_editor(remote_id)[2]
        if bool(after["is_owned_edition"]) != bool(owned):
            raise ProviderError("Goodreads didn't keep the change to owned")
        if (after["review_text"] != state["review_text"]
                or len(after["reading_sessions"]) != len(state["reading_sessions"])):
            raise ProviderError("Goodreads changed the review or reads while marking it owned: check the book")
        return True

    def set_review(self, remote_id, text, spoilers, book):
        edit_url, html, state = self._review_editor(remote_id)
        action = self._action_id(html, edit_url)
        if not action:
            raise ProviderError("couldn't identify Goodreads' review-save action")
        payload = {"bookId": state["book_id"], "reviewText": text, "spoilerStatus": bool(spoilers),
                   "isOwnedEdition": state["is_owned_edition"], "privateNotes": state["private_notes"],
                   "postToBlog": state["post_to_blog"], "addToUpdateFeed": state["add_to_feed"],
                   "readingSessions": state["reading_sessions"], "initialReadingSessions": state["reading_sessions"]}
        tree = ('["",{"children":["review",{"children":["edit",{"children":[["id","%s","d"],'
                '{"children":["__PAGE__",{},null,null]},null,null]}]},null,null]},null,null,true]' % remote_id)
        resp = self._req("POST", edit_url,
                         data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
                         headers={"Accept": "text/x-component", "Content-Type": "text/plain;charset=UTF-8",
                                  "Next-Action": action, "Next-Router-State-Tree": quote(tree, safe=""),
                                  "Referer": edit_url, "Origin": BASE, "Sec-Fetch-Site": "same-origin",
                                  "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        if resp.status_code != 200 or not next_action_ok(resp.text):
            raise ProviderError(f"Goodreads didn't confirm the review (HTTP {resp.status_code})")
        after = self.get_review(remote_id, book) or ""
        if " ".join(after.split())[:60] != " ".join(text.split())[:60]:
            raise ProviderError("Goodreads didn't keep the review")

    # ---- date read (Next.js server action)
    def _action_id(self, html, referer):
        paths = chunk_paths(html)
        if not paths:
            return None
        key = "\n".join(paths)
        if not self._action_cache or self._action_cache["key"] != key:
            self._action_cache = {"key": key, "id": None, "checked": set()}
        c = self._action_cache
        if c["id"]:
            return c["id"]
        for path in reversed(paths):
            if path in c["checked"]:
                continue
            r = self._req("GET", BASE + path, headers={
                "Accept": "*/*", "Referer": referer, "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "script"})
            if r.status_code == 200:
                c["checked"].add(path)
                c["id"] = find_server_action_id(r.text, "submitReviewFormAction") or c["id"]
            elif r.status_code == 202:
                return None
            if c["id"]:
                return c["id"]
        return None

    def set_date_finished(self, book_id, finished_on=None, started_on=None, was=None):
        if finished_on and re.match(r"^\d{4}-\d{2}-\d{2}", finished_on):
            y, m, d = (int(x) for x in finished_on[:10].split("-"))
        else:
            t = time.localtime()
            y, m, d = t.tm_year, t.tm_mon, t.tm_mday
        finished = {"__typename": "NullableDate", "year": y, "month": m, "day": d}
        started = None
        if started_on and re.match(r"^\d{4}-\d{2}-\d{2}", started_on) and started_on[:10] <= finished_on[:10]:
            sy, sm, sd = (int(x) for x in started_on[:10].split("-"))
            started = {"__typename": "NullableDate", "year": sy, "month": sm, "day": sd}
        edit_url = f"{BASE}/review/edit/{book_id}"
        r = self._req("GET", edit_url)
        if r.status_code != 200:
            raise ProviderError(f"review editor HTTP {r.status_code}")
        state = parse_review_state(r.text)
        if not state:
            raise ProviderError("couldn't read the Goodreads review editor state")
        before = dict(zip(("year", "month", "day"), (int(x) for x in was.split("-")))) if was else None
        sessions, already, err = prepare_finished_sessions(state["reading_sessions"], state["book_id"],
                                                           finished, int(time.time() * 1000), started, before)
        if err:
            raise ProviderError(err)
        if already:
            return True
        action = self._action_id(r.text, edit_url)
        if not action:
            raise ProviderError("couldn't identify Goodreads' review-save action")
        payload = {"bookId": state["book_id"], "reviewText": state["review_text"],
                   "spoilerStatus": state["spoiler_status"], "isOwnedEdition": state["is_owned_edition"],
                   "privateNotes": state["private_notes"], "postToBlog": state["post_to_blog"],
                   "addToUpdateFeed": state["add_to_feed"], "readingSessions": sessions,
                   "initialReadingSessions": state["reading_sessions"]}
        tree = ('["",{"children":["review",{"children":["edit",{"children":[["id","%s","d"],'
                '{"children":["__PAGE__",{},null,null]},null,null]}]},null,null]},null,null,true]' % book_id)
        resp = self._req("POST", edit_url,
                         data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
                         headers={"Accept": "text/x-component", "Content-Type": "text/plain;charset=UTF-8",
                                  "Next-Action": action, "Next-Router-State-Tree": quote(tree, safe=""),
                                  "Referer": edit_url, "Origin": BASE, "Sec-Fetch-Site": "same-origin",
                                  "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        if resp.status_code != 200 or not next_action_ok(resp.text):
            raise ProviderError(f"Goodreads didn't confirm the finish date (HTTP {resp.status_code})")
        v = self._req("GET", edit_url)
        vs = parse_review_state(v.text) if v.status_code == 200 else None
        if vs and any(isinstance(s, dict) and date_parts(s.get("endedDate")) == date_parts(finished)
                      for s in vs["reading_sessions"]):
            return True
        raise ProviderError("Goodreads didn't confirm the finish date")
