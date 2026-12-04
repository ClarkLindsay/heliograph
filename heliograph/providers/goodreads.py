"""Goodreads via a replayed browser session, ported from ShelfSync's goodreads/api.lua + provider.lua.

Cookie handling (same as the plugin):
  * no cookie saved           -> GET  <refresher>/cookie   (the refresher's cached cookie), saved to config
  * WAF challenge / signed out -> POST <refresher>/refresh  (75s timeout), saved, request retried once
  * cookies Goodreads sets mid-session are kept in memory and replayed
Writes: shelf (/shelf/add_to_shelf), progress (/user_status.json), rating (/review/rate/<id>, quarter stars),
and the "date read" through the Next.js review editor's server action.
"""
import html as htmllib, json, re, time
from urllib.parse import quote, urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from .base import Provider, AuthError, ProviderError, Match, mapped_page, clean_cover

BASE = "https://www.goodreads.com"
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:154.0) Gecko/20100101 Firefox/154.0"
SHELF = {"want": "to-read", "reading": "currently-reading", "read": "read",
         "paused": "paused", "dnf": "did-not-finish"}
REFRESHER_TIMEOUT = 75
REFRESH_TRIES = 3          # attempts at /refresh before giving up on a WAF/expired-session response
REFRESH_WAIT = 10          # seconds between those attempts
MAX_HOPS = 5
CSRF_TTL = 15 * 60         # reuse My Books' CSRF token this long instead of re-fetching it before every write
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
def merge_cookies(header, new):
    jar = {}
    for part in (header or "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            jar[k] = v
    jar.update(new)
    return "; ".join(f"{k}={v}" for k, v in jar.items())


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


SHELF_STATUS = {"to-read": "want", "currently-reading": "reading", "read": "read"}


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
    for idx, m in enumerate(re.finditer(r'data-testid="book-item-title"><a href="/book/show/(\d+)[^"]*">(.*?)</a>', html, re.S)):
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
    first = lambda *names: next((v for n in names if (v := json_property(flight, n, str)) is not None), "")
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
        if path.startswith("/_next/static/chunks/") and path.endswith(".js") and ".." not in path \
                and not unrelated and path not in seen:
            paths.append(path); seen.add(path)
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


SUMMON = re.compile(r"reviewEditor\.summon\(this,\s*\d+,\s*'(started_at|read_at)',\s*\{value:\s*(?:\"([^\"]*)\"|\{\s*\})\s*,"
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
                sessions.setdefault(mm.group(3), {"started": None, "finished": None})[
                    "started" if mm.group(1) == "started_at" else "finished"] = mm.group(2) or None
        out.append({"id": m.group(1), "title": " ".join((a.get("title") or a.get_text(" ", strip=True)).split()),
                    "authors": [" ".join(x.get_text(" ", strip=True).split()) for x in tr.select("td.field.author a")][:1],
                    "isbns": isbns, "reads": list(sessions.values())})
    return out


def date_parts(v):
    if not isinstance(v, dict):
        return None
    try:
        y, m, d = int(v["year"]), int(v["month"]), int(v["day"])
    except (KeyError, TypeError, ValueError):
        return None
    return (y, m, d) if y >= 1 and 1 <= m <= 12 and 1 <= d <= 31 else None


def prepare_finished_sessions(sessions, book_id, finished, stamp_ms, started=None):
    """-> (new_sessions, already_has_date, error). `started`: the read's start date, if known."""
    fd = date_parts(finished)
    out = list(sessions)
    for i, s in enumerate(sessions):
        if isinstance(s, dict) and date_parts(s.get("endedDate")) == fd:
            sd = date_parts(s.get("startedDate"))
            if started and (sd is None or sd == fd) and date_parts(started) != fd:
                out[i] = {**s, "startedDate": started}        # no start, or the old same-day placeholder: fill it
                return out, False, None
            return out, True, None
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
        self._csrf = None         # (token, fetched at)
        self._page_cache = {}     # book id -> (fetched at, response)

    def _pace(self):
        """Keep a steady gap between Goodreads requests. Rapid bursts (an import does ~10 per book) are what
        set off its WAF challenges, so this is the main way to avoid them."""
        gap = max(0.0, float(self.cfg.get("request_delay_seconds") or 0))
        wait = self._last_request + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _check_cooldown(self):
        left = self._cooldown_until - time.monotonic()
        if left > 0:
            raise AuthError(f"Goodreads: pausing after a WAF challenge the refresher couldn't clear; "
                            f"trying again in {int(left // 60) + 1} min")

    # ---- cookie plumbing
    shared_refresher = None     # set by the hub for non-admin users: () -> {"url", "token", "account"} | {"error"} | None

    def refresher_endpoint(self):
        """(base URL incl. /accounts/<id> if any, token, where it came from), or (None, None, reason).
        Your own Cookie Auto-Refresh URL wins; otherwise the admin's refresher, with the account the admin assigned you
        (the refresher can't tell callers apart, so users never pick that account themselves)."""
        own = (self.cfg.get("cookie_refresh_url") or "").strip().rstrip("/")
        if own:
            return account_url(own, self.cfg.get("cookie_refresh_account")), self.cfg.get("cookie_refresh_token"), "yours"
        shared = self.shared_refresher() if self.shared_refresher else None
        if not shared:
            return None, None, "no Cookie Auto-Refresh URL configured"
        if shared.get("error"):
            return None, None, shared["error"]
        return account_url(shared["url"], shared["account"]), shared.get("token"), "shared"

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
        """The refresher can time out while its browser is busy (or sitting behind a WAF page); give it a few chances."""
        tries, wait = REFRESH_TRIES, REFRESH_WAIT
        try:
            for i in range(tries):
                self.waiting_on = f"waiting for the cookie refresher, attempt {i + 1}/{tries}"   # shown in "busy" messages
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
        self._jar = (saved, saved)
        return saved

    def _headers(self, custom=None):
        h = {"User-Agent": self.cfg.get("user_agent") or UA,
             "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
             "Accept-Language": "en-US,en;q=0.9", "Referer": BASE + "/", "Sec-Fetch-Site": "same-origin",
             "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1",
             "Upgrade-Insecure-Requests": "1", "DNT": "1"}
        h.update(custom or {})
        return h

    def _req(self, method, url, data=None, params=None, headers=None):
        self._check_cooldown()
        if method != "GET":
            self._page_cache.clear()                      # a write may change what the cached pages show
        cookie = self._current_cookie()
        if not cookie:
            raise AuthError("Goodreads: no cookie set and the refresher gave none")
        sent_saved = self.cfg.get("cookie", "")
        refreshed, cur, meth = False, url, method
        r = None
        for hop in range(MAX_HOPS + 1):
            h = {**self._headers(headers), "Cookie": cookie}
            self._pace()
            r = requests.request(meth, cur, headers=h, data=data if hop == 0 else None,
                                 params=params if hop == 0 else None, allow_redirects=False, timeout=30)
            if _is_goodreads(cur) and r.cookies.get_dict():
                cookie = merge_cookies(cookie, r.cookies.get_dict())
                if self.cfg.get("cookie", "") == sent_saved:
                    self._jar = (sent_saved, cookie)
            loc = r.headers.get("location")
            waf = bool(r.headers.get("x-amzn-waf-action")) or r.status_code == 202
            expired = (r.status_code in (401, 403) or _sign_in_url(loc) or _sign_in_url(cur)
                       or _sign_in_page(r.text))
            if (waf or expired) and _is_goodreads(cur):
                if not refreshed:
                    refreshed = True
                    self.log.info("Goodreads: %s, asking the cookie refresher", "WAF challenge" if waf else "expired session")
                    fresh = self._refresh_with_retry()
                    if fresh and fresh != cookie:
                        cookie, self._jar = fresh, (fresh, fresh)
                        sent_saved = fresh
                        self._csrf = None                 # the token belongs to the old session
                        continue
                if waf:
                    mins = max(0.0, float(self.cfg.get("waf_cooldown_minutes") or 0))
                    if mins:                              # stop instead of retrying into the same challenge
                        self._cooldown_until = time.monotonic() + mins * 60
                        self.log.warning("Goodreads: WAF challenge not cleared - leaving Goodreads alone for %g min", mins)
                base, _, why = self.refresher_endpoint()
                raise AuthError("Goodreads rejected the cookie (WAF challenge or signed out)" + ("" if base else f"; {why}"))
            is_redirect = r.status_code in (301, 302, 303, 307, 308) or (r.status_code == 200 and loc and loc != cur)
            if is_redirect and loc and hop < MAX_HOPS and meth in ("GET", "HEAD"):
                nxt = urljoin(cur, loc)
                if not _is_goodreads(nxt):
                    break
                cur = nxt
                continue
            break
        r.final_url = cur
        return r

    def _csrf_token(self, fresh=False):
        if not fresh and self._csrf and time.monotonic() - self._csrf[1] < CSRF_TTL:
            return self._csrf[0]
        # My Books, not the homepage: "/" is behind Goodreads' bot check (WAF) far more often, and both carry the token
        r = self._req("GET", BASE + "/review/list")
        tok = extract_csrf(r.text)
        if not tok:
            raise ProviderError("Goodreads: CSRF token not found on My Books")
        self._csrf = (tok, time.monotonic())
        return tok

    def _post(self, url, data, custom, params=None, retry_403=True, ok_codes=()):
        r = self._req("POST", url, data=data, params=params, headers={**custom, "X-CSRF-Token": self._csrf_token()})
        if r.status_code == 403 and retry_403:           # plugin: retry once with a fresh session token
            r = self._req("POST", url, data=data, params=params,
                          headers={**custom, "X-CSRF-Token": self._csrf_token(fresh=True)})
        if not (200 <= r.status_code < 300 or r.status_code in ok_codes):
            raise ProviderError(f"Goodreads POST {urlparse(url).path} -> HTTP {r.status_code}")
        return r

    XHR = {"X-Requested-With": "XMLHttpRequest", "Origin": BASE, "Sec-Fetch-Site": "same-origin",
           "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}

    def book_url(self, remote_id):
        return f"{BASE}/book/show/{remote_id}"

    def parse_ref(self, text):
        m = re.search(r"/book/show/(\d+)", text or "") or re.fullmatch(r"\s*(\d+)\s*", text or "")
        return m.group(1) if m else None

    # ---- lookup
    def profile_url(self):
        r = self._req("GET", BASE + "/review/list")               # redirects to /review/list/<your user id>
        m = re.search(r"/review/list/(\d+)", getattr(r, "final_url", "") or "")
        return f"{BASE}/user/show/{m.group(1)}" if m else None

    def library(self):
        from ..dates import gr_author
        return [{"id": r["id"], "title": r["title"], "authors": [gr_author(a) for a in r["authors"]],
                 "isbn": (r["isbns"] or [None])[0], "isbns": r["isbns"]} for r in self.reading_dates()]

    def reading_dates(self, progress=None):
        """Every book on your Goodreads shelves with its reading sessions, from the 'My Books' table, 100 a page."""
        m = re.search(r"/user/show/(\d+)", self.profile_url() or "")
        if not m:
            raise ProviderError("Couldn't find your Goodreads user id: check the Goodreads login in Settings")
        out = []
        for page in range(1, 201):
            r = self._req("GET", f"{BASE}/review/list/{m.group(1)}", params={
                "shelf": "#ALL#", "per_page": "100", "view": "table", "sort": "date_added", "order": "a", "page": str(page)})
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
        r = self._req("GET", BASE + "/review/list")
        if r.status_code == 200 and "csrf-token" in r.text:
            extra = self.refresher_status()
            return "Goodreads cookie OK" + (f"; {extra}" if extra else "")
        raise AuthError(f"Goodreads: unexpected response checking the session (HTTP {r.status_code})")

    def _book_page(self, book_id, keep=False):
        """GET /book/show/<id>. Matching keeps the page (keep=True) so the read-back that follows right after uses
        it instead of fetching it again; that read-back consumes it, so later reads always see a fresh page."""
        hit = self._page_cache.pop(str(book_id), None)
        if hit and time.monotonic() - hit[0] < PAGE_TTL:
            return hit[1]
        r = self._req("GET", f"{BASE}/book/show/{book_id}")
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

    def search(self, query):
        r = self._req("GET", BASE + "/search", params={"q": query})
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
        res = self.search(isbn)
        return self.finalize(dict(res[0], want_audio=want_audio)) if res else None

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
        if v["status"] == "read":
            ed = self._req("GET", f"{BASE}/review/edit/{remote_id}")
            rs = parse_review_state(ed.text) if ed.status_code == 200 else None
            if rs:
                state["known"].add("finished_on")
                for sess in rs["reading_sessions"]:
                    d = date_parts(sess.get("endedDate")) if isinstance(sess, dict) else None
                    if d:
                        state["finished_dates"].add(f"{d[0]:04d}-{d[1]:02d}-{d[2]:02d}")
        return state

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
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}, retry_403=True, ok_codes=(200, 201, 302, 303))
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
                self.set_date_finished(remote_id, book.finished_on, book.started_on)
            except (ProviderError, requests.RequestException, ValueError) as e:
                self.log.warning("Goodreads: finish date for '%s' not saved: %s", book.title, e)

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
        m = re.search(r"/user/show/(\d+)", self.profile_url() or "")
        if not m:
            raise ProviderError("Couldn't find your Goodreads user id: check the Goodreads login in Settings")
        for page in range(1, 51):
            r = self._req("GET", f"{BASE}/review/list/{m.group(1)}", params={
                "shelf": shelf, "per_page": "100", "view": "table", "page": str(page)})
            if r.status_code != 200:
                raise ProviderError(f"Goodreads shelf '{shelf}' -> HTTP {r.status_code}")
            # a shelf that doesn't exist (yet) shows your whole library: only a real one is marked as the selected shelf
            if page == 1 and not re.search(r'class="selectedShelf"[^>]*[?&;]tag=' + re.escape(shelf) + r'(?:&|")', r.text):
                return False
            rows = parse_read_list(r.text)
            if any(str(x["id"]) == str(remote_id) for x in rows):
                return True
            if len(rows) < 100:
                return False
        return False

    def set_favorite(self, remote_id, book, on=True):
        shelf = self._favorites_shelf()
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
        edit_url, html, state = self._review_editor(remote_id)
        if bool(state["is_owned_edition"]) == bool(owned):
            return False
        action = self._action_id(html, edit_url)
        if not action:
            raise ProviderError("couldn't identify Goodreads' review-save action")
        payload = {"bookId": state["book_id"], "reviewText": state["review_text"], "spoilerStatus": state["spoiler_status"],
                   "isOwnedEdition": bool(owned), "privateNotes": state["private_notes"],
                   "postToBlog": state["post_to_blog"], "addToUpdateFeed": state["add_to_feed"],
                   "readingSessions": state["reading_sessions"], "initialReadingSessions": state["reading_sessions"]}
        tree = ('["",{"children":["review",{"children":["edit",{"children":[["id","%s","d"],'
                '{"children":["__PAGE__",{},null,null]},null,null]}]},null,null]},null,null,true]' % remote_id)
        resp = self._req("POST", edit_url, data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
                         headers={"Accept": "text/x-component", "Content-Type": "text/plain;charset=UTF-8",
                                  "Next-Action": action, "Next-Router-State-Tree": quote(tree, safe=""),
                                  "Referer": edit_url, "Origin": BASE, "Sec-Fetch-Site": "same-origin",
                                  "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        if resp.status_code != 200 or not next_action_ok(resp.text):
            raise ProviderError(f"Goodreads didn't confirm the change to owned (HTTP {resp.status_code})")
        after = self._review_editor(remote_id)[2]
        if bool(after["is_owned_edition"]) != bool(owned):
            raise ProviderError("Goodreads didn't keep the change to owned")
        if after["review_text"] != state["review_text"] or len(after["reading_sessions"]) != len(state["reading_sessions"]):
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
        resp = self._req("POST", edit_url, data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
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

    def set_date_finished(self, book_id, finished_on=None, started_on=None):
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
        sessions, already, err = prepare_finished_sessions(state["reading_sessions"], state["book_id"],
                                                           finished, int(time.time() * 1000), started)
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
        resp = self._req("POST", edit_url, data=json.dumps([payload, "/review/edit/[id]"], separators=(",", ":")).encode(),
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
