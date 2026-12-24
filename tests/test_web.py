import base64
import json
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.request
from urllib.parse import quote
import urllib.error
from unittest import mock

import urllib3

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph.config import Config
from heliograph.engine import Engine
from heliograph.hardcover import Book
from heliograph.providers.base import Provider, Match
from heliograph.state import State
from heliograph.hub import Hub, Runtime, OWNER
from heliograph.web import WebServer

H = {"X-Requested-With": "heliograph-ui", "Content-Type": "application/json"}


class FakeHC:
    def __init__(self):
        self.lib = {}
    def fetch_library(self):
        return list(self.lib.values())
    def fetch_updated_since(self, ts):
        return list(self.lib.values())
    def fetch_reading(self):
        return [b for b in self.lib.values() if b.status == "reading"]
    def fetch_one(self, i):
        return self.lib.get(i)
    def hydrate(self, b):
        b.hydrated = True
    def cover_url(self, b):
        return "https://covers.example/hc.jpg"


class Fake(Provider):
    key, label = "goodreads", "Goodreads"
    HOME = "https://www.goodreads.com/"
    def __init__(self, c, l):
        super().__init__(c, l)
        self.calls = []
    def book_url(self, rid):
        return f"https://x/{rid}"
    def parse_ref(self, t):
        return t.strip().split("/")[-1] if t.strip() else None
    def search(self, q):
        return [{"id": "99", "title": "Dune", "authors": ["Frank Herbert"], "pages": 412,
                 "cover": "https://covers.example/99.jpg"}]
    def finalize(self, c):
        return None if c["id"] == "audio" else Match(c["id"], c.get("pages") or 300)
    def find(self, b, i=True, t=True):
        return None  # automatic linking finds nothing
    def check_auth(self):
        return "Fake OK"
    def set_status(self, r, s, b):
        self.calls.append(("status", r, s))
    def set_progress(self, r, b, bp, rp):
        self.calls.append(("progress", r, b.pages))
    def set_rating(self, r, v, b):
        self.calls.append(("rating", r, v))


def call(srv, method, path, body=None, headers=None, host=None, cookie=None, raw_resp=False):
    """cookie=None sends the test's signed-in session (srv.cookie); cookie="" sends none."""
    h = dict(headers if headers is not None else (H if method == "POST" else {}))
    if host:
        h["Host"] = host
    token = getattr(srv, "cookie", "") if cookie is None else cookie
    if token:
        h["Cookie"] = f"hg_session={token}"
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}{path}", method=method, headers=h,
                                 data=json.dumps(body).encode()
                                 if body is not None else (b"{}" if method == "POST" else None))
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            if raw_resp:
                return r.status, r.headers
            return r.status, (json.loads(raw) if r.headers["Content-Type"].startswith("application/json") else raw)
    except urllib.error.HTTPError as e:
        if raw_resp:
            return e.code, e.headers
        return e.code, json.loads(e.read() or b"{}")


def session_of(headers):
    c = headers.get("Set-Cookie") or ""
    return c.split("hg_session=", 1)[1].split(";", 1)[0] if "hg_session=" in c else None


def fake_runtime(name, folder, tmp, books=None):
    folder.mkdir(parents=True, exist_ok=True)
    cfg = Config(folder / "config.json", env=False)
    cfg["goodreads"]["enabled"] = True
    cfg["common"]["initial_sync"] = "baseline"
    cfg["common"]["min_update_interval_seconds"] = 0
    log, hc = logging.getLogger("t." + name), FakeHC()
    p = Fake(cfg, log)
    eng = Engine(cfg, [p], State(folder / "state.db"), log, hardcover=hc, data_dir=folder)
    for b in books or []:
        hc.lib[b.ub_id] = b
    rt = Runtime(name, folder, cfg, eng.state, eng, log, folder / "heliograph.log")
    rt.hc, rt.p = hc, p
    return rt


def make_hub(tmp, setup_password="", books=None):
    server = Config(os.path.join(tmp, "server.json"), env=False)
    server["web"].update(port=0, password=setup_password)
    log = logging.getLogger("t.server")
    hub = Hub(server, log, data_dir=tmp, heartbeat=None,
              factory=lambda name, folder, admin: fake_runtime(name, folder, tmp, books(name) if books else None))
    hub.start(run_loops=False)
    srv = WebServer(hub, server, log, host="127.0.0.1")
    srv.start()
    return hub, srv


def setup(tmp):
    """One signed-in user ('alice', the admin) with two books; returns her config, fake Hardcover, provider, engine."""
    def lib(name):
        if name != "alice":
            return []
        return [Book(1, "Dune", authors=["Frank Herbert"], status="reading", pages=50, total_pages=400),
                Book(2, "Emma", authors=["Jane Austen"], status="read", rating=4)]
    hub, srv = make_hub(tmp, books=lib)
    hub.register("alice", "alice-password", code=hub.setup_code())
    srv.cookie = hub.accounts.new_session("alice")
    rt = hub.runtime("alice")
    srv.cfg_path = rt.dir / "config.json"
    return rt.config, rt.hc, rt.p, rt.engine, srv


def test_about_shows_versions():
    import requests
    import heliograph.web as web
    from heliograph import __version__

    class R:
        def __init__(self, code, body):
            self.status_code, self._b = code, body
        def json(self):
            return self._b
    seen, health = [], {"ok": True}

    def get(url, **kw):
        seen.append(url)
        if url.endswith("/releases/latest"):
            return R(200, {"tag_name": "v9.9.9"}) if "heliograph" in url else R(404, {})
        if "/tags" in url:
            return R(200, [{"name": "v1.9.0"}, {"name": "v1.10.0"}, {"name": "nightly"}])
        if url.endswith("/health"):
            return R(200, health)
        raise AssertionError(url)
    real = requests.get
    requests.get = get
    web._latest.clear()
    web._refresher_seen.clear()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg, hc, p, eng, srv = setup(tmp)
            try:
                a = call(srv, "GET", "/api/about")[1]
                assert a["heliograph"] == {"version": __version__, "latest": "9.9.9", "newer": True,
                                           "url": "https://github.com/ClarkLindsay/heliograph/releases"}
                assert "refresher" not in a                                  # none set up
                gr = eng.provider("goodreads")
                gr.cfg["cookie_refresh_url"] = "http://refresher:8080"
                gr.refresher_version = lambda: (health.get("version"), None)  # the test service has none of its own
                gr.refresher_endpoint = lambda: ("http://refresher:8080", None, "yours")
                a = call(srv, "GET", "/api/about")[1]
                assert a["refresher"]["version"] is None and a["refresher"]["latest"] == "1.10.0"   # highest tag
                health["version"] = "1.10.0"
                assert call(srv, "GET", "/api/about")[1]["refresher"]["version"] is None    # asked at most every 5 min
                web._refresher_seen.clear()
                assert call(srv, "GET", "/api/about")[1]["refresher"]["version"] == "1.10.0"
                assert sum(u.startswith("https://api.github.com/") for u in seen) == 3      # cached after that
            finally:
                srv.stop()
    finally:
        requests.get = real


def test_pages_security_and_status():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            code, body = call(srv, "GET", "/")
            assert code == 200 and b"Heliograph" in body and b"/api/me" in body  # the app
            code, body = call(srv, "GET", "/", cookie="")
            assert code == 200 and b"/auth/login" in body  # sign-in page
            assert (call(srv, "GET", "/api/status", cookie="")[0] == 401
                    and call(srv, "GET", "/api/status", cookie="forged")[0] == 401)
            # no CSRF header
            assert call(srv, "POST", "/api/sync", headers={"Content-Type": "application/json"})[0] == 403
            me = call(srv, "GET", "/api/me")[1]
            assert len(me.pop("page")) == 12 and me == {"user": "alice", "admin": True, "avatar": 0, "logo": ""}
            eng.run_once()
            code, st = call(srv, "GET", "/api/status")
            assert st["books"] == 2 and st["examined"] == 2 and st["services"][0]["key"] == "goodreads"
            assert (st["services"][0]["home"] == "https://www.goodreads.com/"
                    and st["hardcover_home"] == "https://hardcover.app/")
            cfg["goodreads"]["home_url"] = "https://www.goodreads.com/review/list"
            assert call(srv, "GET", "/api/status")[1]["services"][0]["home"].endswith("/review/list")
            cfg["goodreads"]["home_url"] = "javascript:alert(1)"                      # never used as a link
            assert call(srv, "GET", "/api/status")[1]["services"][0]["home"] == "https://www.goodreads.com/"
            cfg["goodreads"]["home_url"] = ""
            assert call(srv, "POST", "/api/settings", {"goodreads": {"home_url": "javascript:alert(1)"}})[0] == 400
            assert call(srv, "POST", "/api/settings",
                        {"hardcover": {"home_url": "https://hardcover.app/@me"}})[0] == 200
            assert call(srv, "GET", "/api/status")[1]["hardcover_home"] == "https://hardcover.app/@me"
            code, lst = call(srv, "GET", "/api/books")
            assert [b["title"] for b in lst["books"]] == ["Dune", "Emma"]                        # reading first
            assert lst["books"][0]["services"]["goodreads"]["state"] == "recorded" and lst["books"][0]["percent"] == 13
            assert call(srv, "GET", "/api/books?q=austen")[1]["total"] == 1
            assert call(srv, "GET", "/api/books?status=read")[1]["books"][0]["title"] == "Emma"
            # reading dates: nothing yet
            assert call(srv, "GET", "/api/hardcover/dates")[1] == {"running": False}
            assert call(srv, "POST", "/api/hardcover/dates/apply", {"keys": "x"})[0] == 400
            # no scan to apply from
            assert call(srv, "POST", "/api/hardcover/dates/apply", {"keys": ["5:0"]})[0] == 400
        finally:
            srv.stop()


def test_accounts_invites_and_isolation():
    def books(name):
        return {"alice": [Book(1, "Dune", status="reading")],
                "bob": [Book(7, "Bob's book", status="read")]}.get(name, [])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hub, srv = make_hub(tmp, books=books)
        try:
            # first account: with the setup code from the log it becomes the admin
            assert call(srv, "GET", "/auth/state", cookie="")[1]["first_run"] is True
            code, hdr = call(srv, "POST", "/auth/register", {"username": "Alice", "password": "alice-password",
                                                             "code": hub.setup_code()}, cookie="", raw_resp=True)
            assert code == 200 and "HttpOnly" in hdr["Set-Cookie"] and "SameSite=Lax" in hdr["Set-Cookie"]
            alice = session_of(hdr)
            me = call(srv, "GET", "/api/me", cookie=alice)[1]
            me.pop("page")
            assert me == {"user": "alice", "admin": True, "avatar": 0, "logo": ""}
            # later sign-ups need an invite code, used once
            assert call(srv, "POST", "/auth/register", {"username": "bob", "password": "bob-password"},
                        cookie="")[0] == 400
            code, r = call(srv, "POST", "/api/admin/invite", {}, cookie=alice)
            assert (code == 200 and len(r["code"]) >= 10 and len(r["invites"]) == 1
                    and r["code"] not in json.dumps(r["invites"]))
            assert call(srv, "POST", "/auth/register", {"username": "bob", "password": "short", "code": r["code"]},
                        cookie="")[0] == 400
            code, hdr = call(srv, "POST", "/auth/register",
                             {"username": "bob", "password": "bob-password", "code": r["code"]},
                             cookie="", raw_resp=True)
            assert code == 200
            bob = session_of(hdr)
            assert call(srv, "POST", "/auth/register",
                        {"username": "carol", "password": "carol-password", "code": r["code"]}, cookie="")[0] == 400
            # each user sees only their own library, settings and log
            hub.runtime("alice").engine.refresh_library()
            hub.runtime("bob").engine.refresh_library()
            assert [b["title"] for b in call(srv, "GET", "/api/books", cookie=alice)[1]["books"]] == ["Dune"]
            assert [b["title"] for b in call(srv, "GET", "/api/books", cookie=bob)[1]["books"]] == ["Bob's book"]
            assert call(srv, "GET", "/api/book/1", cookie=bob)[0] == 404
            call(srv, "POST", "/api/settings", {"common": {"poll_interval_minutes": 9}}, cookie=bob)
            assert (hub.runtime("bob").config["common"]["poll_interval_minutes"] == 9
                    and hub.runtime("alice").config["common"]["poll_interval_minutes"] == 5)
            assert (hub.users_dir / "bob" / "config.json").exists() and (hub.users_dir / "alice" / "state.db").exists()
            # only the admin manages users
            assert (call(srv, "GET", "/api/admin/users", cookie=bob)[0] == 403
                    and call(srv, "POST", "/api/admin/invite", {}, cookie=bob)[0] == 403)
            users = call(srv, "GET", "/api/admin/users", cookie=alice)[1]["users"]
            assert [u["name"] for u in users] == ["alice", "bob"]
            # sign-in: wrong password, throttling, sign-out
            assert (call(srv, "POST", "/auth/login", {"username": "bob", "password": "nope"}, cookie="")[0] == 401)
            assert call(srv, "POST", "/auth/login", {"username": "nobody", "password": "nope"}, cookie="")[0] == 401
            code, hdr = call(srv, "POST", "/auth/login", {"username": "BOB ", "password": "bob-password"}, cookie="",
                             raw_resp=True)
            assert code == 200
            bob2 = session_of(hdr)
            for _ in range(5):
                call(srv, "POST", "/auth/login", {"username": "alice", "password": "guess"}, cookie="")
            assert call(srv, "POST", "/auth/login", {"username": "alice", "password": "alice-password"},
                        cookie="")[0] == 429
            assert (call(srv, "POST", "/auth/logout", {}, cookie=bob2)[0] == 200
                    and call(srv, "GET", "/api/me", cookie=bob2)[0] == 401)
            # changing your password signs out your other sessions
            assert call(srv, "POST", "/api/account/password", {"current": "wrong", "new": "bob-password-2"},
                        cookie=bob)[0] == 400
            code, hdr = call(srv, "POST", "/api/account/password", {"current": "bob-password", "new": "bob-password-2"},
                             cookie=bob, raw_resp=True)
            assert (code == 200 and call(srv, "GET", "/api/me", cookie=bob)[0] == 401
                    and call(srv, "GET", "/api/me", cookie=session_of(hdr))[0] == 200)
            # deleting a user signs them out and keeps their folder aside
            # not yourself
            assert call(srv, "POST", "/api/admin/user/delete", {"name": "alice"}, cookie=alice)[0] == 400
            assert (call(srv, "POST", "/api/admin/user/delete", {"name": "bob"}, cookie=alice)[0] == 200)
            assert call(srv, "GET", "/api/me", cookie=session_of(hdr))[0] == 401 and hub.runtime("bob") is None
            assert not (hub.users_dir / "bob").exists() and any(p.name.startswith(".deleted-bob-")
                                                                for p in hub.users_dir.iterdir())
            assert "alice-password" not in open(os.path.join(tmp, "users.json")).read()
        finally:
            srv.stop()


def test_sharing_the_admins_cookie_refresher():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hub, srv = make_hub(tmp)
        try:
            hub.register("alice", "alice-password", code=hub.setup_code())
            alice = hub.accounts.new_session("alice")
            for n in ("bob", "carol"):
                hub.register(n, n + "-password", code=hub.accounts.create_invite("alice"))
            bob = hub.accounts.new_session("bob")
            assert hub.shared_refresher("bob") is None                              # admin has no refresher yet
            hub.runtime("alice").config["goodreads"].update(cookie_refresh_url="http://r:5080",
                                                            cookie_refresh_token="T")
            assert "ask the admin" in hub.shared_refresher("bob")["error"]          # nothing assigned yet
            def post(body, who=alice):
                return call(srv, "POST", "/api/admin/user/refresher", body, cookie=who)
            assert post({"name": "bob", "account": "bob"}, who=bob)[0] == 403       # users can't pick their own
            assert post({"name": "bob", "account": "default"})[0] == 400            # the admin's own account
            assert post({"name": "bob", "account": "Not ok!"})[0] == 400
            assert post({"name": "alice", "account": "x"})[0] == 400                # the admin uses Settings
            assert post({"name": "bob", "account": "Bob"})[0] == 200
            assert post({"name": "carol", "account": "bob"})[0] == 400              # one account per user
            assert hub.shared_refresher("bob") == {"url": "http://r:5080", "token": "T", "account": "bob"}
            u = call(srv, "GET", "/api/admin/users", cookie=alice)[1]
            assert (u["refresher"] == {"set": True, "admin_account": "default"}
                    and [x["refresher_account"] for x in u["users"]] == ["", "bob", ""])
            gr = next(p for p in hub.runtime("bob").engine.providers if p.key == "goodreads")
            assert gr.shared_refresher()["account"] == "bob"                       # wired into bob's sync
            hub.runtime("alice").config["goodreads"]["cookie_refresh_account"] = "bob"   # admin moves onto bob's
            assert "admin's own" in hub.shared_refresher("bob")["error"]
            # the admin's token never shows
            assert ('"T"' not in json.dumps(call(srv, "GET", "/api/settings", cookie=bob)[1]))
        finally:
            srv.stop()


def test_first_account_needs_the_setup_code():
    """Only someone who can read the server's log (or knows the pre-0.4 web password) can claim the install. A Host
    header saying "localhost" proves nothing: anyone can send one."""
    from heliograph.crypto import hash_password
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hub, srv = make_hub(tmp, setup_password=hash_password("old-web-password"))
        try:
            st = call(srv, "GET", "/auth/state", cookie="")[1]
            assert st["first_run"] and st["old_password"] and "local" not in st
            body = {"username": "me", "password": "a-long-password"}
            assert call(srv, "POST", "/auth/register", body, cookie="", host="localhost")[0] == 400   # "this machine"
            assert call(srv, "POST", "/auth/register", dict(body, code="guess"), cookie="")[0] == 400
            code1 = hub.setup_code()
            assert code1 == hub.setup_code() and len(code1) == 11  # stable until used
            code, r = call(srv, "POST", "/auth/register", dict(body, code=code1.lower().replace("-", " ")), cookie="")
            # typed loosely is fine
            assert code == 200 and r == {"user": "me", "admin": True}
            assert call(srv, "GET", "/auth/state", cookie="")[1]["first_run"] is False
            assert hub.setup_code() is None                                                       # used: gone
            assert call(srv, "POST", "/auth/register", dict(body, username="you", code=code1), cookie="")[0] == 400
        finally:
            srv.stop()
        hub2, srv2 = make_hub(tmp + "-2", setup_password=hash_password("old-web-password"))
        try:
            code, r = call(srv2, "POST", "/auth/register", dict(body, code="old-web-password"), cookie="")
            assert code == 200 and r["admin"]                                                     # the pre-0.4 password
        finally:
            srv2.stop()


def test_existing_data_moves_to_the_first_account():
    """A pre-0.4 install (config.json + state.db in the data folder) is kept and handed to the first account."""
    from heliograph.hub import default_factory
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = Config(os.path.join(tmp, "config.json"))
        c["common"]["poll_interval_minutes"] = 7
        c.save()
        s = State(os.path.join(tmp, "state.db"))
        s.save_link(1, "goodreads", remote_id="77")
        s.db.close()
        server = Config(os.path.join(tmp, "server.json"), env=False)
        hub = Hub(server, logging.getLogger("t.mig"), data_dir=tmp, heartbeat=None, factory=default_factory)
        hub.start(run_loops=False)
        assert not os.path.exists(os.path.join(tmp, "config.json")) and hub.runtime(OWNER) is not None
        assert os.path.exists(os.path.join(tmp, "backup-before-0.4", "state.db"))
        hub.register("clark", "clark-password", code=hub.setup_code())
        rt = hub.runtime("clark")
        assert rt.config["common"]["poll_interval_minutes"] == 7 and rt.state.link(1, "goodreads")["remote_id"] == "77"
        assert hub.runtime(OWNER) is None and not (hub.users_dir / OWNER).exists()
        hub2 = Hub(server, logging.getLogger("t.mig2"), data_dir=tmp, heartbeat=None, factory=default_factory)
        hub2.start(run_loops=False)                                  # restarting changes nothing
        assert hub2.runtime("clark").state.link(1, "goodreads")["remote_id"] == "77" and hub2.runtime(OWNER) is None
        for h in (hub, hub2):
            for r in h.runtimes.values():
                r.state.db.close()
                for hd in list(r.log.handlers):
                    hd.close()
                    r.log.removeHandler(hd)


def test_link_flow():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            eng.run_once()
            hc.lib[1].pages = 120
            eng.run_once()
            v = call(srv, "GET", "/api/book/1")[1]["services"]["goodreads"]
            assert v["state"] == "nomatch" and "no confident match" in v["error"]                # auto-link failed
            code, r = call(srv, "POST", "/api/book/1/goodreads/search", {"query": "dune"})
            assert code == 200 and r["results"][0]["url"] == "https://x/99" and r["results"][0]["raw"]["id"] == "99"
            assert r["results"][0]["cover"] == "https://covers.example/99.jpg"
            assert call(srv, "GET", "/api/book/1/cover")[1] == {"url": "https://covers.example/hc.jpg"}
            code, b = call(srv, "POST", "/api/book/1/goodreads/link", {"candidate": r["results"][0]["raw"]})
            v = b["services"]["goodreads"]
            assert v["state"] == "recorded" or v["state"] == "linked"
            assert v["remote_id"] == "99" and v["manual"] is True and v["error"] is None
            code, r = call(srv, "POST", "/api/book/1/goodreads/push")
            assert code == 200 and r["result"]["pushed"] >= 2                                    # status + progress
            assert ("status", "99", "reading") in p.calls and ("progress", "99", 120) in p.calls
            assert r["book"]["services"]["goodreads"]["state"] == "linked"
            # paste a URL; an audio edition you pick is linked as you picked it; a bad ref is refused
            picked = call(srv, "POST", "/api/book/1/goodreads/link", {"candidate": {"id": "audio", "title": "x"}})[1]
            assert picked["services"]["goodreads"]["remote_id"] == "audio"
            linked = call(srv, "POST", "/api/book/1/goodreads/link",
                          {"ref": "https://www.goodreads.com/book/show/555"})[1]
            assert linked["services"]["goodreads"]["remote_id"] == "555"
            assert call(srv, "POST", "/api/book/1/goodreads/link", {"ref": ""})[0] == 400
            # skip blocks pushes, unlink clears the link
            assert call(srv, "POST", "/api/book/1/goodreads/skip",
                        {"skip": True})[1]["services"]["goodreads"]["state"] == "skip"
            assert call(srv, "POST", "/api/book/1/goodreads/push")[0] == 400
            call(srv, "POST", "/api/book/1/goodreads/skip", {"skip": False})
            v = call(srv, "POST", "/api/book/1/goodreads/unlink")[1]["services"]["goodreads"]
            assert v["remote_id"] is None and v["manual"] is False
            assert (call(srv, "GET", "/api/book/12345")[0] == 404
                    and call(srv, "POST", "/api/book/1/nope/push")[0] == 404)
        finally:
            srv.stop()


def test_push_respects_sync_settings():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            hc.lib[3] = Book(3, "Wish", status="want")
            eng.run_once()
            cfg["common"]["sync_want_to_read"] = False
            call(srv, "POST", "/api/book/3/goodreads/link", {"ref": "7"})
            code, r = call(srv, "POST", "/api/book/3/goodreads/push")
            assert code == 400 and "aren't synced" in r["error"]
        finally:
            srv.stop()


def test_settings_roundtrip():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        cfg["hardcover"]["token"] = "TOPSECRET"
        cfg["fable"].update(email="a@b.c", password="pw", id_token="tok", refresh_token="r")
        try:
            code, s = call(srv, "GET", "/api/settings")
            raw = json.dumps(s)
            assert "TOPSECRET" not in raw and '"pw"' not in raw  # secrets never leave the server
            tok = [f for sec in s["sections"] if sec["section"] == "hardcover" for f in sec["fields"]][0]
            assert tok["set"] is True and "value" not in tok
            # icon links: a blank one shows the link the icon uses automatically (profile, else homepage)
            def home(st, sec):
                return next(f for x in st["sections"] if x["section"] == sec for f in x["fields"]
                            if f["key"] == "home_url")
            assert home(s, "goodreads") == {"key": "home_url", "label": "Dashboard icon link", "kind": "str",
                                            "locked": False,
                                            "value": "", "auto": "https://www.goodreads.com/"}
            assert home(s, "hardcover")["auto"] == "https://hardcover.app/"
            eng.state.set("profile_url:goodreads", "https://www.goodreads.com/user/show/5")
            assert home(call(srv, "GET", "/api/settings")[1],
                        "goodreads")["auto"] == "https://www.goodreads.com/user/show/5"
            cfg["goodreads"]["home_url"] = "https://www.goodreads.com/mine"
            # your own link: no auto
            assert "auto" not in home(call(srv, "GET", "/api/settings")[1], "goodreads")
            cfg["goodreads"]["home_url"] = ""
            code, r = call(srv, "POST", "/api/settings",
                           {"common": {"poll_interval_minutes": 2, "progress_mode": "percent"},
                                                           "hardcover": {"token": ""},
                            "goodreads": {"cookie_refresh_url": " http://r:5080 "}})
            assert code == 200 and r["saved"] == 3 and cfg["common"]["poll_interval_minutes"] == 2
            assert (cfg["hardcover"]["token"] == "TOPSECRET"
                    and cfg["goodreads"]["cookie_refresh_url"] == "http://r:5080")
            assert json.load(open(srv.cfg_path))["common"]["progress_mode"] == "percent"     # persisted
            call(srv, "POST", "/api/settings", {"fable": {"email": "new@b.c"}})
            assert cfg["fable"]["id_token"] == "" and cfg["fable"]["refresh_token"] == ""            # new login forced
            call(srv, "POST", "/api/settings", {"hardcover": {"token": "__clear__"}})
            assert cfg["hardcover"]["token"] == ""
            assert call(srv, "POST", "/api/settings", {"common": {"poll_interval_minutes": "abc"}})[0] == 400
            assert call(srv, "POST", "/api/settings", {"common": {"poll_interval_minutes": 0}})[0] == 400
            assert call(srv, "POST", "/api/settings", {"common": {"progress_mode": "weird"}})[0] == 400
            assert call(srv, "POST", "/api/settings", {"nope": {"x": 1}})[0] == 400
            # internal fields aren't editable
            assert call(srv, "POST", "/api/settings", {"fable": {"id_token": "x"}})[0] == 400
            os.environ["HELIOGRAPH__common__sync_ratings"] = "false"
            try:
                cfg2 = Config(srv.cfg_path)
                srv.handler.apis["alice"].cfg = cfg2
                code, r = call(srv, "POST", "/api/settings", {"common": {"sync_ratings": True}})
                assert r["saved"] == 0 and "environment" in r["notes"][0] and cfg2["common"]["sync_ratings"] is False
            finally:
                del os.environ["HELIOGRAPH__common__sync_ratings"]
            assert call(srv, "POST", "/api/test/goodreads")[1] == {"ok": True, "message": "Fake OK"}
        finally:
            srv.stop()


def test_wake_and_refresh():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            assert call(srv, "POST", "/api/refresh-library")[1]["books"] == 2 and eng.state.book_count() == 2
            assert call(srv, "POST", "/api/sync")[1]["ok"] and eng.wake.is_set()
            ev = threading.Event()
            t = threading.Thread(target=eng.loop, args=(ev,))
            t.start()
            time.sleep(1.5)
            ev.set()
            t.join(5)
            assert not t.is_alive() and eng.status["last_end"] > 0
        finally:
            srv.stop()


def test_old_database_is_upgraded():
    import sqlite3
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, "s.db")
        db = sqlite3.connect(path)
        db.executescript("""create table links(ub_id integer, service text, remote_id text, remote_pages integer,
            status text,
            pages integer, rating real, pushed_at real default 0, link_failed_at real default 0, primary key(ub_id,
            service));
            insert into links values(1,'goodreads','77',300,'reading',5,null,1.0,0);""")
        db.commit()
        db.close()
        s = State(path)
        link = s.link(1, "goodreads")
        assert link["remote_id"] == "77" and link["skip"] == 0 and link["error"] is None
        s.save_link(1, "goodreads", skip=1, error="x")
        assert s.link(1, "goodreads")["skip"] == 1


def test_push_all_and_import():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            eng.run_once()
            call(srv, "POST", "/api/book/1/goodreads/link", {"ref": "55"})
            code, r = call(srv, "POST", "/api/book/1/push-all")
            assert (code == 200 and r["results"][0]["service"] == "goodreads" and r["results"][0]["ok"]
                    and r["results"][0]["pushed"] >= 2)
            assert ("status", "55", "reading") in p.calls and ("progress", "55", 50) in p.calls
            call(srv, "POST", "/api/book/1/goodreads/skip", {"skip": True})
            r = call(srv, "POST", "/api/book/1/push-all")[1]["results"][0]
            assert r["ok"] is False and r.get("skipped") and "skip" in r["error"]
            call(srv, "POST", "/api/book/1/goodreads/skip", {"skip": False})

            # import: preview changes nothing, real import sends everything (links are found via the manual link /
            # find())
            p.find = lambda b, i=True, t=True: Match("R" + str(b.ub_id), 300)
            p.calls.clear()
            def wait():
                for _ in range(100):
                    j = call(srv, "GET", "/api/import")[1]
                    if not j["running"]:
                        return j
                    time.sleep(0.1)
                raise AssertionError("import never finished")
            assert call(srv, "POST", "/api/import",
                        {"services": ["goodreads"], "statuses": ["reading", "read"], "dry": True})[0] == 200
            j = wait()
            assert (j["dry"] and j["done"] == 2 and j["total"] == 2 and j["pushed"] >= 3 and p.calls == []
                    and "Preview finished" in j["message"])
            assert call(srv, "POST", "/api/import",
                        {"services": ["goodreads"], "statuses": ["read"], "skip_existing": True})[0] == 200
            j = wait()
            assert j["done"] == 1 and j["message"].startswith("Import finished") and j["skip_existing"] is True
            assert (("status", "R2", "read") in p.calls and ("rating", "R2", 4) in p.calls
                    and not any(c[1] == "R1" for c in p.calls))
            st = call(srv, "GET", "/api/status")[1]
            assert st["job"]["message"].startswith("Import finished") and st["secrets"]["encrypted"] is False
            # cancel + double start
            slow = p.set_status
            def slow_status(r, s_, b):
                time.sleep(0.4)
                slow(r, s_, b)
            p.set_status = slow_status
            assert (call(srv, "POST", "/api/import", {"statuses": ["reading", "read", "want"]})[0] == 200)
            assert call(srv, "POST", "/api/import", {})[0] == 400                     # already running
            call(srv, "POST", "/api/import/cancel")
            j = wait()
            assert j["message"].startswith("Cancelled") or j["done"] == j["total"]
        finally:
            srv.stop()


def test_icons():
    import heliograph.web as web
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        old = web.APP_DIR
        web.APP_DIR = type(old)(tmp)
        try:
            # icons are public (the sign-in page and the Home Screen need them before you sign in)
            os.makedirs(os.path.join(tmp, "icons"))
            open(os.path.join(tmp, "icons", "goodreads.svg"), "w").write("<svg/>")
            code, body = call(srv, "GET", "/icons/goodreads", cookie="")
            assert code == 200 and body == b"<svg/>"
            assert call(srv, "GET", "/icons/storygraph")[0] == 404
            # the app's own icon: built-in fallback until icons/heliograph.png exists, then that file (also served as
            # /favicon.ico)
            code, body = call(srv, "GET", "/favicon.ico", cookie="")
            assert code == 200 and b"<svg" in body
            open(os.path.join(tmp, "icons", "heliograph.png"), "wb").write(b"\x89PNG fake")
            code, body = call(srv, "GET", "/icons/heliograph")
            assert code == 200 and body.startswith(b"\x89PNG")
            assert (call(srv, "GET", "/favicon.ico")[1].startswith(b"\x89PNG")
                    and call(srv, "GET", "/icons/..%2Fc")[0] == 404)
            # Home Screen icons, without a session
            code, body = call(srv, "GET", "/apple-touch-icon.png", cookie="")
            assert code == 200 and body.startswith(b"\x89PNG")
            assert call(srv, "GET", "/apple-touch-icon-precomposed.png",
                        cookie="")[0] == 200 and call(srv, "GET", "/icon-512.png", cookie="")[0] == 200
            code, body = call(srv, "GET", "/manifest.webmanifest", cookie="")
            assert code == 200 and json.loads(body)["icons"][0]["src"] == "/apple-touch-icon.png"
            assert call(srv, "GET", "/api/status", cookie="")[0] == 401
            open(os.path.join(tmp, "icons", "evil.svg"), "w").write("<svg/>")     # only known service names are served
            assert call(srv, "GET", "/icons/evil")[0] == 404 and call(srv, "GET",
                                                                      "/icons/..%2Ficons%2Fgoodreads")[0] == 404
        finally:
            web.APP_DIR = old
            srv.stop()


def test_import_log_flagged_books_and_retry_failed():
    import heliograph.engine as E
    from pathlib import Path
    E.IMPORT_RETRY_DELAYS = E.IMPORT_AUTH_DELAYS = (0, 0)
    E.IMPORT_ROUND_WAIT = 0
    E.IMPORT_ROUNDS = 1
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        eng.import_dir = Path(tmp) / "imports"
        try:
            assert call(srv, "GET", "/api/import/log")[0] == 404                       # nothing yet
            assert call(srv, "POST", "/api/import/retry-failed")[0] == 400
            assert call(srv, "POST", "/api/import", {"dry": True})[0] == 200
            for _ in range(200):
                if not call(srv, "GET", "/api/import")[1]["running"]:
                    break
                time.sleep(0.05)
            j = call(srv, "GET", "/api/import")[1]
            assert (j["nomatch"] == 2 and {i["id"] for i in j["unmatched"]} == {1, 2} and j["log_available"]
                    and not j["can_retry"])
            code, txt = call(srv, "GET", "/api/import/log?fmt=txt")
            assert code == 200 and b"no confident match" in txt
            code, csvb = call(srv, "GET", "/api/import/log?fmt=csv")
            assert code == 200 and b"no match" in csvb
            # the preview flagged them in the Books tab, and the filter finds them
            assert call(srv, "GET", "/api/books?problems=nomatch")[1]["total"] == 2
            assert call(srv, "GET", "/api/books?problems=1")[1]["total"] == 2
            call(srv, "POST", "/api/book/1/goodreads/link",
                 {"candidate": {"id": "99", "title": "Dune", "authors": [], "pages": 400}})
            assert call(srv, "GET", "/api/books?problems=nomatch")[1]["total"] == 1
            assert call(srv, "GET", "/api/books?problems=skip")[1]["total"] == 0
            call(srv, "POST", "/api/book/2/goodreads/skip", {"skip": True})
            assert [b["id"] for b in call(srv, "GET", "/api/books?problems=skip")[1]["books"]] == [2]
            call(srv, "POST", "/api/book/2/goodreads/skip", {"skip": False})
            # linked by hand: drops off the list
            assert [i["id"] for i in call(srv, "GET", "/api/import")[1]["unmatched"]] == [2]
            # failures are listed and can be retried
            p.set_status = lambda *a: (_ for _ in ()).throw(RuntimeError("timed out"))
            assert call(srv, "POST", "/api/import", {})[0] == 200
            for _ in range(200):
                if not call(srv, "GET", "/api/import")[1]["running"]:
                    break
                time.sleep(0.05)
            j = call(srv, "GET", "/api/import")[1]
            assert (j["errors"] == 1 and j["can_retry"] and j["failed_items"][0]["id"] == 1
                    and "timed out" in j["failed_items"][0]["error"])
            p.set_status = lambda r, s, b: p.calls.append(("status", r, s))
            assert call(srv, "POST", "/api/import/retry-failed")[0] == 200
            for _ in range(200):
                if not call(srv, "GET", "/api/import")[1]["running"]:
                    break
                time.sleep(0.05)
            j = call(srv, "GET", "/api/import")[1]
            assert j["errors"] == 0 and ("status", "99", "reading") in p.calls
        finally:
            srv.stop()
            E.IMPORT_ROUNDS = 2


def test_bundled_fonts():
    """The pages' fonts ship with the package, and every font a page asks for is one Heliograph serves."""
    import re
    from pathlib import Path
    from heliograph.web import FONTS
    assert {"space-grotesk.woff2", "jetbrains-mono.woff2"} <= set(FONTS)
    assert all(b[:4] == b"wOF2" for b in FONTS.values())
    pkg = Path(__file__).resolve().parent.parent / "heliograph"
    for page in ("web_index.html", "web_login.html"):
        used = set(re.findall(r"url\(/fonts/([^)]+)\)", (pkg / page).read_text(encoding="utf-8")))
        assert used and used <= set(FONTS), (page, used)


def test_logo_choices():
    """Every logo the pages offer ships with an SVG and both home-screen PNGs, served without signing in."""
    import http.client
    import re
    from pathlib import Path
    from heliograph.web import LOGOS, LOGO_KEYS
    pkg = Path(__file__).resolve().parent.parent / "heliograph"
    page = (pkg / "web_index.html").read_text(encoding="utf-8")
    offered = set(re.findall(r"\['([a-z-]+)','[^']+'\]", page.split("const LOGOS=")[1].split(";")[0]))
    head = set(re.search(r"\^\(([a-z|-]+)\)\$", page).group(1).split("|"))
    login = set(re.search(r"\^\(([a-z|-]+)\)\$",
                          (pkg / "web_login.html").read_text(encoding="utf-8")).group(1).split("|"))
    assert (offered == head == login == set(LOGO_KEYS) and len(LOGO_KEYS) == 7
            and "classic" in LOGO_KEYS), (offered, head, login, LOGO_KEYS)
    from heliograph.web import DEFAULT_LOGO, FALLBACK_ICON, TOUCH_ICON, ICON_512
    assert DEFAULT_LOGO not in LOGO_KEYS and FALLBACK_ICON == LOGOS[f"{DEFAULT_LOGO}.svg"][0]      # Default is Flash
    assert TOUCH_ICON == LOGOS[f"{DEFAULT_LOGO}-180.png"][0] and ICON_512 == LOGOS[f"{DEFAULT_LOGO}-512.png"][0]
    for k in LOGO_KEYS:
        assert LOGOS[f"{k}.svg"][0].startswith(b"<svg") and b"script" not in LOGOS[f"{k}.svg"][0]
        for n in (180, 512):
            assert LOGOS[f"{k}-{n}.png"][0][:8] == b"\x89PNG\r\n\x1a\n"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            def get(path):
                c = http.client.HTTPConnection("127.0.0.1", srv.port)
                c.request("GET", path)
                r = c.getresponse()
                return r.status, r.getheader("Content-Type"), r.read()
            assert get("/logos/corona.svg")[:2] == (200, "image/svg+xml")
            assert get("/logos/page-180.png")[:2] == (200, "image/png")
            assert get("/logos/../web.py")[0] == 404 and get("/logos/nope.svg")[0] == 404
            st, _, body = get("/manifest.webmanifest?logo=beacon")
            assert st == 200 and json.loads(body)["icons"][0]["src"] == "/logos/beacon-180.png"
            assert json.loads(get("/manifest.webmanifest?logo=../x")[2])["icons"][0]["src"] == "/apple-touch-icon.png"
        finally:
            srv.stop()


def test_profile_pictures():
    """Upload, replace and remove a picture; only real images; yours, or anyone's for the admin."""
    import base64
    from heliograph.web import save_avatar, avatar_kind, AVATAR_MAX
    jpg = b"\xff\xd8\xff\xe0" + b"\0" * 200
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 200
    def url(b, t="image/jpeg"):
        return f"data:{t};base64," + base64.b64encode(b).decode()
    assert (avatar_kind(jpg), avatar_kind(png), avatar_kind(b"RIFF\0\0\0\0WEBPVP8 "),
            avatar_kind(b"<svg onload=x>")) == ("jpg", "png", "webp", None)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for bad, why in ((url(b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", "image/svg+xml"), "JPEG"),
                         ("data:image/jpeg;base64,!!!not base64", "couldn't be read"),
                         (url(b"\xff\xd8\xff" + b"\0" * (AVATAR_MAX + 1)), "too big")):
            try:
                save_avatar(tmp, bad)
                raise AssertionError("accepted " + why)
            except ValueError as e:
                assert why in str(e), e
        hub, srv = make_hub(tmp)
        try:
            alice = session_of(call(srv, "POST", "/auth/register",
                                    {"username": "alice", "password": "alice-password", "code": hub.setup_code()},
                                    cookie="", raw_resp=True)[1])
            code = call(srv, "POST", "/api/admin/invite", {}, cookie=alice)[1]["code"]
            bob = session_of(call(srv, "POST", "/auth/register",
                                  {"username": "bob", "password": "bob-password", "code": code}, cookie="",
                                  raw_resp=True)[1])
            assert call(srv, "GET", "/api/avatar/bob", cookie=bob)[0] == 404                        # none yet
            code, r = call(srv, "POST", "/api/account/avatar", {"image": url(jpg)}, cookie=bob)
            assert (code == 200 and r["avatar"] > 0
                    and call(srv, "GET", "/api/me", cookie=bob)[1]["avatar"] == r["avatar"])
            assert call(srv, "GET", "/api/avatar/bob", cookie=bob) == (200, jpg)
            # the admin sees everyone's
            assert call(srv, "GET", "/api/avatar/bob", cookie=alice) == (200, jpg)
            assert call(srv, "GET", "/api/avatar/alice", cookie=bob)[0] == 404                      # others don't
            assert call(srv, "GET", "/api/avatar/..%2Fbob", cookie=alice)[0] == 404                 # only account names
            assert call(srv, "GET", "/api/avatar/bob", cookie="")[0] == 401
            users = {u["name"]: u for u in call(srv, "GET", "/api/admin/users", cookie=alice)[1]["users"]}
            assert users["bob"]["avatar"] > 0 and users["alice"]["avatar"] == 0
            # replacing: one file left
            call(srv, "POST", "/api/account/avatar", {"image": url(png, "image/png")}, cookie=bob)
            assert sorted(f.name for f in (hub.users_dir / "bob").glob("avatar.*")) == ["avatar.png"]
            assert call(srv, "POST", "/api/account/avatar", {"image": url(b"GIF89a" + b"\0" * 50)},
                        cookie=bob)[0] == 400
            big = {"image": "A" * 800_000}
            # the request itself is capped
            assert call(srv, "POST", "/api/account/avatar", big, cookie=bob)[0] == 413
            # ...and other requests keep 64 KB
            assert call(srv, "POST", "/api/settings", {"x": "A" * 70_000}, cookie=bob)[0] == 413
            assert call(srv, "POST", "/api/account/avatar", {"remove": True}, cookie=bob) == (200, {"avatar": 0})
            assert (call(srv, "GET", "/api/avatar/bob", cookie=bob)[0] == 404
                    and not list((hub.users_dir / "bob").glob("avatar.*")))
            # the app icon is kept with the account: every device (and the Home Screen app) gets the same one
            assert call(srv, "POST", "/api/account/logo", {"logo": "corona"}, cookie=bob) == (200, {"logo": "corona"})
            assert call(srv, "GET", "/api/me", cookie=bob)[1]["logo"] == "corona"
            # each account its own
            assert call(srv, "GET", "/api/me", cookie=alice)[1]["logo"] == ""
            assert call(srv, "POST", "/api/account/logo", {"logo": "../evil"}, cookie=bob)[0] == 400
            assert call(srv, "POST", "/api/account/logo", {"logo": ""}, cookie=bob) == (200, {"logo": ""})
            assert call(srv, "GET", "/api/me", cookie=bob)[1]["logo"] == ""
            assert call(srv, "POST", "/api/account/logo", {"logo": "beacon"}, cookie="")[0] == 401
        finally:
            srv.stop()


def test_open_on_fable_redirects():
    """Fable's page address isn't built from its id: "open ↗" goes through Heliograph, which looks it up."""
    import http.client
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            p.key = "fable"
            uid = "6fda0618-2e33-4efe-bf6e-be8741304538"
            p.web_url = lambda rid: "https://fable.co/book/the-hope-of-elantris-wPSzpunzYm" if rid == uid else None
            def get(path):
                c = http.client.HTTPConnection("127.0.0.1", srv.port)
                c.request("GET", path,
                          headers={"Cookie": f"hg_session={srv.cookie}"} if getattr(srv, "cookie", "") else {})
                r = c.getresponse()
                r.read()
                return r.status, r.getheader("Location")
            assert get(f"/api/open/fable/{uid}") == (302, "https://fable.co/book/the-hope-of-elantris-wPSzpunzYm")
            assert get("/api/open/fable/00000000-0000-0000-0000-000000000000")[0] == 404     # Fable no longer has it
            assert get("/api/open/fable/not-a-uuid")[0] == 404 and get(f"/api/open/goodreads/{uid}")[0] == 404
            # Hardcover: a redirect for a click, or the address itself (phones put it on the link to open the app)
            eng.hardcover_url = lambda ub: "https://hardcover.app/books/x?edition=1"
            assert get("/api/book/1/hardcover") == (302, "https://hardcover.app/books/x?edition=1")
            c = http.client.HTTPConnection("127.0.0.1", srv.port)
            c.request("GET", "/api/book/1/hardcover?json=1",
                      headers={"Cookie": f"hg_session={srv.cookie}"} if getattr(srv, "cookie", "") else {})
            r = c.getresponse()
            assert r.status == 200 and json.loads(r.read()) == {"url": "https://hardcover.app/books/x?edition=1"}
        finally:
            srv.stop()


def test_bookorbit_cover_shapes_route():
    """Tools -> BookOrbit -> Cover shapes: checking lists the covers that are off, and only "apply": true changes
    them."""
    from test_covershape import Fake as Covers
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            assert call(srv, "GET", "/api/bookorbit/covers")[1] == {"running": False}
            code, r = call(srv, "POST", "/api/bookorbit/covers")                # BookOrbit isn't set up yet
            assert code >= 400 and "BookOrbit" in r["error"], (code, r)
            fake = Covers({1: {"ebook": (450, 680)}, 2: {"ebook": (450, 680)}, 3: {"ebook": (900, 900)}})
            eng.bookorbit, eng.cover_pause = (lambda: fake), 0

            def done():
                for _ in range(300):
                    j = call(srv, "GET", "/api/bookorbit/covers")[1]
                    if not j["running"]:
                        return j
                    time.sleep(0.02)
                raise AssertionError("the job never finished")

            assert call(srv, "POST", "/api/bookorbit/covers", {"ratio": "3:2"})[0] == 400      # landscape: refused
            assert call(srv, "POST", "/api/bookorbit/covers", {"apply": "yes"})[0] == 200      # not true: only a check
            j = done()
            assert [i["book_id"] for i in j["items"]] == [3] and not fake.uploads and j["changed"] == 0, j
            assert call(srv, "POST", "/api/bookorbit/covers", {"apply": True})[0] == 200
            j = done()
            assert (j["changed"] == 1 and fake.covers[3]["ebook"] == (900, 1360)
                    and j["items"][0]["result"] == "changed"), j
            assert call(srv, "GET", "/api/bookorbit/covers", cookie="")[0] in (401, 403)       # signed out: nothing
        finally:
            srv.stop()


def test_bookorbit_libraries_route():
    """Settings -> BookOrbit -> Your libraries: lists them, and saves which are synced."""
    from heliograph import bookorbit as bo
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        real = bo.BookOrbitClient

        class C(real):
            def _req(self, method, path, **kw):
                return [{"id": 2, "name": "Books", "bookCount": 9}, {"id": 5, "name": "Games", "bookCount": 3}]
        try:
            assert call(srv, "GET", "/api/bookorbit/libraries")[0] == 400                  # BookOrbit isn't set up
            eng.config["bookorbit"].update(url="http://bo", api_key="k")
            bo.BookOrbitClient = C
            code, r = call(srv, "GET", "/api/bookorbit/libraries")
            assert code == 200 and [(x["name"], x["on"]) for x in r["libraries"]] == [("Books", True), ("Games", True)]
            code, r = call(srv, "POST", "/api/bookorbit/libraries", {"libraries": [2]})
            assert code == 200 and [x["on"] for x in r["libraries"]] == [True, False], r
            assert eng.config["bookorbit"]["libraries_off"] == "5"
            assert call(srv, "POST", "/api/bookorbit/libraries", {"libraries": "2"})[0] == 400
            assert call(srv, "POST", "/api/bookorbit/libraries", {"libraries": ["x"]})[0] == 400
            assert call(srv, "GET", "/api/bookorbit/libraries", cookie="")[0] in (401, 403)
        finally:
            bo.BookOrbitClient = real
            srv.stop()


def test_new_library_tools_routes():
    """Backup and download, checkup, lists, pace, re-reads, and signing in to Hardcover."""
    from datetime import date
    from heliograph import hardcover_login
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        hc.user_id, hc.username = 7, "reader"
        ub = {"id": 2, "book_id": 20, "status_id": 3, "book": {"title": "Emma", "slug": "emma", "contributions": []},
              "user_book_reads": []}
        def q(query, v=None):
            if "user_books(" in query:
                return {"user_books": [ub] if v["after"] < 2 else []}
            return {"me": [{"lists": []}]} if "lists(" in query else {"reading_journals": []}
        hc._q = q
        hc.lists_with_books = lambda: [{"slug": "space", "name": "Space", "books": {20}}]
        p.supports_lists = True
        eng.refresh_library()
        assert call(srv, "GET", "/api/backup")[1]["last"] is None
        assert call(srv, "GET", "/api/backup/download")[0] == 404
        code, r = call(srv, "POST", "/api/backup", {})
        assert code == 200 and r["last"]["books"] == 1 and r["days"] == [date.today().isoformat()], r
        assert call(srv, "GET", "/api/backup/download")[1]["books"][0]["book"]["title"] == "Emma"
        code, head = call(srv, "GET", "/api/backup/download?fmt=csv", raw_resp=True)
        assert code == 200 and "attachment" in head["Content-Disposition"]
        assert head["Content-Type"].startswith("text/csv")
        assert call(srv, "GET", "/api/backup/download?day=../../x")[0] == 404
        assert call(srv, "GET", "/api/backup/download", cookie="")[0] == 401
        found = call(srv, "GET", "/api/checkup")[1]["found"]
        assert found[0]["kind"] == "nodate"
        call(srv, "POST", "/api/checkup/hide", {"key": found[0]["key"]})
        assert call(srv, "GET", "/api/checkup")[1]["found"] == []
        assert call(srv, "GET", "/api/lists")[1]["lists"][0]["on"] is False
        assert call(srv, "POST", "/api/lists", {"lists": ["space", "nope"]})[1]["lists"][0]["on"] is True
        assert cfg["common"]["lists"] == "space" and call(srv, "POST", "/api/lists", {"lists": "space"})[0] == 400
        assert call(srv, "GET", "/api/pace")[1] == {"pace": {}}
        eng.state.set_reads([Book(2, "Emma", reads=[{"id": 1, "started": None, "finished": "2021-02-03"}])])
        assert call(srv, "GET", "/api/book/2")[1]["reads"] == [{"started": None, "finished": "2021-02-03"}]
        # signing in: not offered without an app id; tokens never reach the page
        with mock.patch.object(hardcover_login, "CLIENT_ID", ""):
            assert call(srv, "GET", "/api/hardcover/sign-in")[1]["can"] is False
            assert call(srv, "POST", "/api/hardcover/sign-in/start", {})[0] >= 400
        cfg["hardcover"].update(client_id="app", access_token="hc_at_x", refresh_token="hc_rt_x")
        code, r = call(srv, "GET", "/api/hardcover/sign-in")
        assert r["can"] and r["signed_in"] and "hc_rt_x" not in json.dumps(r) and "hc_at_x" not in json.dumps(r)
        assert "hc_rt_x" not in json.dumps(call(srv, "GET", "/api/settings")[1])
        with mock.patch.object(hardcover_login, "_post", lambda *a: (200, {})):
            assert call(srv, "POST", "/api/hardcover/sign-in/sign-out", {})[1]["signed_in"] is False
        assert not cfg["hardcover"]["refresh_token"]
        srv.stop()


def test_page_scripts_parse():
    """A syntax error anywhere in a page's inline script stops all of it: the sign-in form then just reloads."""
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        assert not os.environ.get("CI"), "node is needed to check the page scripts"   # never skipped in CI
        print("skipped test_page_scripts_parse: node isn't installed")
        return
    pages = os.path.join(os.path.dirname(__file__), "..", "heliograph")
    for name in ("web_login.html", "web_index.html"):
        html = open(os.path.join(pages, name), encoding="utf-8").read()
        for i, js in enumerate(re.findall(r"<script[^>]*>(.*?)</script[^>]*>", html, re.S | re.I)):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(js)
            try:
                r = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
            finally:
                os.unlink(f.name)
            assert r.returncode == 0, f"{name} script {i + 1}: {r.stderr.strip()[-400:]}"


def test_share_card_downloads_a_picture():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            eng.run_once()
            code, hdrs = call(srv, "GET", "/api/book/2/share-card", raw_resp=True)
            assert code == 200 and hdrs["Content-Type"] == "image/png", (code, dict(hdrs))
            assert hdrs["Content-Disposition"] == 'attachment; filename="Emma-share.png"'
            code, png = call(srv, "GET", "/api/book/2/share-card")
            assert png[:8] == b"\x89PNG\r\n\x1a\n"
            assert call(srv, "GET", "/api/book/99/share-card")[0] == 404

            # a cover that breaks off mid-download (urllib3's own error, not a requests one) still gives a card
            class Broken:
                status_code = 200

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                raw = mock.Mock(**{"read.side_effect": urllib3.exceptions.ProtocolError("connection reset mid-cover")})
            with (mock.patch.object(eng, "book_cover", return_value="https://covers.example/emma.jpg"),
                  mock.patch("requests.get", return_value=Broken())):
                code, png = call(srv, "GET", "/api/book/2/share-card")
                assert code == 200 and png[:8] == b"\x89PNG\r\n\x1a\n", code
            assert call(srv, "GET", "/api/book/2/share-card", cookie="")[0] in (401, 403)
        finally:
            srv.stop()


def test_alerts_test_button_and_dashboard():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            from heliograph import alerts
            r = call(srv, "POST", "/api/test/alerts", {})[1]
            assert r["ok"] is False and "Nothing set up" in r["message"]
            code, r = call(srv, "POST", "/api/settings", {"alerts": {"ntfy_url": "https://ntfy.example/t0p1c",
                                                                     "after_minutes": 0}})
            assert code == 200, r
            with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="")) as post:
                r = call(srv, "POST", "/api/test/alerts", {})[1]
            assert r == {"ok": True, "message": "sent by ntfy"} and post.call_args[1]["json"]["topic"] == "t0p1c"
            sec = next(x for x in call(srv, "GET", "/api/settings")[1]["sections"] if x["section"] == "alerts")
            assert {f["key"]: f["kind"] for f in sec["fields"]}["webhook_url"] == "secret"
            alerts.note_auth(eng.state, "goodreads", "cookie expired")
            eng.bo_stuck = []
            with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="")):
                alerts.check(eng)
            st = call(srv, "GET", "/api/status")[1]
            assert [a["title"] for a in st["alerts"]] == ["Goodreads: login failing"]
            assert st["alert_channels"] == ["ntfy"]
            # the digest, on demand
            with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="")) as post:
                r = call(srv, "POST", "/api/test/digest", {})[1]
            assert r == {"ok": True, "message": "sent by ntfy"}, r
            assert post.call_args[1]["json"]["title"].startswith("Your week in books")
            # a working "Test login" clears it
            call(srv, "POST", "/api/test/goodreads", {})
            assert alerts.auth_failures(eng.state) == {}
        finally:
            srv.stop()


def test_reading_goal_route():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            hc.user_id = 7
            goals = [{"goal": 10, "progress": 4, "metric": "book", "start_date": "2026-01-01",
                      "end_date": "2026-12-31", "description": "2026 Reading Goal"}]
            hc._q = lambda q, v: {"goals": goals}
            eng.hc = lambda: hc
            g = call(srv, "GET", "/api/goal")[1]["goal"]
            assert g["title"] == "2026 Reading Goal" and g["goal"] == 10 and g["progress"] == 4 and g["pace"]
            assert "url" not in g                                 # no username known: no link
            hc.username = "a reader"
            g = call(srv, "GET", "/api/goal")[1]["goal"]
            assert g["url"] == "https://hardcover.app/@a%20reader/goals"
            goals.clear()
            assert call(srv, "GET", "/api/goal")[1] == {"goal": None}
        finally:
            srv.stop()


def test_series_routes():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            from test_series import MINE, ROWS
            hc.user_id = 7
            hc._q = lambda q, v: {"user_books": MINE} if "user_books" in q else {"series": ROWS}
            hc.add_want_to_read = mock.Mock(return_value=1)
            eng.hc = lambda: hc
            r = call(srv, "GET", "/api/series")[1]
            assert [x["title"] for x in r["next"]] == ["Carl Four"] and r["hidden"] == 0
            assert call(srv, "POST", "/api/series/want", {"book_id": 14})[1]["next"] == []
            hc.add_want_to_read.assert_called_once_with(14)
            assert call(srv, "POST", "/api/series/want", {"book_id": 999})[0] == 400
            assert call(srv, "POST", "/api/series/want", {})[0] == 400
            assert call(srv, "POST", "/api/series/hide", {"series_id": 2})[1]["hidden"] == 1
            assert call(srv, "POST", "/api/series/hide", {"series_id": 2, "hide": False})[1]["hidden"] == 0
            assert call(srv, "GET", "/api/series", cookie="")[0] in (401, 403)
        finally:
            srv.stop()


def test_stats_route():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            hc.user_id = 7
            hc._q = lambda q, v: {"user_book_reads": []}
            eng.hc = lambda: hc
            r = call(srv, "GET", "/api/stats?range=last-year")[1]
            assert r["books"] == 0 and r["label"] == str(time.localtime().tm_year - 1)
            assert call(srv, "GET", "/api/stats?from=2026-01-01&to=2026-02-01")[1]["end"] == "2026-02-01"
            assert call(srv, "GET", "/api/stats?range=forever")[0] == 400
            assert call(srv, "GET", "/api/stats?from=2026-03-01&to=2026-02-01")[0] == 400
        finally:
            srv.stop()


def test_page_remembers_its_address_for_email_links():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            call(srv, "GET", "/", cookie="", host="before-sign-in.example")          # signed out: not kept
            assert eng.state.get("app_url") is None
            call(srv, "GET", "/", headers={"Host": "books.example", "X-Forwarded-Proto": "https"})
            assert eng.state.get("app_url") == "https://books.example"
            call(srv, "GET", "/", host="bad host/<x>")                               # junk is never kept
            assert eng.state.get("app_url") == "https://books.example"
            call(srv, "GET", "/", host="192.168.1.5:8080")
            assert eng.state.get("app_url") == "http://192.168.1.5:8080"
        finally:
            srv.stop()


def test_app_tokens_and_the_app_routes():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            st, r = call(srv, "POST", "/api/apps", {"name": "  My   iPhone "})
            token = r["token"]
            assert st == 200 and token.startswith("hga_") and [a["name"] for a in r["apps"]] == ["My iPhone"]
            assert token not in open(os.path.join(tmp, "users.json")).read()        # only its hash is kept
            app = {"Authorization": f"Bearer {token}"}
            post = dict(app, **H)
            eng.state.upsert_book(Book(1, "Dune", authors=["Frank Herbert"], status="reading", pages=50,
                                       total_pages=400), time.time())
            # the token works on the API without a session...
            st, s = call(srv, "GET", "/api/app/summary", headers=app, cookie="")
            assert st == 200 and [b["title"] for b in s["reading"]] == ["Dune"] and s["reading"][0]["percent"] == 13
            assert {"needs", "services", "goal", "running"} <= set(s)
            # Currently reading: the one Hardcover changed last comes first, whatever its percent; a copy saved
            # without that time (not from Hardcover) keeps the one it had
            eng.state.upsert_book(Book(2, "Emma", status="reading", pages=10, total_pages=400,
                                       updated_at="2026-12-18T10:00:00Z"), time.time())
            eng.state.upsert_book(Book(3, "Ulysses", status="reading", pages=390, total_pages=400,
                                       updated_at="2026-12-17T10:00:00Z"), time.time())
            eng.state.upsert_book(Book(2, "Emma", status="reading", pages=12, total_pages=400), time.time())
            st, r = call(srv, "GET", "/api/books?status=reading&sort=recent")
            assert [b["title"] for b in r["books"]] == ["Emma", "Ulysses", "Dune"]
            eng.state.upsert_book(Book(4, "The Abyss", authors=["Zed Young"], status="read", rating=5,
                                       finished_on="2026-01-02"), time.time())
            order = {k: [b["title"] for b in call(srv, "GET", f"/api/books?sort={k}")[1]["books"]]
                     for k in ("title", "author", "finished", "rating", "progress", "added", "")}
            assert order["title"] == ["The Abyss", "Dune", "Emma", "Ulysses"]           # "The" doesn't count
            assert order["author"][:2] == ["Emma", "Ulysses"] and order["author"][-1] == "The Abyss"
            assert order["finished"][0] == "The Abyss" and order["rating"][0] == "The Abyss"
            assert order["progress"][0] == "Ulysses" and order["added"][0] == "The Abyss"
            assert order[""][-1] == "The Abyss"                                     # status first, as before
            assert [b["title"] for b in call(srv, "GET", "/api/app/summary", headers=app, cookie="")[1]["reading"]] == [
                "Emma", "Ulysses", "Dune"]
            # ...but never on your account, the admin pages or the tokens themselves
            for method, path in (("POST", "/api/account/password"), ("GET", "/api/admin/users"), ("GET", "/api/apps"),
                                 ("POST", "/api/apps"), ("POST", "/api/apps/revoke")):
                assert call(srv, method, path, headers=post if method == "POST" else app, cookie="")[0] == 403, path
            nope = {"Authorization": "Bearer hga_nope"}
            assert call(srv, "GET", "/api/app/summary", headers=nope, cookie="")[0] == 401
            assert call(srv, "GET", "/api/app/summary", headers={"Authorization": "Bearer " + srv.cookie},
                        cookie="")[0] == 401                                   # a session isn't an app token
            # the share sheet: a Hardcover link finds that book; text is searched; Want to Read adds it once
            hc.user_id = 7
            asked = []

            def q(query, v):
                asked.append(v)
                if "s" in v:
                    return {"books": [{"id": 9, "title": "Piranesi", "slug": v["s"], "release_year": 2020,
                                       "contributions": [{"contribution": None, "author": {"name": "S. Clarke"}}]}]}
                if "q" in v:
                    return {"search": {"results": {"hits": [{"document": {"id": "5", "title": "Emma",
                                                                         "author_names": ["Jane Austen"]}}]}}}
                return {"user_books": [{"book_id": 5}]}
            hc._q = q
            hc.add_want_to_read = mock.Mock()
            eng.hc = lambda: hc
            r = call(srv, "GET", "/api/app/search?q=" + quote("Look: https://hardcover.app/books/piranesi ok"),
                     headers=app, cookie="")[1]
            assert r["books"][0]["book_id"] == 9 and r["books"][0]["authors"] == ["S. Clarke"]
            assert not r["books"][0]["yours"] and asked[0] == {"s": "piranesi"}
            r = call(srv, "GET", "/api/app/search?q=emma", headers=app, cookie="")[1]
            assert r["books"][0]["title"] == "Emma" and r["books"][0]["yours"]
            assert call(srv, "POST", "/api/app/want", {"book_id": 5}, headers=post, cookie="")[1]["added"] is False
            assert call(srv, "POST", "/api/app/want", {"book_id": 9}, headers=post, cookie="")[1]["added"] is True
            hc.add_want_to_read.assert_called_once_with(9)
            assert call(srv, "POST", "/api/app/want", {"book_id": 9}, headers=post, cookie="")[1]["added"] is False
            assert call(srv, "POST", "/api/app/want", {}, headers=post, cookie="")[0] == 400
            # Account → Apps: it shows when it was used; disconnecting stops it at once
            apps = call(srv, "GET", "/api/apps")[1]["apps"]
            assert apps[0]["used"]
            call(srv, "POST", "/api/apps/revoke", {"id": apps[0]["id"]})
            assert call(srv, "GET", "/api/app/summary", headers=app, cookie="")[0] == 401
        finally:
            srv.stop()


def test_the_installed_app():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            # the worker is served without signing in, and the page says which page it is (what's kept depends on it)
            st, head = call(srv, "GET", "/sw.js", cookie="", raw_resp=True)
            assert st == 200 and head["Content-Type"].startswith("text/javascript")
            assert "worker-src 'self'" in head["Content-Security-Policy"]
            assert call(srv, "GET", "/", raw_resp=True)[1]["X-Heliograph-Page"] == "app"
            assert call(srv, "GET", "/", cookie="", raw_resp=True)[1]["X-Heliograph-Page"] == "sign-in"
            man = call(srv, "GET", "/manifest.webmanifest", cookie="", raw_resp=False)[1]
            man = man if isinstance(man, dict) else json.loads(man)
            assert man["id"] == "/" and man["shortcuts"][0]["url"] == "/?add=1"
            # notifications: the key to subscribe with, a device added, listed without its address, and removed
            assert call(srv, "GET", "/api/push", cookie="")[0] == 401
            r = call(srv, "GET", "/api/push")[1]
            assert len(r["key"]) == 87 and r["devices"] == []
            sub = {"endpoint": "https://push.example/secret", "keys": {"p256dh": r["key"], "auth": "A" * 22}}
            r = call(srv, "POST", "/api/push", {"subscription": sub, "name": "iPhone app"})[1]
            assert r["devices"][0]["name"] == "iPhone app" and "secret" not in json.dumps(r)
            assert "push" in call(srv, "GET", "/api/status")[1]["alert_channels"]
            with mock.patch("requests.post", return_value=mock.Mock(status_code=201, text="")) as post:
                assert call(srv, "POST", "/api/test/alerts")[1]["ok"] and post.call_count == 1
            # turned off and saved: the device and the ntfy settings stay, and nothing is sent, not even a test
            on = {"ntfy_url": "https://ntfy.example/t", "ntfy_token": "tk"}
            assert call(srv, "POST", "/api/settings", {"alerts": on})[0] == 200
            off = {"alerts": {"push_for": "off", "ntfy_for": "off"}}
            assert call(srv, "POST", "/api/settings", off)[1]["saved"] == 2
            with mock.patch("requests.post") as post:
                assert not call(srv, "POST", "/api/test/alerts")[1]["ok"] and not post.called
                assert "off" in call(srv, "POST", "/api/test/alerts_ntfy")[1]["message"] and not post.called
                assert "Not set up" in call(srv, "POST", "/api/test/alerts_email")[1]["message"]
            assert call(srv, "POST", "/api/settings", {"alerts": {"ntfy_for": "digest"}})[0] == 200
            ok = mock.Mock(status_code=200, text="", ok=True)
            with mock.patch("requests.post", return_value=ok) as post:         # one channel's own test: only that one
                assert call(srv, "POST", "/api/test/alerts_ntfy")[1] == {"ok": True, "message": "sent by ntfy"}
                assert post.call_count == 1
            assert call(srv, "POST", "/api/settings", {"alerts": {"ntfy_for": "off"}})[0] == 200
            assert call(srv, "GET", "/api/status")[1]["alert_channels"] == []
            assert cfg["alerts"]["ntfy_url"] == on["ntfy_url"] and cfg["alerts"]["ntfy_token"] == "tk"
            assert len(call(srv, "GET", "/api/push")[1]["devices"]) == 1
            assert call(srv, "POST", "/api/push", {"subscription": {"endpoint": "file:///x"}})[0] == 400
            assert call(srv, "POST", "/api/push/remove", {"endpoint": sub["endpoint"]})[1]["devices"] == []
        finally:
            srv.stop()


def test_similar_routes():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            from test_similar import BOOK, ROWS
            eng.state.upsert_book(Book(10, "Mine", book_id=1, status="read"), time.time())
            hc.user_id = 7
            hc._q = lambda q, v: ({"books_by_pk": BOOK} if "books_by_pk" in q else
                                  {"user_books": [{"book_id": 1}]} if "user_books" in q else {"books": ROWS})
            hc.add_want_to_read = mock.Mock(return_value=1)
            eng.hc = lambda: hc
            r = call(srv, "GET", "/api/book/10/similar")[1]
            assert [x["book_id"] for x in r["books"]] == [5, 4, 2]
            r = call(srv, "POST", "/api/book/10/similar/want", {"book_id": 4})[1]
            assert [x["book_id"] for x in r["books"]] == [5, 2]
            assert call(srv, "POST", "/api/book/10/similar/want", {"book_id": 3})[0] == 400
            assert call(srv, "POST", "/api/book/10/similar/want", {})[0] == 400
        finally:
            srv.stop()


def test_book_history_in_the_api():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            eng.run_once()
            eng.state.add_history(2, "goodreads", "status", "Read", 1000)
            h = call(srv, "GET", "/api/book/2")[1]["history"]
            assert h == [{"service": "goodreads", "label": "Goodreads", "at": 1000, "kind": "status",
                          "detail": "Read", "n": 1, "last_at": 1000}], h
        finally:
            srv.stop()


def test_year_in_books_routes():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            from heliograph import wrapped
            from test_wrapped import ROWS
            hc.user_id = 7
            hc._q = lambda q, v: {"user_book_reads": [r for r in ROWS if v["a"] <= r["finished_at"][:10] <= v["b"]]}
            eng.hc = lambda: hc
            offline = mock.patch("requests.get", side_effect=OSError("offline"))
            with mock.patch.object(wrapped, "season_year", return_value=2026), offline:
                assert call(srv, "GET", "/api/wrapped")[1] == {"offer": 2026, "saved": []}
                code, s = call(srv, "GET", "/api/wrapped/2026")
                assert code == 200 and s["books"] == 5 and s["busiest"]["month"] == "March"
                code, hdrs = call(srv, "GET", "/api/wrapped/2026/card", raw_resp=True)
                assert (code == 200 and hdrs["Content-Type"] == "image/png"
                        and "2026-in-books.png" in hdrs["Content-Disposition"])
                assert call(srv, "POST", "/api/wrapped/2026/seen")[1] == {"saved": [2026]}
                assert call(srv, "GET", "/api/wrapped")[1] == {"offer": None, "saved": [2026]}
                assert call(srv, "GET", "/api/wrapped/saved")[1] == {"saved": [2026]}
                assert call(srv, "GET", "/api/wrapped/1990")[0] == 400
                code, s = call(srv, "GET", "/api/wrapped/2026-03")                  # one month of it
                assert code == 200 and s["books"] == 2 and s["name"] == "March 2026"
                code, hdrs = call(srv, "GET", "/api/wrapped/2026-03/card", raw_resp=True)
                assert code == 200 and "march-2026-in-books.png" in hdrs["Content-Disposition"]
                assert call(srv, "GET", "/api/wrapped/2026-13")[0] == 400
                assert call(srv, "GET", "/api/wrapped/2026", cookie="")[0] in (401, 403)
        finally:
            srv.stop()


def test_home_suggestions_and_stars():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            from datetime import date
            assert call(srv, "GET", "/api/next-read")[1] == {"rounds": []}           # alice is reading Dune
            assert call(srv, "GET", "/api/unrated")[1]["books"] == []
            b = Book(2, "Emma", status="read", finished_on=date.today().isoformat(), cover="")
            hc.lib[2], hc.update_book = b, mock.Mock()
            eng.state.upsert_book(b, 0)
            assert [x["title"] for x in call(srv, "GET", "/api/unrated")[1]["books"]] == ["Emma"]
            for bad in ({}, {"rating": "x"}, {"rating": 9}):
                assert call(srv, "POST", "/api/book/2/rate", bad)[0] == 400, bad
            assert call(srv, "POST", "/api/book/99/rate", {"rating": 4})[0] == 404
            assert not hc.update_book.called
            assert call(srv, "POST", "/api/book/2/rate", {"rating": 4.5})[1] == {"id": 2, "rating": 4.5}
            assert hc.update_book.call_args[0][:2] == (2, {"rating": 4.5})
            b.rating = None
            eng.state.upsert_book(b, 0)
            assert call(srv, "POST", "/api/book/2/rate/hide", {})[1]["books"] == []
        finally:
            srv.stop()


def test_putting_something_back():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            import test_restore as tr
            from heliograph import backup
            fake = tr.HC([tr.book(1, "Dune", private_notes="Lent to Sam")])
            eng.hc = lambda: fake
            assert call(srv, "GET", "/api/backup/changes")[1] == {"running": False, "items": []}
            assert call(srv, "POST", "/api/backup/compare", {})[0] == 404                       # no copy yet
            backup.run(eng, "2026-12-10")
            fake.books[0].update(rating=None, private_notes=None)
            assert call(srv, "POST", "/api/backup/compare", {"day": "2026-12-10"})[0] == 200
            tr.wait(eng)
            j = call(srv, "GET", "/api/backup/changes")[1]
            assert [i["kind"] for i in j["items"]] == ["rating", "notes"] and j["day"] == "2026-12-10"
            for bad in ({}, {"keys": "x"}, {"keys": []}):
                assert call(srv, "POST", "/api/backup/put-back", bad)[0] == 400
            assert call(srv, "POST", "/api/backup/put-back", {"keys": [j["items"][0]["key"]]})[0] == 200
            tr.wait(eng)
            assert fake.writes == [("set", 1, {"rating": 4.5})]
            # an app key can't read what's in your backups, or put anything back
            key = call(srv, "POST", "/api/apps", {"name": "Shortcut"})[1]["token"]
            for method, path in (("GET", "/api/backup/changes"), ("POST", "/api/backup/put-back"),
                                 ("POST", "/api/backup/compare"), ("GET", "/api/backup/download")):
                import requests
                r = requests.request(method, f"http://127.0.0.1:{srv.port}{path}",
                                     json={} if method == "POST" else None,
                                     headers=dict(H, Authorization=f"Bearer {key}"), timeout=10)
                assert r.status_code == 403, (path, r.status_code)
        finally:
            srv.stop()


def test_bookorbit_books_for_want_to_read():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            import test_wantlist as tw
            fake = tw.HC({"night": (20, "Night Garden", "Ann Author"), "wrong": (90, "Desert", "Sam Writer")})
            books = [tw.bo(1, "Night Garden", slug="night"), tw.bo(2, "Harbour", slug="wrong")]
            eng.hc = lambda: fake
            eng.bookorbit = lambda: type("Client", (), {"books": lambda self: books})()
            eng.state.upsert_book(Book(1, "Dune", book_id=10, status="reading"), 0)
            v = call(srv, "GET", "/api/bookorbit/want")[1]
            assert v["at"] is None and v["on"] is False and fake.asked == 0              # looks only when asked to
            v = call(srv, "POST", "/api/bookorbit/want", {})[1]
            assert v["to_go"] == ["Night Garden"] and v["left"][0]["id"] == 90 and fake.added == []
            for bad in ({}, {"title": "Harbour", "id": "x"}):
                assert call(srv, "POST", "/api/bookorbit/want/same", bad)[0] == 400, bad
            assert call(srv, "POST", "/api/bookorbit/want/same", {"title": "Nope", "id": 90})[0] == 404
            v = call(srv, "POST", "/api/bookorbit/want/same", {"title": "Harbour", "id": 90})[1]
            assert v["to_go"] == ["Night Garden", "Harbour"] and v["left"] == [] and fake.added == []
        finally:
            srv.stop()


if __name__ == "__main__":
    for t in (test_alerts_test_button_and_dashboard, test_bookorbit_books_for_want_to_read,
              test_home_suggestions_and_stars, test_putting_something_back,
               test_book_history_in_the_api, test_reading_goal_route,
              test_series_routes, test_similar_routes, test_page_remembers_its_address_for_email_links,
              test_app_tokens_and_the_app_routes, test_the_installed_app,
              test_stats_route,
              test_year_in_books_routes, test_share_card_downloads_a_picture, test_push_all_and_import, test_icons,
              test_pages_security_and_status, test_accounts_invites_and_isolation,
              test_first_account_needs_the_setup_code, test_existing_data_moves_to_the_first_account,
              test_sharing_the_admins_cookie_refresher,
              test_link_flow, test_push_respects_sync_settings,
              test_settings_roundtrip, test_wake_and_refresh, test_old_database_is_upgraded,
              test_import_log_flagged_books_and_retry_failed, test_bundled_fonts, test_logo_choices,
              test_profile_pictures, test_open_on_fable_redirects, test_about_shows_versions,
              test_bookorbit_cover_shapes_route, test_bookorbit_libraries_route, test_page_scripts_parse,
              test_new_library_tools_routes):
        try:
            t()
        except Exception:
            print("FAILED", t.__name__)
            raise
    print("web tests passed")
