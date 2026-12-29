"""Tiny built-in web UI + JSON API (stdlib only). See web_index.html (the app) and web_login.html (sign in / register).
Each signed-in user only ever reaches their own engine, settings and log."""
import hashlib
import json
import re
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, unquote
from . import alerts, backup, bookorbit, byhand, digest, emailhtml, hardcover_login, push, restore, wantlist
from .accounts import AccountError, LoginThrottle, SESSION_DAYS
from .config import APP_DIR, LOG_PATH
from .engine import ASKED, Busy
from .providers.base import NeedsAuthor
from .providers.goodreads import REFRESHER_ACCOUNT

INDEX = Path(__file__).with_name("web_index.html")
WORKER = Path(__file__).with_name("web_sw.js")
LOGIN = Path(__file__).with_name("web_login.html")
COOKIE = "hg_session"
SLOW_REQUEST = 0.5                  # seconds: a request slower than this is logged
SERVICE_KEYS = ("goodreads", "storygraph", "fable", "pagebound", "librarything")
# icons/heliograph.png (or .svg/.webp/.jpg) in the data volume is the app's own icon / favicon
APP_ICON_KEY = "heliograph"
FALLBACK_ICON = Path(__file__).with_name("heliograph.svg").read_bytes()   # built-in app icon / favicon
TOUCH_ICON = Path(__file__).with_name("apple-touch-icon.png").read_bytes()  # 180 px, square: iOS rounds the corners
ICON_512 = Path(__file__).with_name("icon-512.png").read_bytes()


def manifest(small="/apple-touch-icon.png", large="/icon-512.png"):
    return json.dumps({"id": "/", "name": "Heliograph", "short_name": "Heliograph", "start_url": "/", "scope": "/",
                       "description": "Your Hardcover reading, sent on to your other book services.",
                       "display": "standalone",
                       # long-press the icon, and "share to Heliograph" (Android and computers: iOS has neither)
                       "shortcuts": [{"name": "Add a book", "url": "/?add=1"},
                                     {"name": "Reading", "url": "/?tab=reading"}],
                       "share_target": {"action": "/?add=1", "method": "GET",
                                        "params": {"title": "title", "text": "text", "url": "url"}},
                       "background_color": "#0c0f16", "theme_color": "#0c0f16",
                       "icons": [{"src": small, "sizes": "180x180", "type": "image/png"},
                                 {"src": large, "sizes": "512x512", "type": "image/png"}]}).encode()


MANIFEST = manifest()
# The built-in logo choices (Settings → Appearance → App icon; drawn by tools/make_logos.mjs). Served from this
# fixed table, never from a path built from the request. Each browser keeps its own choice.
LOGOS = {}
for _f in Path(__file__).with_name("logos").glob("*.*"):
    if _f.suffix in (".svg", ".png"):
        LOGOS[_f.name] = (_f.read_bytes(), "image/svg+xml" if _f.suffix == ".svg" else "image/png")
DEFAULT_LOGO = "flash"               # the built-in icon (heliograph.svg, apple-touch-icon.png, icon-512.png are copies)
LOGO_KEYS = sorted(n[:-4] for n in LOGOS if n.endswith(".svg") and n[:-4] != DEFAULT_LOGO)   # the other choices
# App icons are served without the web password: iOS and Android fetch them for the Home Screen without sending it,
# and they reveal nothing. Everything else still needs the password.
# ---- profile pictures: avatar.<ext> in the user's folder. The page shrinks them to 256 px before uploading.
AVATAR_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}    # never SVG: it can carry script
AVATAR_MAX = 400_000
AVATAR_BODY_MAX = 700_000            # the upload request (base64 is a third bigger than the picture)


def avatar_kind(data):
    """What the bytes really are (not what the browser said): jpg, png, webp, or None."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def avatar_file(folder):
    for ext in AVATAR_TYPES:
        f = Path(folder) / f"avatar.{ext}"
        if f.is_file():
            return f
    return None


def avatar_version(folder):
    f = avatar_file(folder)
    return int(f.stat().st_mtime) if f else 0


def save_avatar(folder, image):
    """Store a picture sent as a data: URL (or bare base64). Raises ValueError with a message for the user."""
    import base64
    import binascii
    import os
    text = str(image or "")
    if text.startswith("data:"):
        text = text.split(",", 1)[-1]
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("That picture couldn't be read")
    if len(data) > AVATAR_MAX:
        raise ValueError("That picture is too big (400 KB at most)")
    kind = avatar_kind(data)
    if not kind:
        raise ValueError("Use a JPEG, PNG or WebP picture")
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".avatar-upload.{kind}"
    tmp.write_bytes(data)
    os.replace(tmp, folder / f"avatar.{kind}")
    for ext in AVATAR_TYPES:
        if ext != kind:
            (folder / f"avatar.{ext}").unlink(missing_ok=True)
    return avatar_version(folder)


def ui_prefs(folder):
    """Look-and-feel choices kept with the account (prefs.json in the user's folder), so every device and the
    Home Screen app share them. Only known keys and values are ever stored."""
    try:
        d = json.loads((Path(folder) / "prefs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {"logo": d["logo"]} if isinstance(d, dict) and d.get("logo") in LOGO_KEYS else {}


def set_ui_pref(folder, key, value):
    import os
    if key != "logo" or (value and value not in LOGO_KEYS):
        raise ValueError("Unknown choice")
    prefs = ui_prefs(folder)
    if value:
        prefs["logo"] = value
    else:
        prefs.pop("logo", None)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / ".prefs.json.tmp"
    tmp.write_text(json.dumps(prefs), encoding="utf-8")
    os.replace(tmp, folder / "prefs.json")
    return prefs


def remove_avatar(folder):
    for ext in AVATAR_TYPES:
        (Path(folder) / f"avatar.{ext}").unlink(missing_ok=True)


# Bundled fonts (see fonts/README.md): served from this fixed table, never from a path built from the request
FONTS = {f.name: f.read_bytes() for f in Path(__file__).with_name("fonts").glob("*.woff2")}
PUBLIC_ICON_PATHS = ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/icon-512.png",
                     "/manifest.webmanifest")
ICON_TYPES = {"svg": "image/svg+xml", "png": "image/png", "webp": "image/webp", "jpg": "image/jpeg",
              "jpeg": "image/jpeg", "gif": "image/gif"}
# what an app token can't reach: your account itself (password, picture, users, invites, notifications, the tokens),
# and what's in your backups (private notes, and putting things back on Hardcover)
APP_REFUSED = ("/api/account/", "/api/admin/", "/api/apps", "/api/push", "/api/hardcover/sign-in",
               "/api/backup/")
HEADER = "X-Requested-With"
HEADER_VALUE = "heliograph-ui"
STATUS_ORDER = {"reading": 0, "paused": 1, "want": 2, "read": 3, "dnf": 4}


def sort_title(title):
    """A title as a shelf sorts it: without a leading The, A or An."""
    return re.sub(r"^(the|a|an)\s+", "", (title or "").strip().lower())


# section -> (label, [(key, label, kind)])   kind: str | secret | bool | int | choice:a,b
SPEC = {
    "hardcover": ("Hardcover", [("token", "API token", "secret"), ("home_url", "Dashboard icon link", "str")]),
    "goodreads": ("Goodreads", [
        ("enabled", "Sync to Goodreads", "bool"),
        ("cookie_refresh_url", "Cookie Auto-Refresh URL", "str"),
        ("cookie_refresh_token", "Cookie Auto-Refresh Token", "secret"),
        ("cookie_refresh_account", "Cookie refresher account (its ACCOUNTS name; blank = default)", "str"),
        ("favorites_shelf",
         "Shelf for your Hardcover Favorites (Goodreads has no favorites of its own; "
         "made the first time a book goes on it)", "str"),
        ("cookie", "Goodreads cookie (fallback)", "secret"),
        ("user_agent", "User-Agent override", "str"),
        ("request_delay_seconds", "Seconds between Goodreads requests (fewer WAF challenges)", "int"),
        ("waf_cooldown_minutes", "Pause after a WAF challenge that can't be cleared (minutes)", "int"),
        ("home_url", "Dashboard icon link", "str")]),
    "storygraph": ("StoryGraph", [
        ("enabled", "Sync to StoryGraph", "bool"),
        ("by_hand", "With syncing off: list on Home what to change on StoryGraph yourself (Heliograph never "
         "contacts it for this)", "bool"),
        ("session_cookie", "_storygraph_session", "secret"),
        ("remember_user_token", "remember_user_token", "secret"),
        ("home_url", "Dashboard icon link", "str")]),
    "fable": ("Fable", [
        ("enabled", "Sync to Fable", "bool"), ("email", "Email", "str"), ("password", "Password", "secret"),
        ("home_url", "Dashboard icon link", "str")]),
    "pagebound": ("Pagebound", [
        ("enabled", "Sync to Pagebound", "bool"), ("email", "Email", "str"), ("password", "Password", "secret"),
        ("home_url", "Dashboard icon link", "str")]),
    "librarything": ("LibraryThing", [
        ("enabled", "Sync to LibraryThing", "bool"), ("username", "Username", "str"),
        ("password", "Password", "secret"), ("session_cookie", "Session cookies (alternative)", "secret"),
        ("read_collection_id", "Read collection id (0 = Your library)",
         "int"), ("user_agent", "User-Agent override", "str"),
        ("home_url", "Dashboard icon link", "str")]),
    "bookorbit": ("BookOrbit", [
        ("url", "BookOrbit URL (from Docker: http://host.docker.internal:3000)", "str"),
        ("web_url", "BookOrbit address in your browser, for “BookOrbit ↗” links (e.g. https://bookorbit.example.com)",
         "str"),
        ("api_key", "API key (BookOrbit → Settings → API keys)", "secret"),
        ("auto_ebook",
         "When you add an ebook to an audiobook you haven't read yet, switch its Hardcover edition to the ebook",
         "bool"),
        ("from_hardcover", "Copy your Hardcover star ratings and reviews into BookOrbit (Hardcover is the source)",
         "bool"),
        ("reviews_to_hardcover",
         "Copy your BookOrbit Personal Reviews to Hardcover, and from there to the other services (BookOrbit is the "
         "source for reviews; checked hourly)", "bool"),
        ("cawpile_in_reviews",
         "Add your CAWPILE scores to those reviews (as the last line, e.g. “CAWPILE 8.4/10: Characters 9, Atmosphere "
         "8…”; a book you scored but didn't review gets just that line. Anyone who can see the review sees them)",
         "bool"),
        ("want_to_read",
         "Put BookOrbit books that aren't in your Hardcover library on your Want to Read there: a few at each sync, "
         "and books you add later. They then go on to your services like any other book", "bool"),
        ("mark_owned",
         "Your BookOrbit books are copies you own: add them to your Hardcover Owned list and mark them as owned on "
         "Goodreads, StoryGraph and Pagebound (and books you add later, every 6 hours)", "bool")]),
    "common": ("Sync behaviour", [
        ("poll_interval_minutes", "Poll Hardcover every (minutes)", "int"),
        ("min_update_interval_seconds", "Min seconds between progress updates", "int"),
        ("progress_mode", "Progress mode", "choice:pages,percent"),
        ("progress_step_percent", "Progress step: how far you read, in percent, before it's sent", "int"),
        ("progress_step_pages", "Progress step: how far you read, in pages, before it's sent", "int"),
        ("link_by_isbn", "Automatically link by ISBN", "bool"),
        ("link_by_title", "Automatically link by title and author", "bool"),
        ("preferred_language", "Preferred edition language (blank = any)", "str"),
        ("avoid_audiobooks",
         "Avoid audiobook editions for books you read (audiobooks in Hardcover get audiobook editions)", "bool"),
        ("sync_want_to_read", "Sync Want to Read", "bool"),
        ("sync_paused_dnf", "Sync Paused / Did Not Finish", "bool"),
        ("sync_ratings", "Sync ratings when marked Read", "bool"),
        ("ask_rating", "Ask for stars on Home when you finish a book without a rating (a tap sends them to Hardcover)",
         "bool"),
        ("read_wait_minutes", "Wait before sending a book marked Read (minutes, 0 = at once). Put back in that time "
                              "(a slip), it never reaches your services", "int"),
        ("sync_reviews", "Sync reviews: your Hardcover review goes to Goodreads, StoryGraph, Fable and Pagebound",
         "bool"),
        ("sync_owned",
         "Sync owned books: books on your Hardcover Owned list are marked as owned on Goodreads, StoryGraph and "
         "Pagebound (taking one off the list unmarks it where Heliograph marked it)", "bool"),
        ("sync_favorites",
         "Sync favorites: books on your Hardcover Favorites list go to StoryGraph's favorites, your Fable Favorites "
         "list, and a favorites shelf on Goodreads and Pagebound "
         "(taking one off takes it off where Heliograph added it)", "bool"),
        ("sync_notes",
         "Sync notes and quotes: the public ones you write on Hardcover from now on go to your StoryGraph journal",
         "bool"),
        ("overwrite_reviews",
         "…even replacing a different review you wrote on a service yourself (off: that one is left alone)", "bool"),
        ("remove_from_services", "When you remove a book from Hardcover, also remove it from your services "
                                 "(off / want = only Want to Read books / all = any status, "
                                 "deletes ratings and reviews there too)",
         "choice:off,want,all"),
        ("initial_sync", "When you turn on a service", "choice:baseline,import_all"),
        ("backup", "Back up your Hardcover library every day (kept here: the last 14 days, and one a month for a year)",
         "bool"),
        ("verbose_logging", "Verbose logging: every book checked on every cycle, for tracking down a problem",
         "bool")]),
    "alerts": ("Alerts", [
        ("push_for", "Use notifications on your devices for", "choice:all,alerts,digest,off"),
        ("ntfy_url", "ntfy topic URL, for phone notifications (e.g. https://ntfy.sh/a-topic-only-you-know)", "str"),
        ("ntfy_token", "ntfy access token (only if your topic needs one)", "secret"),
        ("ntfy_for", "Use ntfy for", "choice:all,alerts,digest,off"),
        ("webhook_url", "Webhook URL (Slack, Discord or anything that takes JSON)", "secret"),
        ("webhook_for", "Use the webhook for", "choice:all,alerts,digest,off"),
        ("email_to", "Email alerts to", "str"),
        ("email_for", "Use email for", "choice:all,alerts,digest,off"),
        ("smtp_host", "SMTP server", "str"),
        ("smtp_port", "SMTP port", "int"),
        ("smtp_security", "SMTP security", "choice:starttls,ssl,none"),
        ("smtp_user", "SMTP username", "str"),
        ("smtp_password", "SMTP password", "secret"),
        ("smtp_from", "Send from (blank: the SMTP username)", "str"),
        ("after_minutes", "Alert once a problem has lasted this many minutes", "int"),
        ("failing_books", "Alert when books keep failing on a service (not only when a login fails)", "bool"),
        ("app_url", "Heliograph's address, for links in emails (blank: the address you last opened it at)", "str"),
        ("weekly_digest", "Weekly digest: your week in books (finished, reading, goal, what synced), by the "
                          "channels set to send it", "bool"),
        ("digest_day", "Weekly digest day (sent after 6 pm)",
         "choice:monday,tuesday,wednesday,thursday,friday,saturday,sunday")]),
}
ZERO_OK = {"read_collection_id", "min_update_interval_seconds", "request_delay_seconds", "read_wait_minutes",
           "waf_cooldown_minutes", "after_minutes"}            # number settings where 0 makes sense
CREDENTIAL_KEYS = {"email", "password", "username"}      # changing these invalidates stored login tokens
TOKEN_KEYS = ("id_token", "refresh_token", "token_expires_at", "api_token", "user_id")


# A service refused or failed: not 502, which reverse proxies swap for their own error page, hiding the message
FAILED = 422


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def link_view(link, provider):
    if link["skip"]:
        state = "skip"
    elif not link["remote_id"] and link["link_failed_at"]:
        state = "nomatch"
    elif link["error"]:
        state = "error"
    elif link["remote_id"]:
        state = "linked"
    elif link["status"] is not None:
        state = "recorded"
    else:
        state = "pending"
    rid = link["remote_id"]
    suggest = None
    if state in ("nomatch", "error") and link.get("suggest"):
        try:
            suggest = json.loads(link["suggest"])
            suggest = None if (suggest or {}).get("answered") else suggest      # you've picked one: nothing to ask
        except (TypeError, ValueError):
            suggest = None
    held = None
    try:
        h = json.loads(link.get("held") or "null")
        if h and not h.get("keep") and not h.get("ok"):
            held = {k: h.get(k) for k in ("from", "from_unit", "to", "unit", "at")}
    except (TypeError, ValueError):
        pass
    return {"state": state, "remote_id": rid, "url": provider.book_url(rid) if rid else None,
            "manual": bool(link["manual"]), "error": link["error"], "pushed_at": link["pushed_at"] or None,
            "suggest": suggest, "held": held}


def book_view(b, links, providers):
    pct = b.percent
    svcs = {p.key: link_view(links.get(p.key) or dict(p_default(p)), p) for p in providers}
    on_goodreads = bool((links.get("goodreads") or {}).get("remote_id"))
    for p in providers:                                  # not on that service: it can add it from Goodreads
        asked = (links.get(p.key) or {}).get("error") == ASKED          # already asked: waiting for it
        has = on_goodreads if p.ADDS_FROM == "Goodreads" else True     # an ISBN is read from Hardcover when pressed
        if p.ADDS_FROM and has and svcs[p.key]["state"] == "nomatch" and not asked:
            svcs[p.key]["can_add"] = p.ADDS_FROM
        elif p.ADD_PAGE and svcs[p.key]["state"] == "nomatch":
            svcs[p.key]["add_page"] = p.ADD_PAGE
    return {"id": b.ub_id, "title": b.title, "authors": b.authors, "status": b.status, "pages": b.pages,
            "total_pages": b.total_pages, "percent": pct, "rating": b.rating, "finished_on": b.finished_on,
            "listened": [b.seconds, b.total_seconds] if b.timed else None,
            "services": svcs, "back": next((v["held"] for v in svcs.values() if v["held"]), None),
            "cover": b.cover or None, "isbn": b.isbn13 or b.isbn10}


def p_default(_p):
    from .state import State
    return State.DEFAULT


def tail(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65536))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


HELIOGRAPH_REPO = "ClarkLindsay/heliograph"
REFRESHER_REPO = "Lyfts/goodreads-cookie-refresher"
RELEASE_CHECK_EVERY = 6 * 3600
_refresher_seen = {}                            # refresher URL -> (checked at, (version, problem))
_latest = {}                                   # repo -> (checked at, version or None)


def qint(q, name, default, lo=0, hi=None):
    """A whole-number query parameter, kept within lo..hi; anything else is a 400, not a server error."""
    try:
        v = int((q.get(name) or [str(default)])[0])
    except ValueError:
        raise ApiError(400, f"{name} must be a whole number")
    v = max(lo, v)
    return min(hi, v) if hi is not None else v


def _vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def latest_release(repo):
    """The newest version on GitHub: the latest release, else the highest vX.Y.Z tag (the refresher publishes tags
    only). Checked at most every 6 hours; None if GitHub can't be reached."""
    at, v = _latest.get(repo, (0, None))
    if time.time() - at < RELEASE_CHECK_EVERY:
        return v
    import requests
    v = None
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=5,
                         headers={"Accept": "application/vnd.github+json", "User-Agent": "Heliograph"})
        if r.status_code == 200:
            v = r.json().get("tag_name")
        else:
            r = requests.get(f"https://api.github.com/repos/{repo}/tags?per_page=100", timeout=5,
                             headers={"Accept": "application/vnd.github+json", "User-Agent": "Heliograph"})
            names = [t.get("name", "") for t in r.json()] if r.status_code == 200 else []
            tags = [n for n in names if re.fullmatch(r"v?\d+\.\d+(\.\d+)?", n)]
            v = max(tags, key=_vkey) if tags else None
    except Exception:
        v = None
    v = v.lstrip("v") if v else None
    _latest[repo] = (time.time() if v else time.time() - RELEASE_CHECK_EVERY + 300, v)   # a failure: again in 5 min
    return v


class Api:
    """The JSON API for one user: their engine, settings and log."""
    def __init__(self, engine, config, log, log_path=LOG_PATH):
        self.e, self.cfg, self.log, self.log_path = engine, config, log, log_path
        self._sync_thread = self._sign_in = None

    @property
    def enabled_providers(self):
        return [p for p in self.e.providers if p.enabled]

    # ---- reads
    def status(self):
        by_book = self.e.state.links_by_book()
        services = []
        for p in self.e.providers:
            counts = {"linked": 0, "nomatch": 0, "error": 0, "skip": 0}
            for links in by_book.values():
                if p.key in links:
                    s = link_view(links[p.key], p)["state"]
                    if s in counts:
                        counts[s] += 1
            services.append({"key": p.key, "label": p.label, "enabled": p.enabled, "counts": counts,
                             "home": p.home_url()})
        st = dict(self.e.status)
        st["hardcover_home"] = self.hardcover_home()
        st["hardcover_token"] = hardcover_login.connected(self.cfg)
        st.update(books=self.e.state.book_count(), services=services, now=time.time(),
                  progress_back=len(self.e.held_back()),
                  bookorbit_stuck=getattr(self.e, "bo_stuck", None) or [],
                  alerts=[a for a in alerts.active(self.e)
                          if time.time() - (a["since"] or 0) >= 60 * int(self.cfg["alerts"]["after_minutes"] or 0)],
                  alert_channels=alerts.channels(self.cfg["alerts"], "alerts", self.e.state),
                  poll_minutes=self.cfg["common"]["poll_interval_minutes"], job=self.import_status(),
                  secrets={"encrypted": self.cfg.encryption_enabled, "plaintext": self.cfg._plaintext_on_disk,
                         "detail": self.cfg.crypto.describe()})
        return st

    def books(self, q):
        text, status = (q.get("q") or [""])[0].strip(), (q.get("status") or [""])[0]
        flag = (q.get("problems") or [""])[0]
        problems = flag in ("1", "nomatch")
        offset, limit = qint(q, "offset", 0), qint(q, "limit", 50, 1, 200)
        books = self.e.state.books(text or None, status or None)
        books.sort(key=lambda b: (STATUS_ORDER.get(b.status, 9), (b.title or "").lower()))
        order = (q.get("sort") or [""])[0]
        def surname(b):
            name = (b.authors or [""])[0].split()
            return ((name[-1] if name else "").lower(), (b.title or "").lower())
        if order == "title":
            books.sort(key=lambda b: (sort_title(b.title), (b.title or "").lower()))
        elif order == "author":
            books.sort(key=surname)
        elif order == "recent":                              # the one you read last first (Home's Currently reading)
            books.sort(key=lambda b: b.updated_at or "", reverse=True)
        elif order == "finished":                            # latest finish first; never finished at the end
            books.sort(key=lambda b: b.finished_on or "", reverse=True)
        elif order == "added":                               # newest in your Hardcover library first
            books.sort(key=lambda b: b.ub_id, reverse=True)
        elif order == "rating":
            books.sort(key=lambda b: -(b.rating or 0))
        elif order == "progress":
            books.sort(key=lambda b: -(b.percent if b.percent is not None else -1))
        by_book, prov = self.e.state.links_by_book(), self.enabled_providers
        views = [book_view(b, by_book.get(b.ub_id, {}), prov) for b in books]
        if problems:
            want = ("nomatch",) if flag == "nomatch" else ("nomatch", "error")
            views = [v for v in views if v["back"] or any(s["state"] in want for s in v["services"].values())]
        elif flag == "back":
            views = [v for v in views if v["back"]]
        elif flag == "skip":                             # you chose to skip a service for these
            views = [v for v in views if any(s["state"] == "skip" for s in v["services"].values())]
        page = views[offset: offset + limit]
        by_id = {b.ub_id: b for b in books}
        self.e.fill_covers([by_id[v["id"]] for v in page])
        for v in page:
            v["cover"] = by_id[v["id"]].cover or None
        return {"total": len(views), "books": page}

    def book(self, ub_id):
        b = self.e.state.get_book(ub_id)
        if not b:
            raise ApiError(404, "Book not found (try Refresh library)")
        out = book_view(b, self.e.state.links_by_book().get(ub_id, {}), self.enabled_providers)
        labels = {p.key: p.label for p in self.e.providers}
        out["reads"] = [{"started": r.get("started"), "finished": r["finished"]} for r in b.reads]
        out["history"] = [dict(h, label=labels.get(h["service"], h["service"])) for h in self.e.state.history(ub_id)]
        return out

    def cover(self, ub_id):
        return {"url": self._guard(self.e.book_cover, ub_id)}

    def app_summary(self):
        """Everything the iPhone app's Home screen and widgets show, in one request."""
        st = self.status()
        reading = sorted(self.e.state.books(status="reading"), key=lambda b: b.updated_at or "", reverse=True)
        try:
            self.e.fill_covers(reading)
        except Exception:
            pass
        try:
            goal = self.e.reading_goal()
        except Exception:
            goal = None
        keep = ("running", "last_start", "last_end", "examined", "pushed", "result", "next_run", "now",
                "poll_minutes", "books", "hardcover_token", "hardcover_home")
        return dict({k: st.get(k) for k in keep},
                    needs=[{"title": a["title"], "since": a["since"]} for a in st.get("alerts") or []],
                    services=[{"key": s["key"], "label": s["label"], "enabled": s["enabled"],
                               "counts": s.get("counts") or {}, "home": s.get("home")} for s in st["services"]],
                    reading=[{"id": b.ub_id, "book_id": b.book_id, "title": b.title, "authors": b.authors[:2],
                              "percent": b.percent, "pages": b.pages, "total_pages": b.total_pages,
                              "cover": b.cover or None} for b in reading],
                    goal=goal)

    def import_status(self):
        j = dict(self.e.job)
        j.pop("cancel", None)
        # books the user has since linked by hand no longer count as unmatched
        j["unmatched"] = [i for i in j.get("unmatched") or []
                          if not self.e.state.link(i["id"], i["service"])["remote_id"]]
        j["recent"] = self.e.job_entries[-10:] if j.get("running") else []
        j["log_available"] = self.e.log_available()
        j["can_retry"] = bool(j.get("failed_items")) and not j.get("running")
        return j

    def import_log(self, fmt):
        try:
            return self.e.export_log("csv" if fmt == "csv" else "txt")
        except KeyError as e:
            raise ApiError(404, e.args[0])

    def import_retry(self):
        self._guard(self.e.retry_failed)
        return self.import_status()

    def bookorbit_libraries(self, ids=None):
        """Your BookOrbit libraries and which of them are synced (ids given: sync just those)."""
        if not (self.cfg["bookorbit"].get("url") and self.cfg["bookorbit"].get("api_key")):
            raise ApiError(400, "Set up BookOrbit first")
        try:
            return self.e.bookorbit_libraries() if ids is None else self.e.pick_libraries(ids)
        except bookorbit.BookOrbitError as e:
            raise ApiError(FAILED, f"BookOrbit: {e}")

    def bookorbit_shelves(self, ids=None, every=False):
        """Your BookOrbit shelves to send to Hardcover (ids given: pick them)."""
        if not (self.cfg["bookorbit"].get("url") and self.cfg["bookorbit"].get("api_key")):
            raise ApiError(400, "Set up BookOrbit first")
        try:
            return self.e.bookorbit_shelves() if ids is None and not every else self.e.pick_shelves(ids or [], every)
        except bookorbit.BookOrbitError as e:
            raise ApiError(FAILED, f"BookOrbit: {e}")

    def log_lines(self, n):
        return {"lines": tail(self.log_path, n), "verbose": bool(self.cfg["common"]["verbose_logging"])}

    # ---- actions
    def _guard(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Busy as e:
            raise ApiError(409, str(e))
        except KeyError as e:
            raise ApiError(404, str(e.args[0]) if e.args else "not found")
        except ValueError as e:
            raise ApiError(400, str(e))
        except Exception as e:
            self.log.error("Web action failed: %s", e)
            raise ApiError(FAILED, str(e)[:300])

    def sync_now(self):
        self.e.request_sync()
        return {"ok": True}

    def refresh_library(self):
        return {"books": self._guard(self.e.refresh_library)}

    def search(self, ub_id, key, body):
        res = self._guard(self.e.search_candidates, ub_id, key, (body.get("query") or "").strip() or None)
        return {"results": res}

    def link(self, ub_id, key, body):
        if body.get("ref") is not None:
            self._guard(self.e.link_candidate, ub_id, key, ref=str(body["ref"]))
        elif isinstance(body.get("candidate"), dict):
            self._guard(self.e.link_candidate, ub_id, key, cand=body["candidate"])
        else:
            raise ApiError(400, "Send a candidate or a ref")
        return self.book(ub_id)

    def unlink(self, ub_id, key):
        self._guard(self.e.unlink, ub_id, key)
        return self.book(ub_id)

    def skip(self, ub_id, key, body):
        self._guard(self.e.set_skip, ub_id, key, bool(body.get("skip")))
        return self.book(ub_id)

    def add(self, ub_id, key, body=None):
        def run():
            try:
                return {"linked": bool(self.e.add_to_service(ub_id, key, str((body or {}).get("author") or "")))}
            except NeedsAuthor as e:                     # asked which name to give as the author
                return {"needs_author": str(e), "credits": e.credits}
        return dict(self._guard(run), book=self.book(ub_id))

    def push(self, ub_id, key):
        res = self._guard(self.e.push_now, ub_id, key)
        return {"result": res, "book": self.book(ub_id)}

    def push_all(self, ub_id):
        res = self._guard(self.e.push_all, ub_id)
        return {"results": res, "book": self.book(ub_id)}

    def resolve_back(self, ub_id, body):
        res = self._guard(self.e.resolve_back, ub_id, bool(body.get("send")))
        return {"results": res, "book": self.book(ub_id)}

    def import_start(self, body):
        known = {p.key for p in self.e.providers}
        services = [k for k in (body.get("services") or []) if k in known]
        statuses = [x for x in (body.get("statuses") or []) if x in STATUS_ORDER]
        self._guard(self.e.start_import, services or None, statuses or None, bool(body.get("dry")),
                    bool(body.get("skip_existing")))
        return self.import_status()

    def import_cancel(self):
        self.e.cancel_import()
        return self.import_status()

    def test_alert(self, only=None):
        """Send a test by every channel that's on, or by just one."""
        cfg = self.cfg["alerts"]
        if only and only not in alerts.channels(cfg, state=self.e.state):
            off = cfg.get(f"{only}_for") == "off"
            return {"ok": False, "message": "It's off, so nothing was sent: pick what to use it for, save, then test"
                    if off else "Not set up yet: fill it in, save, then test" if only != "push" else
                    "No device has notifications on yet"}
        if not alerts.channels(cfg, state=self.e.state):
            return {"ok": False, "message": "Nothing set up yet: turn on notifications on a device, or fill in an "
                                            "ntfy URL, a webhook or an email address (with an SMTP server), save, "
                                            "then test (channels that are off don't count)"}
        res = alerts.send(cfg, "Test alert", "Heliograph alerts work. You'll hear from it here when something "
                                              "needs you, and again when it's fixed.", level="test",
                           html=emailhtml.alert("Test alert", "Heliograph alerts work. You'll hear from it here when "
                                                "something needs you, and again when it's fixed.", "test",
                                                alerts.app_url(self.e)), state=self.e.state, only=only)
        ok = [k for k, v in res.items() if v is None]
        bad = [f"{k}: {v}" for k, v in res.items() if v]
        return {"ok": not bad, "message": "; ".join(([f"sent by {', '.join(ok)}"] if ok else []) + bad)}

    def test(self, key):
        try:
            if key == "hardcover":
                from .hardcover import HardcoverClient
                hc = HardcoverClient("", hardcover_login.Session(self.cfg, self.log, early=False))
                hc.user_id
                return {"ok": True, "message": f"Hardcover OK: connected as {hc.username or '?'}"}
            if key == "alerts":
                return self.test_alert()
            if key in ("alerts_push", "alerts_ntfy", "alerts_webhook", "alerts_email"):
                return self.test_alert(key.partition("_")[2])
            if key == "digest":
                if not alerts.channels(self.cfg["alerts"], "digest", self.e.state):
                    return {"ok": False, "message": "No channel sends the digest: set up ntfy, a webhook or email "
                                                    "with “Use … for” on the digest, and save"}
                res = digest.send_now(self.e)
                bad = [f"{k}: {v}" for k, v in res.items() if v]
                return {"ok": not bad, "message": "; ".join(bad) or f"sent by {', '.join(res)}"}
            if key == "bookorbit":
                me = self.e.bookorbit().me() or {}
                return {"ok": True, "message": f"BookOrbit OK: signed in as {me.get('username') or '?'}"}
            p = self.e.provider(key)
            if not p:
                raise ApiError(404, "unknown service")
            with self.e.busy(key, why="a connection test"):
                if hasattr(p, "try_now"):
                    p.try_now()                           # you asked: don't wait for a pause to run out
                msg = p.check_auth()
            self.e.refresh_profile_links(keys=[key], force=True)   # signed in: the icon can link to your profile now
            alerts.note_auth(self.e.state, key, None)
            return {"ok": True, "message": msg}
        except Busy as e:
            raise ApiError(409, str(e))
        except ApiError:
            raise
        except Exception as e:
            return {"ok": False, "message": str(e)[:300]}

    def about(self):
        """Versions: this server, and the Goodreads cookie refresher when one is set up, each with GitHub's latest."""
        from . import __version__
        out = {"heliograph": {"version": __version__, "latest": latest_release(HELIOGRAPH_REPO),
                              "url": f"https://github.com/{HELIOGRAPH_REPO}/releases"}}
        gr = self.e.provider("goodreads")
        if gr and gr.enabled and hasattr(gr, "refresher_version"):
            base, _tok, _src = gr.refresher_endpoint()
            if base:
                at, seen = _refresher_seen.get(base, (0, None))
                if time.time() - at > 300:                  # its /health takes ~1 s: asked at most every 5 minutes
                    seen = gr.refresher_version()
                    _refresher_seen[base] = (time.time(), seen)
                running, problem = seen
                out["refresher"] = {"version": running, "problem": problem, "latest": latest_release(REFRESHER_REPO),
                                    "url": f"https://github.com/{REFRESHER_REPO}"}
        # only a newer release is "out" (not a dev build ahead of it)
        for x in out.values():
            x["newer"] = bool(x["version"] and x["latest"] and _vkey(x["latest"]) > _vkey(x["version"]))
        return out

    # ---- Sign in with Hardcover
    def hardcover_sign_in(self, action=None):
        if self._sign_in is None:
            self._sign_in = hardcover_login.SignIn(self.cfg, self.log, self._signed_in)
        s = self._sign_in
        if action == "start":
            self._guard(s.start)
        elif action == "cancel":
            s.cancel()
        elif action == "sign-out":
            s.cancel()
            hardcover_login.sign_out(self.cfg, self.log)
            self.e.reset_hardcover()
        return dict(s.view(), can=bool(hardcover_login.client_id(self.cfg)),
                    signed_in=hardcover_login.signed_in(self.cfg),
                    token=bool((self.cfg["hardcover"].get("token") or "").strip()),
                    user=getattr(self.e._hc, "username", None),
                    new_token=f"{hardcover_login.NEW_TOKEN_URL}?scope={hardcover_login.SCOPES.replace(' ', '+')}")

    def _signed_in(self):
        self.e.reset_hardcover()
        hc = self.e.hc()
        hc.user_id                                       # one request: it works, and it's this account
        self.e.request_sync()
        return hc.username

    # ---- settings
    def settings(self):
        out = []
        for sec, (label, fields) in SPEC.items():
            rows = []
            for key, flabel, kind in fields:
                val = self.cfg[sec][key]
                row = {"key": key, "label": flabel, "kind": kind, "locked": (sec, key) in self.cfg._env}
                if kind == "secret":
                    row["set"] = bool(val)
                else:
                    row["value"] = val
                if key == "home_url" and not (val or "").strip():
                    # shown in the box; saving it unchanged keeps it automatic
                    row["auto"] = self.auto_home(sec)
                rows.append(row)
            out.append({"section": sec, "label": label, "fields": rows})
        return {"sections": out}

    def hardcover_home(self):
        custom = (self.cfg["hardcover"].get("home_url") or "").strip()
        if custom.startswith(("https://", "http://")):
            return custom
        user = getattr(self.e._hc, "username", None)
        if not user and hardcover_login.connected(self.cfg):
            try:
                hc = self.e.hc()
                hc.user_id  # one request, then cached by the client
                user = getattr(hc, "username", None)
            except Exception:
                user = None
        return f"https://hardcover.app/@{user}" if user else "https://hardcover.app/"

    def auto_home(self, section):
        """The link the dashboard icon uses when you haven't set one: your profile there, else the homepage."""
        if section == "hardcover":
            return self.hardcover_home()
        p = self.e.provider(section)
        return p.home_url() if p else None

    def save_settings(self, body):
        changes, errors = [], []
        for sec, vals in (body or {}).items():
            if sec not in SPEC or not isinstance(vals, dict):
                raise ApiError(400, f"Unknown section {sec}")
            kinds = {k: kind for k, _, kind in SPEC[sec][1]}
            for key, val in vals.items():
                kind = kinds.get(key)
                if kind is None:
                    raise ApiError(400, f"Unknown setting {sec}.{key}")
                if (sec, key) in self.cfg._env:
                    errors.append(f"{sec}.{key} is set by an environment variable and can't be changed here")
                    continue
                if kind == "secret":
                    if val == "":
                        continue
                    val = "" if val == "__clear__" else str(val)
                elif kind == "bool":
                    val = bool(val)
                elif kind == "int":
                    try:
                        val = int(val)
                    except (TypeError, ValueError):
                        field_label = SPEC[sec][1][[k for k, _, _ in SPEC[sec][1]].index(key)][1]
                        raise ApiError(400, f"{field_label} must be a number")
                    if val < (0 if key in ZERO_OK else 1):
                        raise ApiError(400, f"{key} is out of range")
                elif kind.startswith("choice:"):
                    if val not in kind[7:].split(","):
                        raise ApiError(400, f"Invalid value for {key}")
                else:
                    val = str(val).strip()
                    if key == "home_url" and val and not re.match(r"^https?://\S+$", val):
                        raise ApiError(400, "The homepage link must start with http:// or https://")
                    if key == "cookie_refresh_account":
                        val = val.lower()
                        if val and not REFRESHER_ACCOUNT.match(val):
                            raise ApiError(400, "Refresher account names are lowercase letters, digits, - and _ "
                                                "(as in its ACCOUNTS)")
                if self.cfg[sec][key] != val:
                    changes.append((sec, key, val))
        for sec, key, val in changes:
            self.cfg[sec][key] = val
            if key in CREDENTIAL_KEYS and sec in ("fable", "pagebound"):
                for t in TOKEN_KEYS:
                    self.cfg[sec][t] = 0 if t == "token_expires_at" else ""      # force a fresh login
        if changes:
            self.cfg.save()
            if any(s == "hardcover" for s, _, _ in changes):
                self.e.reset_hardcover()
            if any(k == "verbose_logging" for _, k, _ in changes):
                import logging
                self.log.setLevel(logging.DEBUG if self.cfg["common"]["verbose_logging"] else logging.INFO)
            self.log.info("Settings changed from the web UI: %s", ", ".join(f"{s}.{k}" for s, k, _ in changes))
        return {"saved": len(changes), "notes": errors, **self.settings()}


def make_handler(hub, cfg, server_log):
    html, login_html, worker = INDEX.read_bytes(), LOGIN.read_bytes(), WORKER.read_bytes()
    page_version = hashlib.sha256(html).hexdigest()[:12]         # an app left open reloads itself when this changes
    web = cfg["web"]
    apis, apis_lock, throttle = {}, threading.Lock(), LoginThrottle()

    def api_for(name):
        rt = hub.runtime(name)
        if rt is None:
            return None
        with apis_lock:
            a = apis.get(name)
            if a is None or a.e is not rt.engine:
                a = apis[name] = Api(rt.engine, rt.config, rt.log, rt.log_path)
            return a

    class Handler(BaseHTTPRequestHandler):
        server_version = "heliograph"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", extra=None):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if "Cache-Control" not in (extra or {}):
                self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                             "img-src 'self' data: https:; worker-src 'self'; "
                             "frame-ancestors 'none'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        # ---- sessions
        def _token(self):
            c = SimpleCookie()
            try:
                c.load(self.headers.get("Cookie") or "")
            except Exception:
                return None
            return c[COOKIE].value if COOKIE in c else None

        def _user(self):
            return hub.accounts.session_user(self._token())

        def _app_user(self):
            """The user of an app token (Authorization: Bearer hga_...), or None."""
            auth = self.headers.get("Authorization") or ""
            return hub.accounts.app_user(auth[7:].strip()) if auth[:7].lower() == "bearer " else None

        def _remember_address(self, user):
            """Where you open Heliograph, kept so emails can link back to it (Settings → Alerts can say otherwise)."""
            host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()
            if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?", host):
                return
            a = api_for(user)
            base = f"{'https' if self._https() else 'http'}://{host}"
            if a is not None and a.e.state.get(alerts.ADDRESS_KEY) != base:
                a.e.state.set(alerts.ADDRESS_KEY, base)

        def _https(self):
            return ((self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                    or '"https"' in (self.headers.get("CF-Visitor") or ""))

        def _cookie(self, token, max_age):
            v = (f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
                 + ("; Secure" if self._https() else ""))
            return {"Set-Cookie": v}

        def _auth(self, method, path, body):
            """/auth/*: sign in, register, sign out, and what the sign-in page needs to know."""
            if method == "GET" and path == "/auth/state":
                return 200, {"first_run": hub.first_run(), "existing_data": hub.has_legacy_data(),
                             "old_password": bool(hub.setup_code_hash()), "user": self._user()}, None
            if method != "POST":
                return 404, {"error": "not found"}, None
            if path == "/auth/logout":
                hub.accounts.end_session(self._token())
                return 200, {"ok": True}, self._cookie("", 0)
            name = (body.get("username") or "").strip().lower()
            if path == "/auth/login":
                wait = throttle.wait_for(name)
                if wait:
                    return 429, {"error": f"Too many failed attempts; try again in {int(wait) + 1} s"}, None
                if not hub.accounts.verify(name, body.get("password") or ""):
                    throttle.failed(name)
                    server_log.warning("Failed sign-in for '%s'", name[:40])
                    return 401, {"error": "Wrong username or password"}, None
                throttle.ok(name)
            elif path == "/auth/register":
                key = "\0register"
                wait = throttle.wait_for(key)
                if wait:
                    return 429, {"error": f"Too many failed attempts; try again in {int(wait) + 1} s"}, None
                try:
                    name = hub.register(name, body.get("password") or "", body.get("code") or "")
                except AccountError as e:
                    throttle.failed(key)
                    return 400, {"error": str(e)}, None
                server_log.info("New account '%s'%s", name, " (admin)" if hub.accounts.is_admin(name) else "")
            else:
                return 404, {"error": "not found"}, None
            token = hub.accounts.new_session(name)
            return 200, {"user": name, "admin": hub.accounts.is_admin(name)}, self._cookie(token, SESSION_DAYS * 86400)

        def _admin(self, user, method, path, body):
            if not hub.accounts.is_admin(user):
                raise ApiError(403, "Only the admin can do that")
            if method == "GET" and path == "/api/admin/users":
                url, _, admin_acct = hub.admin_refresher()
                users = [dict(u, avatar=avatar_version(hub.users_dir / u["name"])) for u in hub.accounts.users()]
                return {"users": users, "invites": hub.accounts.invites(), "me": user,
                        "refresher": {"set": bool(url), "admin_account": admin_acct}}
            if method == "POST" and path == "/api/admin/user/refresher":
                try:
                    hub.set_refresher_account(str(body.get("name") or ""), str(body.get("account") or ""))
                except AccountError as e:
                    raise ApiError(400, str(e))
                return {"users": hub.accounts.users()}
            if method == "POST" and path == "/api/admin/invite":
                code = hub.accounts.create_invite(user)
                return {"code": code, "invites": hub.accounts.invites()}
            if method == "POST" and path == "/api/admin/invite/delete":
                hub.accounts.delete_invite(str(body.get("id") or ""))
                return {"invites": hub.accounts.invites()}
            if method == "POST" and path == "/api/admin/user/delete":
                try:
                    hub.delete_user(str(body.get("name") or ""), user)
                except AccountError as e:
                    raise ApiError(400, str(e))
                return {"users": hub.accounts.users()}
            raise ApiError(404, "not found")

        def _public_icon(self, path):
            if path == "/manifest.webmanifest":
                logo = (parse_qs(urlparse(self.path).query).get("logo") or [""])[0]
                if logo in LOGO_KEYS:                     # the icon this browser chose in Settings
                    return self._send(200, manifest(f"/logos/{logo}-180.png", f"/logos/{logo}-512.png"),
                                      "application/manifest+json")
                return self._send(200, MANIFEST, "application/manifest+json")
            custom = APP_DIR / "icons" / f"{APP_ICON_KEY}.png"            # your own icon, if you've added one
            if custom.is_file() and custom.stat().st_size < 5_000_000:
                return self._send(200, custom.read_bytes(), "image/png")
            return self._send(200, ICON_512 if path == "/icon-512.png" else TOUCH_ICON, "image/png")

        def _route(self, method):
            started = time.monotonic()
            try:
                return self._route_inner(method)
            finally:
                took = time.monotonic() - started
                if took > SLOW_REQUEST:                      # where the time goes when the app feels slow
                    server_log.info("Slow request: %s %s took %.1f s", method, urlparse(self.path).path[:80], took)

        def _route_inner(self, method):
            u = urlparse(self.path)
            path, q = u.path, parse_qs(u.query)
            try:
                # public: app icons (Home Screen fetches send no cookie), service logos, the sign-in page
                if method == "GET" and path in PUBLIC_ICON_PATHS:
                    return self._public_icon(path)
                if method == "GET" and path == "/sw.js":                  # the service worker: holds nothing private
                    return self._send(200, worker, "text/javascript; charset=utf-8",
                                      extra={"Cache-Control": "no-cache"})
                if method == "GET" and path == "/favicon.ico":
                    return self._icon(APP_ICON_KEY)
                if method == "GET" and path.startswith("/icons/"):
                    return self._icon(path[len("/icons/"):])
                if method == "GET" and path.startswith("/logos/"):         # public, like the app icons
                    logo = LOGOS.get(path[len("/logos/"):])
                    if not logo:
                        return self._send(404, {"error": "no such logo"})
                    return self._send(200, logo[0], logo[1], extra={"Cache-Control": "public, max-age=604800"})
                if method == "GET" and path.startswith("/fonts/"):         # public: the sign-in page uses them too
                    font = FONTS.get(path[len("/fonts/"):])
                    if not font:
                        return self._send(404, {"error": "no such font"})
                    return self._send(200, font, "font/woff2", extra={"Cache-Control": "public, max-age=2592000"})
                body = {}
                if method == "POST":
                    if self.headers.get(HEADER) != HEADER_VALUE:            # CSRF: only the page's own requests
                        return self._send(403, {"error": "missing header"})
                    try:
                        n = max(0, int(self.headers.get("Content-Length") or 0))
                    except ValueError:
                        return self._send(400, {"error": "bad Content-Length"})
                    if n > (AVATAR_BODY_MAX if path == "/api/account/avatar" else 65536):
                        # Read (and drop) a moderately oversized body first: replying while the sender is still
                        # sending breaks its connection on Linux, and the page would see no message at all.
                        self.close_connection = True
                        left = n if n <= 2_000_000 else 0
                        while left > 0:
                            chunk = self.rfile.read(min(left, 65536))
                            if not chunk:
                                break
                            left -= len(chunk)
                        return self._send(413, {"error": "too large"}, extra={"Connection": "close"})
                    raw = self.rfile.read(n) if n else b""
                    body = json.loads(raw or b"{}")
                    if not isinstance(body, dict):
                        raise ApiError(400, "send a JSON object")
                if path.startswith("/auth/"):
                    code, res, extra = self._auth(method, path, body)
                    return self._send(code, res, extra=extra)
                user, by_app = self._user(), False
                if not user and path.startswith("/api/"):
                    user = self._app_user()
                    by_app = bool(user)
                    if by_app and path.startswith(APP_REFUSED):
                        return self._send(403, {"error": "An app can't do this: use Heliograph in a browser"})
                if method == "GET" and path in ("/", "/index.html"):
                    if user:
                        self._remember_address(user)
                    return self._send(200, html if user else login_html, "text/html; charset=utf-8",
                                      extra={"X-Heliograph-Page": "app" if user else "sign-in"})
                if not path.startswith("/api/"):
                    return self._send(404, {"error": "not found"})
                if not user:
                    return self._send(401, {"error": "Please sign in"})
                if path == "/api/me":
                    return self._send(200, {"user": user, "admin": hub.accounts.is_admin(user),
                                            "avatar": avatar_version(hub.users_dir / user),
                                            "logo": ui_prefs(hub.users_dir / user).get("logo", ""),
                                            "page": page_version})
                if method == "POST" and path == "/api/account/logo":       # Settings → Appearance → App icon
                    try:
                        prefs = set_ui_pref(hub.users_dir / user, "logo", str(body.get("logo") or ""))
                    except ValueError as e:
                        raise ApiError(400, str(e))
                    return self._send(200, {"logo": prefs.get("logo", "")})
                if method == "GET" and path.startswith("/api/avatar/"):     # yours, or anyone's for the admin
                    name = unquote(path[len("/api/avatar/"):])
                    known = {u["name"] for u in hub.accounts.users()}      # only real account names reach the disk
                    if name not in known or (name != user and not hub.accounts.is_admin(user)):
                        return self._send(404, {"error": "no picture"})
                    f = avatar_file(hub.users_dir / name)
                    if not f or f.stat().st_size > AVATAR_MAX:
                        return self._send(404, {"error": "no picture"})
                    return self._send(200, f.read_bytes(), AVATAR_TYPES[f.suffix[1:]],
                                      extra={"Cache-Control": "private, max-age=31536000"})   # the URL carries ?v=
                if method == "POST" and path == "/api/account/avatar":
                    folder = hub.users_dir / user
                    if body.get("remove"):
                        remove_avatar(folder)
                        return self._send(200, {"avatar": 0})
                    try:
                        return self._send(200, {"avatar": save_avatar(folder, body.get("image"))})
                    except ValueError as e:
                        raise ApiError(400, str(e))
                if method == "POST" and path == "/api/account/password":
                    if not hub.accounts.verify(user, body.get("current") or ""):
                        raise ApiError(400, "Your current password is wrong")
                    try:
                        hub.accounts.set_password(user, body.get("new") or "")
                    except AccountError as e:
                        raise ApiError(400, str(e))
                    token = hub.accounts.new_session(user)           # other sessions are signed out
                    return self._send(200, {"ok": True}, extra=self._cookie(token, SESSION_DAYS * 86400))
                if path.startswith("/api/admin/"):
                    return self._send(200, self._admin(user, method, path, body))
                if path == "/api/apps":                      # Account → Apps: tokens for the iPhone app
                    if method == "POST":
                        token = hub.accounts.new_app_token(user, body.get("name"))
                        return self._send(200, {"token": token, "apps": hub.accounts.app_tokens(user)})
                    return self._send(200, {"apps": hub.accounts.app_tokens(user)})
                if method == "POST" and path == "/api/apps/revoke":
                    hub.accounts.revoke_app_token(user, str(body.get("id") or ""))
                    return self._send(200, {"apps": hub.accounts.app_tokens(user)})
                api = api_for(user)
                if api is None:
                    return self._send(503, {"error": "Your settings couldn't be loaded; see the server log"})
                m = re.fullmatch(r"/api/book/(\d+)/hardcover", path) if method == "GET" else None
                if m:                                    # a link in the book view: off to Hardcover, at your edition
                    try:
                        url = api.e.hardcover_url(int(m.group(1)))
                    except KeyError:
                        raise ApiError(404, "no such book")
                    except Exception as e:
                        raise ApiError(FAILED, f"Couldn't reach Hardcover: {str(e)[:200]}")
                    if (q.get("json") or [""])[0]:       # the page puts the real address on the link, so a phone
                        return self._send(200, {"url": url})     # can open it in the Hardcover app
                    return self._send(302, b"", "text/plain", extra={"Location": url})
                m = re.fullmatch(r"/api/bookorbit/cover/(\d+)", path) if method == "GET" else None
                if m:                                    # BookOrbit covers need the API key, so they come through here
                    try:
                        img = api.e.bookorbit().thumbnail(int(m.group(1)), (q.get("t") or [""])[0][:40] or None)
                    except Exception:
                        img = None
                    if not img:
                        return self._send(404, {"error": "no cover"})
                    return self._send(200, img[0], img[1], extra={"Cache-Control": "private, max-age=604800"})
                m = re.fullmatch(r"/api/open/(fable)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
                                 path) if method == "GET" else None
                if m:                                    # "open ↗" for a service whose page address needs looking up
                    prov = next((p for p in api.e.providers if p.key == m.group(1)), None)
                    try:
                        url = prov.web_url(m.group(2)) if prov else None
                    except Exception as e:
                        raise ApiError(FAILED, f"Couldn't reach {m.group(1).title()}: {str(e)[:200]}")
                    if not url:                          # opened in a new tab, so words rather than JSON
                        name = m.group(1).title()
                        gone = (f"{name} doesn't have this book any more: it may have replaced it with another "
                                f"entry. In Heliograph, open the book and use \"Find edition...\" on {name} to link it "
                                "again.\n")
                        return self._send(404, gone.encode(), "text/plain; charset=utf-8")
                    return self._send(302, b"", "text/plain", extra={"Location": url})
                if method == "GET" and path == "/api/backup/download":
                    data, name, ctype = api._guard(backup.download, api.e, (q.get("fmt") or ["json"])[0],
                                                   (q.get("day") or [None])[0])
                    return self._send(200, data, ctype, extra={"Content-Disposition": f'attachment; filename="{name}"'})
                if method == "GET" and path == "/api/import/log":
                    data, name, ctype = api.import_log((q.get("fmt") or ["txt"])[0])
                    return self._send(200, data, ctype, extra={"Content-Disposition": f'attachment; filename="{name}"'})
                self._send(200, self._dispatch(api, method, path, q, body))
            except ApiError as e:
                self._send(e.code, {"error": e.message})
            except json.JSONDecodeError:
                self._send(400, {"error": "bad json"})
            except Exception as e:
                server_log.error("Web request failed: %s", e)
                self._send(500, {"error": "internal error"})

        def _icon(self, key):
            """Custom service icons: put <service>.svg/.png/.webp/.jpg in the data volume's icons/ folder."""
            # Only fixed names are ever looked up: the path comes from this table, never from the request text.
            names = {k: k for k in ("hardcover", APP_ICON_KEY) + SERVICE_KEYS}
            safe = names.get(key)
            if safe:
                for ext, ctype in ICON_TYPES.items():
                    f = APP_DIR / "icons" / f"{safe}.{ext}"
                    if f.is_file() and f.stat().st_size < 5_000_000:
                        return self._send(200, f.read_bytes(), ctype)
            if key == APP_ICON_KEY:
                return self._send(200, FALLBACK_ICON, "image/svg+xml")
            self._send(404, {"error": "no custom icon"})

        def _dispatch(self, api, method, path, q, body):
            if method == "GET":
                if path == "/api/status":
                    return api.status()
                if path == "/api/books":
                    return api.books(q)
                if path == "/api/settings":
                    return api.settings()
                if path == "/api/about":
                    return api.about()
                if path == "/api/log":
                    return api.log_lines(qint(q, "n", 120, 1, 500))
                if path == "/api/import":
                    return api.import_status()
                if path == "/api/editions":
                    return dict(api.e.ed_job)
                if path == "/api/link-all":
                    return dict(api.e.link_job)
                if path == "/api/hardcover/cleanup":
                    return api._guard(api.e.hardcover_cleanup)
                if path == "/api/removals":
                    return api.e.pending_removals()
                if path == "/api/hardcover/dates":
                    return dict(api.e.dates_job)
                if path == "/api/health":
                    return dict(api.e.health_job,
                                can=[{"key": p.key, "label": p.label} for p in api.e.health_services()])
                if path == "/api/matching":
                    return api.e.matching_status()
                if path == "/api/bookorbit/owned":
                    return dict(api.e.own_job)
                if path == "/api/bookorbit/libraries":
                    return api.bookorbit_libraries()
                if path == "/api/bookorbit/shelves":
                    return api.bookorbit_shelves()
                if path == "/api/bookorbit/want":
                    return wantlist.view(api.e)
                if path == "/api/bookorbit/covers":
                    return dict(api.e.cover_job)
                if path == "/api/bookorbit":
                    return dict(api.e.bo_job, bo_url=api.cfg["bookorbit"].get("url") or "",
                                bo_web=api.cfg["bookorbit"].get("web_url") or "")
                m = re.fullmatch(r"/api/book/(\d+)", path)
                if m:
                    return api.book(int(m.group(1)))
                m = re.fullmatch(r"/api/book/(\d+)/cover", path)
                if m:
                    return api.cover(int(m.group(1)))
                if path == "/api/wrapped":
                    return api._guard(api.e.wrapped_status)
                if path == "/api/wrapped/saved":
                    return {"saved": api.e.wrapped_seen()}
                m = re.fullmatch(r"/api/book/(\d+)/about", path)
                if m:
                    return api._guard(api.e.book_about, int(m.group(1)))
                m = re.fullmatch(r"/api/book/(\d+)/editions", path)
                if m:
                    return api._guard(api.e.hardcover_editions, int(m.group(1)))
                m = re.fullmatch(r"/api/book/(\d+)/(\w+)/editions", path)
                if m:
                    return api._guard(api.e.service_editions, int(m.group(1)), m.group(2))
                m = re.fullmatch(r"/api/book/(\d+)/similar", path)
                if m:
                    return api._guard(api.e.similar_books, int(m.group(1)),
                                      force=(q.get("force") or [""])[0] == "1")
                if path == "/api/stats":
                    rng, a, b = ((q.get(k) or [""])[0].strip() or None for k in ("range", "from", "to"))
                    return api._guard(api.e.reading_stats, rng or "year", a, b)
                if path == "/api/series":
                    return api._guard(api.e.series_next, force=(q.get("force") or [""])[0] == "1")
                if path == "/api/next-read":
                    return api._guard(api.e.next_read)
                if path == "/api/by-hand":
                    return api._guard(byhand.view, api.e)
                if path == "/api/unrated":
                    return api.e.unrated()
                if path == "/api/pace":
                    return {"pace": api._guard(api.e.reading_pace)}
                if path == "/api/backup":
                    return backup.status(api.e)
                if path == "/api/backup/changes":
                    return restore.view(api.e)
                if path == "/api/lists":
                    return api._guard(api.e.other_lists)
                if path == "/api/checkup":
                    return api._guard(api.e.library_checkup)
                if path == "/api/hardcover/sign-in":
                    return api.hardcover_sign_in()
                if path == "/api/goal":
                    return {"goal": api._guard(api.e.reading_goal)}
                if path == "/api/push":                          # Settings → Alerts → This device
                    return {"key": push.public_key(api.e.state), "devices": push.devices(api.e.state)}
                if path == "/api/app/summary":                   # the iPhone app's Home and widgets
                    return api.app_summary()
                if path == "/api/app/search":                    # the share sheet: find a book on Hardcover
                    return {"books": api._guard(api.e.find_on_hardcover, (q.get("q") or [""])[0])}
                m = re.fullmatch(r"/api/wrapped/(\d{4})(?:-(\d\d))?", path)               # a year, or a month of it
                if m:
                    return api._guard(api.e.wrapped, *m.groups())
                m = re.fullmatch(r"/api/wrapped/(\d{4})(?:-(\d\d))?/card", path)
                if m:
                    page, colour = (q.get("page") or [""])[0], (q.get("colour") or ["0"])[0]
                    if not re.fullmatch(r"[a-z]{0,20}", page) or not re.fullmatch(r"\d{1,2}", colour):
                        raise ApiError(400, "Unknown page")
                    card = api._guard(api.e.wrapped_card, *m.groups(), page=page or None, colour=int(colour))
                    return self._send(200, card[0], "image/png", extra={
                        "Content-Disposition": f'attachment; filename="{card[1]}"'})
                m = re.fullmatch(r"/api/book/(\d+)/share-card", path)
                if m:                                    # a picture to download, not JSON
                    card = api._guard(api.e.share_card, int(m.group(1)))
                    if not card:
                        return self._send(404, {"error": "no such book"})
                    return self._send(200, card[0], "image/png", extra={
                        "Content-Disposition": f'attachment; filename="{card[1]}"'})
            else:
                if path == "/api/sync":
                    return api.sync_now()
                if path == "/api/refresh-library":
                    return api.refresh_library()
                if path == "/api/settings":
                    return api.save_settings(body)
                if path == "/api/backup":
                    return api._guard(backup.run, api.e)
                if path == "/api/backup/compare":
                    api._guard(restore.look, api.e, body.get("day"))
                    return restore.view(api.e)
                if path == "/api/backup/put-back":
                    keys = body.get("keys")
                    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                        raise ApiError(400, "Send keys: a list of change keys")
                    api._guard(restore.start, api.e, keys)
                    return restore.view(api.e)
                if path == "/api/lists":
                    slugs, every = body.get("lists") or [], body.get("all") is True
                    if not isinstance(slugs, list) or not all(isinstance(x, str) for x in slugs):
                        raise ApiError(400, "Send lists: the slugs of your Hardcover lists")
                    return api._guard(api.e.pick_lists, slugs, every)
                if path == "/api/checkup/hide":
                    return api.e.checkup_hide(body.get("key"))
                m = re.fullmatch(r"/api/hardcover/sign-in/(start|cancel|sign-out)", path)
                if m:
                    return api.hardcover_sign_in(m.group(1))
                if path == "/api/import":
                    return api.import_start(body)
                if path == "/api/import/cancel":
                    return api.import_cancel()
                if path == "/api/import/retry-failed":
                    return api.import_retry()
                if path == "/api/editions":
                    return dict(api._guard(api.e.start_edition_check, bool(body.get("fix"))))
                if path == "/api/link-all":
                    return dict(api._guard(api.e.start_link_all))
                if path == "/api/removals":
                    return api._guard(api.e.resolve_removals, bool(body.get("remove")))
                if path == "/api/hardcover/dates/scan":
                    return dict(api._guard(api.e.start_dates_scan))
                if path == "/api/matching/reset":
                    return api.e.reset_matching()
                if path == "/api/bookorbit/scan":
                    return dict(api._guard(api.e.start_bookorbit_scan, bool(body.get("full"))))
                if path == "/api/bookorbit/owned":
                    return dict(api._guard(api.e.start_bookorbit_owned))
                if path == "/api/bookorbit/want/same":
                    try:
                        n = int(body["id"])
                    except (KeyError, TypeError, ValueError):
                        raise ApiError(400, "Send title and id")
                    return api._guard(wantlist.its_right, api.e, body.get("title"), n)
                if path == "/api/bookorbit/want":                # a look at which books: writes nothing
                    api._guard(wantlist.look, api.e)
                    return wantlist.view(api.e)
                if path == "/api/bookorbit/libraries":
                    ids = body.get("libraries")
                    if not isinstance(ids, list) or not all(isinstance(x, int) or (isinstance(x, str) and x.isdigit())
                                                            for x in ids) or len(ids) > 1000:
                        raise ApiError(400, "Send libraries: the ids of the BookOrbit libraries to sync")
                    return api.bookorbit_libraries([int(x) for x in ids])
                if path == "/api/bookorbit/shelves":
                    ids, every = body.get("shelves") or [], body.get("all") is True
                    if not isinstance(ids, list) or not all(isinstance(x, (int, str)) and len(str(x)) < 30
                                                            for x in ids):
                        raise ApiError(400, "Send shelves: the ids of your BookOrbit shelves")
                    ids = [str(x) for x in ids]
                    return api.bookorbit_shelves(ids, every)
                if path == "/api/bookorbit/covers":
                    return dict(api._guard(api.e.start_bookorbit_covers, body.get("apply") is True,
                                           str(body.get("ratio") or "")[:20]))
                if path == "/api/bookorbit/apply":
                    keys = body.get("keys")
                    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                        raise ApiError(400, "Send keys: a list of book keys")
                    return dict(api._guard(api.e.apply_bookorbit, keys))
                if path == "/api/bookorbit/suggestion":
                    return api._guard(api.e.bookorbit_use_suggestion, str(body.get("key") or ""))
                if path == "/api/bookorbit/search":
                    return api._guard(api.e.bookorbit_search, str(body.get("key") or ""), str(body.get("query") or ""))
                if path == "/api/bookorbit/aside":
                    return api._guard(api.e.bookorbit_set_aside, str(body.get("key") or ""),
                                      body.get("aside") is not False)
                if path == "/api/bookorbit/add":
                    return api._guard(api.e.bookorbit_add_to_hardcover, str(body.get("key") or ""),
                                      str(body.get("ref") or ""))
                if path == "/api/bookorbit/link":
                    return api._guard(api.e.bookorbit_link, str(body.get("key") or ""), str(body.get("ref") or ""))
                if path == "/api/health/check":
                    keys = body.get("services")
                    if keys is not None and (not isinstance(keys, list) or not all(isinstance(k, str) for k in keys)):
                        raise ApiError(400, "Send services: a list of service keys")
                    return dict(api._guard(api.e.start_health_check, keys))
                if path == "/api/health/stop":
                    return dict(api.e.stop_health_check())
                if path == "/api/health/fix":
                    keys = body.get("keys")
                    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                        raise ApiError(400, "Send keys: a list of book keys")
                    return dict(api._guard(api.e.fix_health, keys))
                if path == "/api/hardcover/dates/apply":
                    keys = body.get("keys")
                    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                        raise ApiError(400, "Send keys: a list of change keys")
                    return dict(api._guard(api.e.apply_dates, keys))
                if path == "/api/hardcover/cleanup":
                    try:
                        ub, ed = int(body["id"]), int(body["edition_id"])
                    except (KeyError, TypeError, ValueError):
                        raise ApiError(400, "Send id and edition_id")
                    return api._guard(api.e.hardcover_set_edition, ub, ed)
                m = re.fullmatch(r"/api/wrapped/(\d{4})/seen", path)
                if m:
                    return api._guard(api.e.wrapped_dismiss, int(m.group(1)))
                m = re.fullmatch(r"/api/book/(\d+)/similar/want", path)
                if m:
                    try:
                        n = int(body["book_id"])
                    except (KeyError, TypeError, ValueError):
                        raise ApiError(400, "Send book_id")
                    return api._guard(api.e.similar_want, int(m.group(1)), n)
                if path == "/api/push":                          # this device wants notifications
                    dev = api._guard(push.add, api.e.state, body.get("subscription"), body.get("name"))
                    return {"id": dev, "devices": push.devices(api.e.state)}
                if path == "/api/push/remove":                   # by id, or by address (this device, signing out)
                    push.remove(api.e.state, str(body.get("id") or push.device_id(str(body.get("endpoint") or ""))))
                    return {"devices": push.devices(api.e.state)}
                if path == "/api/app/want":                      # the share sheet: add to Want to Read
                    try:
                        book_id = int(body.get("book_id"))
                    except (TypeError, ValueError):
                        raise ApiError(400, "book_id is needed")
                    return api._guard(api.e.want_to_read, book_id)
                if path in ("/api/series/want", "/api/series/hide", "/api/series/unhide-all"):
                    if path == "/api/series/unhide-all":
                        return api._guard(api.e.series_unhide_all)
                    try:
                        n = int(body["book_id" if path.endswith("want") else "series_id"])
                    except (KeyError, TypeError, ValueError):
                        raise ApiError(400, "Send book_id (want) or series_id (hide)")
                    if path.endswith("want"):
                        return api._guard(api.e.series_want, n)
                    return api._guard(api.e.series_hide, n, body.get("hide", True) is not False)
                m = re.fullmatch(r"/api/book/(\d+)/rate", path)                    # Home: stars for a finished book
                if m:
                    try:
                        n, was = float(body["rating"]), float(body["was"]) if body.get("was") else None
                    except (KeyError, TypeError, ValueError):
                        raise ApiError(400, "Send rating: 0.5 to 5")
                    return api._guard(api.e.rate_book, int(m.group(1)), n, was)
                m = re.fullmatch(r"/api/book/(\d+)/by-hand", path)          # you made these changes on StoryGraph
                if m:
                    return api._guard(byhand.done, api.e, int(m.group(1)), str(body.get("sig") or ""))
                m = re.fullmatch(r"/api/book/(\d+)/rate/hide", path)
                if m:
                    return api._guard(api.e.unrated_hide, int(m.group(1)))
                m = re.fullmatch(r"/api/book/(\d+)/(\w+)/edition", path)  # another edition of a service's book
                if m:
                    ed = str(body.get("edition_id") or "").strip()
                    if not ed or len(ed) > 200:
                        raise ApiError(400, "Send edition_id")
                    api._guard(api.e.service_set_edition, int(m.group(1)), m.group(2), ed)
                    return {"book": api.book(int(m.group(1)))}
                m = re.fullmatch(r"/api/book/(\d+)/edition", path)          # you picked another edition
                if m:
                    try:
                        ed = int(body["edition_id"])
                    except (KeyError, TypeError, ValueError):
                        raise ApiError(400, "Send edition_id")
                    res = api._guard(api.e.hardcover_set_edition, int(m.group(1)), ed, True)
                    return dict(res, book=api.book(int(m.group(1))))
                m = re.fullmatch(r"/api/book/(\d+)/push-all", path)
                if m:
                    return api.push_all(int(m.group(1)))
                m = re.fullmatch(r"/api/book/(\d+)/progress-back", path)
                if m:
                    return api.resolve_back(int(m.group(1)), body)
                m = re.fullmatch(r"/api/test/(\w+)", path)
                if m:
                    return api.test(m.group(1))
                m = re.fullmatch(r"/api/book/(\d+)/(\w+)/(search|link|unlink|skip|push|add)", path)
                if m:
                    ub, key, act = int(m.group(1)), m.group(2), m.group(3)
                    if api.e.provider(key) is None:
                        raise ApiError(404, "unknown service")
                    return {"search": lambda: api.search(ub, key, body), "link": lambda: api.link(ub, key, body),
                            "unlink": lambda: api.unlink(ub, key), "skip": lambda: api.skip(ub, key, body),
                            "push": lambda: api.push(ub, key), "add": lambda: api.add(ub, key, body)}[act]()
            raise ApiError(404, "not found")

        def do_GET(self):
            self._route("GET")
        def do_POST(self):
            self._route("POST")

    Handler.apis = apis
    return Handler


class WebServer:
    def __init__(self, hub, config, log, host="0.0.0.0"):
        self.hub = hub
        self.handler = make_handler(hub, config, log)
        self.httpd = ThreadingHTTPServer((host, int(config["web"]["port"])), self.handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True, name="web")

    @property
    def port(self):
        return self.httpd.server_address[1]

    def start(self):
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
