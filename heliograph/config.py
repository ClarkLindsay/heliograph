"""Config: /data/config.json (HELIOGRAPH_DIR) plus HELIOGRAPH__<section>__<key> environment overrides."""
import copy
import json
import os
import threading
from pathlib import Path
from .crypto import Crypto, CryptoError, read_secret_file

_SAVE_LOCK = threading.RLock()

APP_DIR = Path(os.environ.get("HELIOGRAPH_DIR") or "/data")
CONFIG_PATH = APP_DIR / "config.json"
DB_PATH = APP_DIR / "state.db"
LOG_PATH = APP_DIR / "heliograph.log"
HEARTBEAT_PATH = APP_DIR / "heartbeat"

DEFAULTS = {
    "hardcover": {                   # source of truth: sign in (hardcover_login.py), or a token you paste
        "token": "", "access_token": "", "refresh_token": "", "access_until": 0,
        "client_id": "",             # your own app on Hardcover, instead of Heliograph's (forks)
        "home_url": "",
    },
    "goodreads": {
        "enabled": False,
        "cookie": "",                 # full Cookie header; blank = pulled from the refresher
        "cookie_refresh_url": "",     # base URL of goodreads-cookie-refresher
        "cookie_refresh_token": "",   # REFRESHER_AUTH_TOKEN, if set
        "cookie_refresh_account": "", # the refresher's account id (its ACCOUNTS list); blank = its default account
        "user_agent": "",             # blank = same Firefox UA ShelfSync uses
        "request_delay_seconds": 3,   # minimum gap between Goodreads requests; bursts are what trigger WAF challenges
        "waf_cooldown_minutes": 15,   # after a challenge the refresher can't clear, leave Goodreads alone this long
        "favorites_shelf": "favorites",  # your Hardcover Favorites go on this shelf (made the first time it's used)
        "home_url": "",               # where the dashboard icon links; blank = the service's homepage
        "session_info": "",           # kept by Heliograph: the session's form token and your user id
    },
    "storygraph": {"enabled": False, "session_cookie": "", "remember_user_token": "", "home_url": "",
                   "by_hand": False},     # with syncing off: list on Home what to change there yourself
    "fable": {"enabled": False, "email": "", "password": "", "id_token": "",
              "refresh_token": "", "token_expires_at": 0, "user_id": "", "home_url": ""},
    "pagebound": {"enabled": False, "email": "", "password": "", "id_token": "",
                  "refresh_token": "", "token_expires_at": 0, "api_token": "", "user_id": "", "home_url": ""},
    "librarything": {
        "enabled": False,
        "username": "", "password": "",       # signs in through LibraryThing's app endpoint (like the plugin)
        "session_cookie": "",                 # or paste cookie_userid/cookie_usernum/cookie_userchecksum
        "read_collection_id": 0,              # 0 = "Your library"; set e.g. 5 for "Read but unowned"
        "user_agent": "", "home_url": "",
    },
    "bookorbit": {
        "url": "",                   # e.g. http://host.docker.internal:3000
        "web_url": "",               # where you open BookOrbit in your browser, for links (blank: worked out from url)
        "api_key": "",               # BookOrbit -> Settings -> API keys
        "auto_ebook": True,          # adding an ebook to an audiobook switches its Hardcover edition to the ebook
        "from_hardcover": True,      # copy your Hardcover star ratings and reviews into BookOrbit
        "reviews_to_hardcover": False,   # BookOrbit Personal Reviews -> Hardcover (and on to the services)
        "cawpile_in_reviews": False,     # ...with your CAWPILE scores as the last line (needs reviews_to_hardcover)
        "want_to_read": False,       # BookOrbit books that aren't on Hardcover -> Want to Read there (wantlist.py)
        "mark_owned": False,         # your BookOrbit books -> your Hardcover Owned list, and owned on the services
        "libraries_off": "",         # ids of the BookOrbit libraries NOT synced (Settings -> BookOrbit ->
                                     # Your libraries); a library made later stays off until you tick it
        "shelves": "",               # your BookOrbit shelves -> Hardcover lists of the same name (ids, comma-separated,
                                     # or * for all of them); from there they go on like any list
    },
    "alerts": {                      # a message when something needs you (alerts.py)
        "ntfy_url": "",              # e.g. https://ntfy.sh/your-secret-topic (or your own ntfy server)
        "ntfy_token": "",            # an ntfy access token, if the topic needs one
        "webhook_url": "",           # gets JSON {title, message, level, text, content}: Slack and Discord take it as-is
        "email_to": "",              # email needs smtp_host too
        # what each channel is used for: all (alerts and the digest), alerts or digest
        # what each channel is for: all, alerts, digest, or off (its settings stay)
        "ntfy_for": "all", "webhook_for": "all", "email_for": "all",
        "push_for": "alerts",        # notifications on the devices where you turned them on (push.py)
        "smtp_host": "", "smtp_port": 587, "smtp_security": "starttls",     # starttls | ssl | none
        "smtp_user": "", "smtp_password": "", "smtp_from": "",
        "after_minutes": 15,         # a problem alerts once it has lasted this long (a blip never does)
        "failing_books": True,       # alert when books keep failing on a service, not only for logins
        "app_url": "",               # Heliograph's address for links in emails; blank: where you last opened it
        "weekly_digest": False,      # your week in books, by the channels set to send it (digest.py)
        "digest_day": "sunday",      # sent at the first sync after 6 pm that day
    },
    "web": {
        "enabled": True,
        "port": 8080,
        "password": "",              # optional; enables HTTP Basic auth (any username)
        "allowed_hosts": "",         # unused since 0.9.0 (the first account needs the setup code from the log)
    },
    "common": {
        "poll_interval_minutes": 5,
        "min_update_interval_seconds": 60,   # plugin: track frequency
        "progress_mode": "pages",            # pages | percent  (plugin: sync by remote pages)
        "progress_step_percent": 1,          # plugin: progress step
        "progress_step_pages": 1,
        "link_by_isbn": True,                # plugin: Automatically link by ISBN
        "link_by_title": True,               # plugin: Automatically link by title and author
        "preferred_language": "English",     # only link editions in this language (blank = any) where the service says
        "avoid_audiobooks": True,            # never link an audiobook edition where the service says which is which
        "remove_from_services": "off",       # off | want | all: books you remove from Hardcover come off your services
        "sync_want_to_read": True,
        "sync_paused_dnf": False,
        "sync_ratings": True,
        "ask_rating": True,                  # Home asks for stars when you finish a book without a rating
        "read_wait_minutes": 10,             # a book marked Read waits this long before it goes out (0 = at once)
        "sync_reviews": False,               # send your Hardcover reviews to the services
        "sync_owned": True,                  # books on your Hardcover Owned list are marked owned on the services
        "sync_favorites": True,              # books on your Hardcover Favorites list go to each service's favorites
        "lists": "",                         # your other Hardcover lists to send on (slugs, comma-separated): a shelf
                                             # on Goodreads, a tag on StoryGraph
        "sync_notes": False,                 # public notes and quotes on Hardcover -> StoryGraph's journal (notes.py)
        "backup": True,                      # a daily copy of your Hardcover library (backup.py)
        "overwrite_reviews": False,          # ...even over a review you wrote there yourself
        "initial_sync": "baseline",          # baseline = record library, push only later changes | import_all
        "verbose_logging": False,
    },
}

ENV_PREFIX = "HELIOGRAPH__"
# Values that are encrypted at rest in config.json when a key is configured (and accepted as "enc:v1:..." anywhere).
SECRET_FIELDS = {
    ("hardcover", "token"), ("hardcover", "access_token"), ("hardcover", "refresh_token"),
    ("goodreads", "cookie"), ("goodreads", "cookie_refresh_token"), ("goodreads", "session_info"),
    ("storygraph", "session_cookie"), ("storygraph", "remember_user_token"),
    ("fable", "password"), ("fable", "id_token"), ("fable", "refresh_token"),
    ("pagebound", "password"), ("pagebound", "id_token"), ("pagebound", "refresh_token"), ("pagebound", "api_token"),
    ("librarything", "password"), ("librarything", "session_cookie"), ("web", "password"),
    ("bookorbit", "api_key"), ("alerts", "ntfy_token"), ("alerts", "webhook_url"), ("alerts", "smtp_password"),
}


class ConfigError(Exception):
    pass


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def _coerce(default, raw):
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(raw)
    return raw


class Config:
    def __init__(self, path=CONFIG_PATH, crypto=None, env=True):
        """env: apply HELIOGRAPH__<section>__<key> environment overrides. They belong to whoever set up the
        container, so with several users only the admin's config (and the server's own) reads them."""
        self.path = Path(path)
        try:
            self.crypto = crypto if crypto is not None else Crypto()
        except CryptoError as e:
            raise ConfigError(str(e))
        self.data = copy.deepcopy(DEFAULTS)
        if self.path.exists():
            _merge(self.data, json.loads(self.path.read_text(encoding="utf-8")))
        self._env = set()          # settings supplied via environment; never written back to the file
        for name, raw in (os.environ.items() if env else ()):
            up = name.upper()
            if not up.startswith(ENV_PREFIX):
                continue
            body = name[len(ENV_PREFIX):]
            from_file = body.upper().endswith("_FILE")           # HELIOGRAPH__fable__password_FILE=/run/secrets/x
            parts = (body[:-5] if from_file else body).lower().split("__")
            if len(parts) == 2 and parts[0] in self.data and parts[1] in self.data[parts[0]]:
                sec, key = parts
                if from_file:
                    try:
                        raw = read_secret_file(raw)
                    except OSError as e:
                        raise ConfigError(f"{name}: can't read {raw}: {e}")
                self.data[sec][key] = _coerce(self.data[sec][key], raw)
                self._env.add((sec, key))
        self._plaintext_on_disk = 0
        try:
            for sec, key in SECRET_FIELDS:
                v = self.data[sec][key]
                if Crypto.is_encrypted(v):
                    self.data[sec][key] = self.crypto.decrypt(v)
                elif v and (sec, key) not in self._env:
                    self._plaintext_on_disk += 1
        except CryptoError as e:
            raise ConfigError(str(e))

    @property
    def encryption_enabled(self):
        return self.crypto.enabled

    def __getitem__(self, k):
        return self.data[k]

    def save(self):
        with _SAVE_LOCK:                             # services save their own tokens/cookies from different threads
            self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out = copy.deepcopy(self.data)
        if self.crypto.enabled:                      # secrets are stored encrypted whenever a key is configured
            for sec, key in SECRET_FIELDS:
                if out[sec][key] and not Crypto.is_encrypted(out[sec][key]):
                    out[sec][key] = self.crypto.encrypt(out[sec][key])
        on_disk = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        for sec, key in self._env:
            if key in on_disk.get(sec, {}):
                out[sec][key] = on_disk[sec][key]
            else:
                out[sec].pop(key, None)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
        self._plaintext_on_disk = 0 if self.crypto.enabled else sum(
            1 for sec, key in SECRET_FIELDS if out[sec][key] and (sec, key) not in self._env)
