import json
import logging
import re
import sys
import os
import tempfile
import time
from unittest import mock
from urllib.parse import urlparse
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph import matching
from heliograph.config import Config
from heliograph.hardcover import Book, book_from_ub
from heliograph.state import State
from heliograph.providers import goodreads as gr, storygraph as sg, pagebound as pb, fable as fb
from heliograph.providers.base import AuthError, BotCheck, Match, ProviderError, mapped_page

LOG = logging.getLogger("t")


class Resp:
    def __init__(self, status=200, body="", headers=None, cookies=None, url="https://www.goodreads.com/"):
        self.status_code, self.headers, self.url = status, headers or {}, url
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.content = self.text.encode()
        self._c = cookies or {}
        self.history = []
        self.cookies = mock.Mock(get_dict=lambda: self._c, get=lambda k: self._c.get(k))
    def json(self):
        return json.loads(self.text)
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def cfg(tmp):
    c = Config(os.path.join(tmp, "c.json"))
    c["goodreads"]["request_delay_seconds"] = 0          # no real pacing against mocked HTTP
    return c


# ------------------------------------------------------------------ matching (ported scoring)
def test_matching():
    cands = [{"id": 1, "title": "The Hobbit, or There and Back Again", "authors": ["J.R.R. Tolkien"]},
             {"id": 2, "title": "The Hobbit", "authors": ["J. R. R. Tolkien"]},
             {"id": 3, "title": "The Hobbit", "authors": ["Someone Else"]}]
    assert matching.best_match("Hobbit", ["J.R.R. Tolkien"], cands)["id"] == 2          # leading "the" ignored
    assert matching.best_match("The Hobbit", ["Nobody Known"], cands) is None            # author must agree
    assert matching.best_match("The Hobbit", [], cands)["id"] in (2, 3)                  # no author -> near-exact title
    assert matching.best_match("Dune", ["Frank Herbert"], cands) is None
    assert matching.best_match("The Hobbit", ["T"], [{"title": "The Hobbitt", "authors": ["Unknown Author"]}]) is None
    assert matching.score("A & B", ["x"], "A and B", ["x"]) is not None
    # co-written book, service lists only the main author
    assert matching.score("White Sand Omnibus", ["Brandon Sanderson", "Rik Hoskin", "Isaac Stewart"],
                          "White Sand Omnibus", ["Brandon Sanderson"]) is not None
    assert matching.score("White Sand Omnibus", ["Brandon Sanderson", "Rik Hoskin"], "White Sand Omnibus",
                          ["Someone Else"]) is None
    # Hardcover's subtitle dropped by the service: matches, but ranks below a full-title match
    hob = [{"id": "slip", "title": "The Hobbit (Part 1 and 2) Slipcase", "authors": ["J.R.R. Tolkien"]},
           {"id": "plain", "title": "The Hobbit ", "authors": ["J.R.R. Tolkien"]},
           {"id": "gn", "title": "The Hobbit: or There and Back Again (Graphic Novel, Book 3)",
            "authors": ["Chuck Dixon"]}]
    assert matching.best_match("The Hobbit, or There and Back Again", ["J.R.R. Tolkien"], hob)["id"] == "plain"
    # slipcase isn't the book
    assert matching.best_match("The Hobbit, or There and Back Again", ["J.R.R. Tolkien"], hob[:1]) is None
    # never without an author
    assert matching.best_match("The Hobbit, or There and Back Again", [], hob[1:2]) is None
    # their subtitle is never dropped: a bare title can't grab one volume of a series
    vols = [{"id": 1, "title": "Vampire: The Masquerade — Winter’s Teeth, Vol. 1", "authors": ["Tim Seeley"]}]
    assert matching.best_match("Vampire", ["Tim Seeley"], vols) is None
    assert matching.score("Winter’s Teeth, Vol. 2", ["Tim Seeley"], "Winter's Teeth, Vol. 2",
                          ["Tim Seeley"]) is not None


def test_page_mapping():
    b = Book(1, "T", pages=50, total_pages=200)
    assert mapped_page(b, 300) == 75 and mapped_page(b, 200) == 50 and mapped_page(b, None) == 50
    assert mapped_page(Book(1, "T", pages=250, total_pages=200), 300) == 300             # clamped


# ------------------------------------------------------------------ goodreads
def test_goodreads_helpers():
    assert gr.quarter_stars(4.5) == 4.5 and gr.quarter_stars(4.4) == 4.25 and gr.quarter_stars(5) == 5
    assert gr.merge_cookies("a=1; b=2", {"b": "3", "c": "4"}) == "a=1; b=3; c=4"
    assert gr.merge_cookies("a=1; jwt_token=old", {"jwt_token": "new"}) == "a=1"       # never replayed
    html = '<a data-testid="book-item-title"><a href="/book/show/77-x">Dune &amp; Co</a></a>'
    html = ('<div data-testid="book-item-kca://book/amzn1.gr.book.v1.X">'
            '<img data-testid="responsive-image" srcSet="a 1x, b 2x" '
            'src="https://i.gr-assets.com/c/77.jpg"></div> ... data-testid="book-item-title"><a '
            'href="/book/show/77-x">Dune &amp; Co</a> '
            '... data-testid="name">Frank Herbert</span>')
    assert gr.parse_search_results(html) == [{"id": "77", "title": "Dune & Co", "authors": ["Frank Herbert"],
                                              "cover": "https://i.gr-assets.com/c/77.jpg"}]
    from heliograph.providers.base import clean_cover
    assert (clean_cover("//x/y.jpg") == "https://x/y.jpg" and clean_cover("http://x/y.jpg") is None
            and clean_cover("javascript:1") is None)
    assert clean_cover("/img/a.jpg", "https://s.example") == "https://s.example/img/a.jpg"
    page = ('<script>{"ROOT_QUERY":{"getBookByLegacyId({\\"legacyId\\":\\"77\\"})":{"__ref":"Book:1"}},'
            '"Book:1":{"details":{"numPages":412}}}</script>')
    assert gr.book_page_pages(page, "77") == 412


def test_goodreads_refresher_on_waf():
    """A challenge that waiting doesn't clear: three spaced-out retries, then the refresher as the last resort."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="old=1", cookie_refresh_url="http://host.docker.internal:5080/",
                              cookie_refresh_token="T")
        p = gr.Goodreads(c, LOG)
        seen, slept = [], []
        def fake(method, url, **kw):
            seen.append((method, url, kw["headers"].get("Cookie")))
            if urlparse(url).hostname == "host.docker.internal":
                assert kw["headers"]["X-Auth-Token"] == "T"
                return Resp(200, "new=2")
            if kw["headers"]["Cookie"].startswith("old"):
                return Resp(202, "", {"x-amzn-waf-action": "challenge"})
            return Resp(200, '<meta name="csrf-token" content="C">', url=url)
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep", side_effect=slept.append):
            p.search("dune")
        assert [m for m, u, ck in seen[:4]] == ["GET"] * 4 and all(ck == "old=1" for m, u, ck in seen[:4])
        # waited before each retry; gap doubling
        assert slept[0:6:2] == [10, 30, 60] and [round(s) for s in slept[1:7:2]] == [2, 4, 8]
        assert (seen[4][:2] == ("POST", "http://host.docker.internal:5080/refresh")
                and c["goodreads"]["cookie"] == "new=2")
        assert seen[5][2] == "new=2"


def test_goodreads_waf_challenge_waits_and_retries_the_same_request():
    """Goodreads' bot check challenges single requests: wait, send the same request again (query and form data
    included), no refresher; space requests out for a while, then ease back."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1", cookie_refresh_url="http://r:5080")
        p = gr.Goodreads(c, LOG)
        seen, slept, n = [], [], {"x": 0}
        def fake(method, url, **kw):
            seen.append((method, urlparse(url).hostname, kw.get("params"), kw.get("data")))
            n["x"] += 1
            if n["x"] in (1, 3):
                return Resp(202, "", {"x-amzn-waf-action": "challenge"})
            return Resp(200, "<html></html>", url=url)
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep", side_effect=slept.append):
            p.search("dune")
            assert seen[0] == seen[1] == ("GET", "www.goodreads.com", {"q": "dune"}, None)
            p._req("POST", gr.BASE + "/shelf/add_to_shelf", data={"book_id": "7"})
            assert seen[2] == seen[3] == ("POST", "www.goodreads.com", None, {"book_id": "7"})
            assert not any(h == "r" for m, h, q, d in seen)                       # the refresher wasn't needed
            assert 10 in slept and p._gap == 4.0                                   # doubled twice: 2 s, then 4 s
            for _ in range(gr.PACE_EASE_AFTER):
                p._req("GET", gr.BASE + "/review/list")
            assert p._gap == 3.0                                                    # easing back
        try:
            p._check_cooldown()
        except AuthError:
            assert False, "a cleared challenge mustn't pause Goodreads"


def test_goodreads_keeps_its_form_token():
    """My Books (the page Goodreads' bot check blocks most) is opened once a session, not before every change."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="_session_id2=s1; at-main=x", request_delay_seconds=0)
        st = {"token": "T1", "seen": [], "blocked": False, "out": False}
        def fake(method, url, **kw):
            path = urlparse(url).path
            st["seen"].append((method, path))
            if path == "/review/list":
                if st["blocked"]:
                    return Resp(202, "", {"x-amzn-waf-action": "challenge"})
                return Resp(302, "", {"location": "/review/list/55"}) if not st["out"] else Resp(
                    302, "", {"location": "/user/sign_in"})
            if path == "/review/list/55":
                return Resp(200, f'<meta name="csrf-token" content="{st["token"]}">', url=url)
            if method == "POST":
                return Resp(200 if kw["headers"]["X-CSRF-Token"] == st["token"] and not st["out"] else 403, "{}")
            raise AssertionError(url)
        def run(f):
            st["seen"].clear()
            with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"):
                out = f()
            return out, list(st["seen"])
        opened = [("GET", "/review/list"), ("GET", "/review/list/55")]
        rate = [("POST", "/review/rate/7")]
        p = gr.Goodreads(c, LOG)
        assert run(lambda: p.set_rating("7", 4, None))[1] == opened + rate
        with mock.patch("time.monotonic", return_value=time.monotonic() + 30 * 86400):
            assert run(lambda: p.set_rating("7", 5, None))[1] == rate                # weeks later, no My Books
        c2 = Config(c.path)
        p = gr.Goodreads(c2, LOG)                                                     # nor after a restart
        st["blocked"] = True                                                          # so a block there stops nothing
        assert run(lambda: p.set_rating("7", 3, None))[1] == rate
        assert run(p.profile_url) == (gr.BASE + "/user/show/55", [])
        st.update(blocked=False, token="T2")                 # refused: a new token, one retry
        assert run(lambda: p.set_rating("7", 4, None))[1] == rate + opened + rate
        assert run(lambda: p.set_rating("7", 5, None))[1] == rate
        c2["goodreads"]["cookie"] = "_session_id2=s2; at-main=y" # another login: never its old token
        assert run(lambda: p.set_rating("7", 4, None))[1] == opened + rate
        st["out"] = True                                                              # signed out: said so, as before
        try:
            run(lambda: p.set_rating("7", 4, None))
            assert False, "a signed-out session must raise"
        except AuthError as e:
            assert "signed out" in str(e)


def test_goodreads_reads_a_books_shelves_from_its_editor():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1", request_delay_seconds=0)
        p = gr.Goodreads(c, LOG)
        st = {"flight": ""}
        def fake(method, url, **kw):
            assert urlparse(url).path == "/review/edit/7", url
            return Resp(200, "<script>self.__next_f.push(%s)</script>" % json.dumps([1, st["flight"]]), url=url)
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"):
            st["flight"] = ('0:{"viewerShelving":{"taggings":[{"tag":{"name":"Favorites"}},{"tag":{"name":"tbr"}}]},'
                            '"initialTaggings":["$2a:props:taggings:0","$2a:props:taggings:1"]}')
            assert p._on_shelf("favorites", "7") and p._on_shelf("tbr", "7") and not p._on_shelf("cosy", "7")
            st["flight"] = '0:{"viewerShelving":{"taggings":[]}}'
            assert not p._on_shelf("favorites", "7")
            st["flight"] = '0:{"viewerShelving":null}'
            assert not p._on_shelf("favorites", "7")
            p._listed_on_shelf = lambda shelf, rid: "asked My Books"
            for odd in ("0:{}", '0:{"taggings":["$2a:ref"]}'):
                st["flight"] = odd
                assert p._on_shelf("favorites", "7") == "asked My Books", odd


def test_goodreads_blocked_my_books_stops_nothing_else():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1", request_delay_seconds=0)
        p = gr.Goodreads(c, LOG)
        seen, slept, blocked = [], [], {"/review/list"}
        def fake(method, url, **kw):
            path = urlparse(url).path
            seen.append(path)
            return Resp(202, "", {"x-amzn-waf-action": "challenge"}) if path in blocked else Resp(200, "ok", url=url)
        def refused(path):
            try:
                p._req("GET", gr.BASE + path)
            except BotCheck:
                return True
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep", side_effect=slept.append):
            assert refused("/review/list") and seen == ["/review/list"] and 10 not in slept    # no use waiting there
            assert refused("/review/list/55") and len(seen) == 1                               # that page is left alone
            assert p._req("GET", gr.BASE + "/book/show/7").status_code == 200                  # the others aren't
            p.end_pause()
            blocked.add("/book/show/7")
            assert refused("/book/show/7") and refused("/review/edit/7")     # any other page blocked: all of it waits
            assert "/review/edit/7" not in seen


def test_goodreads_blocked_search_stops_only_books_that_need_it():
    from heliograph.providers.base import TryLater
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1; aws-waf-token=old", request_delay_seconds=0,
                              cookie_refresh_url="http://r:5080")
        p = gr.Goodreads(c, LOG)
        now, seen, live = [1000.0], [], {"cookie": "a=1; aws-waf-token=old"}
        def fake(method, url, **kw):
            if urlparse(url).hostname == "r":
                return Resp(200, live["cookie"])
            seen.append(urlparse(url).path)
            if seen[-1] == "/search" and "aws-waf-token=new" not in kw["headers"]["Cookie"]:
                return Resp(202, "", {"x-amzn-waf-action": "challenge"})
            return Resp(200, "ok", url=url)
        def search():
            seen.clear()
            try:
                return p.search("dune")
            except TryLater:
                return "later"
        with (mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"),
              mock.patch("time.monotonic", side_effect=lambda: now[0])):
            assert search() == "later" and set(seen) == {"/search"} and not p.resting()
            assert search() == "later" and seen == []                  # the search page is left alone for a while
            assert p._req("GET", gr.BASE + "/book/show/7.xml").status_code == 200      # the rest of Goodreads isn't
            now[0] += gr.PAUSE_LOOK + 1
            live["cookie"] = "a=1; aws-waf-token=new"
            assert search() == [] and seen == ["/search"]              # a new cookie ends it
            live["cookie"] = c["goodreads"]["cookie"] = "a=1; aws-waf-token=old"
            for hours in (0.25, 1, 4):                                 # still blocked after each, longer, pause
                assert search() == "later", hours
                now[0] += hours * 3600 + 1
            try:
                p.search("dune")
                assert False
            except BotCheck:                                           # for hours now: you're told, like before
                pass


def test_goodreads_refresher_accounts():
    """Multi-account cookie refresher: /accounts/<id>/cookie|refresh|health, one shared token."""
    assert (gr.account_url("http://r:5080/", "") == "http://r:5080"
            and gr.account_url("http://r:5080", "default") == "http://r:5080")
    assert (gr.account_url("http://r:5080", "Sam") == "http://r:5080/accounts/sam")
    # URL already says which
    assert gr.account_url("http://r:5080/accounts/sam/", "other") == "http://r:5080/accounts/sam"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="", cookie_refresh_url="http://r:5080", cookie_refresh_token="T",
                              cookie_refresh_account="sam")
        p = gr.Goodreads(c, LOG)
        seen = []
        def fake(method, url, **kw):
            seen.append((method, url, kw["headers"].get("X-Auth-Token")))
            return (Resp(200, "sam=1") if url.endswith("/cookie") or url.endswith("/refresh")
                    else Resp(200, "csrf-token", url=url))
        with mock.patch("requests.request", side_effect=fake):
            p.check_auth()
        assert seen[0] == ("GET", "http://r:5080/accounts/sam/cookie", "T") and c["goodreads"]["cookie"] == "sam=1"
        # the admin's refresher, shared: the account the admin assigned, the admin's token
        c["goodreads"].update(cookie="", cookie_refresh_url="", cookie_refresh_token="", cookie_refresh_account="")
        p = gr.Goodreads(c, LOG)
        seen.clear()
        p.shared_refresher = lambda: {"url": "http://admin-r:5080", "token": "ADMIN", "account": "bob"}
        with mock.patch("requests.request", side_effect=fake):
            p.check_auth()
        assert seen[0] == ("GET", "http://admin-r:5080/accounts/bob/cookie", "ADMIN")
        c["goodreads"]["cookie"] = ""
        p = gr.Goodreads(c, LOG)
        seen.clear()
        p.shared_refresher = lambda: {"error": "ask the admin to assign you an account"}
        with mock.patch("requests.request", side_effect=fake):
            try:
                p.check_auth()
                assert False
            except AuthError:
                pass
        assert seen == []                                                         # nothing asked for
        assert p.refresher_endpoint()[2] == "ask the admin to assign you an account"
        # health line for the Test button, and hints for the refresher's errors
        p.shared_refresher = lambda: {"url": "http://admin-r:5080", "token": "ADMIN", "account": "bob"}
        with mock.patch("requests.get", return_value=Resp(200, {"account": "bob", "logged_in": False})):
            assert ("NOT logged in" in p.refresher_status() and "[ShelfSync: bob]" in p.refresher_status()
                    and "shared" in p.refresher_status())
        with mock.patch("requests.get", return_value=Resp(200, {"account": "bob", "logged_in": True})):
            assert p.refresher_status() == "refresher account 'bob' logged in (shared by the admin)"
        assert ("several accounts" in gr.refresher_hint(Resp(400, "specify an account"))
                and "unknown refresher account" in gr.refresher_hint(Resp(404, "unknown account 'x'")))


def test_profile_links():
    """Dashboard icons open your profile: worked out from each service's session, only ever into its own site."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        c["storygraph"].update(enabled=True, session_cookie="S")
        c["fable"].update(id_token="I", refresh_token="R", token_expires_at=time.time() + 3000, user_id="U")
        c["pagebound"].update(id_token="I", refresh_token="R", api_token="A", token_expires_at=time.time() + 3000,
                              user_id="234")
        g = gr.Goodreads(c, LOG)
        with mock.patch("requests.request",
                        side_effect=[Resp(302, "", {"location": "/review/list/157306489-sam"}, url="x"),
                                                         Resp(200, "csrf-token", url="x")]):
            assert g.profile_url() == "https://www.goodreads.com/user/show/157306489"
        html = '<a href="/profile/edit/sam">Edit</a><a href="/profile/sam">Profile</a>'
        with mock.patch("requests.request", return_value=Resp(200, html, url=sg.BASE + "/")):
            assert sg.StoryGraph(c, LOG).profile_url() == "https://app.thestorygraph.com/profile/sam"
        with mock.patch("requests.request",
                        return_value=Resp(200, {"id": "U", "url": "https://fable.co/fabler/sam-123"})):
            assert fb.Fable(c, LOG).profile_url() == "https://fable.co/fabler/sam-123"
        with mock.patch("requests.request", return_value=Resp(200, {"id": 234, "username": "sam b"})):
            assert pb.Pagebound(c, LOG).profile_url() == "https://pagebound.co/users/sam%20b"
        from heliograph.providers import librarything as lt
        c["librarything"].update(username="", session_cookie="cookie_userid=samlt; cookie_usernum=1")
        assert lt.LibraryThing(c, LOG).profile_url() == "https://www.librarything.com/profile/samlt"
        # only links into the service's own site; your own link always wins
        assert (g.is_own_url("https://www.goodreads.com/user/show/1")
                and not g.is_own_url("https://evil.example/goodreads.com"))
        assert not g.is_own_url("http://www.goodreads.com/x") and not g.is_own_url("https://notgoodreads.com/x")
        st = {}
        g.state = mock.Mock(get=lambda k, d=None: st.get(k, d))
        assert g.home_url() == "https://www.goodreads.com/"
        st["profile_url:goodreads"] = "https://www.goodreads.com/user/show/1"
        assert g.home_url().endswith("/user/show/1")
        st["profile_url:goodreads"] = "https://evil.example/"
        assert g.home_url() == "https://www.goodreads.com/"
        c["goodreads"]["home_url"] = "https://www.goodreads.com/review/list/1"
        assert g.home_url().endswith("/review/list/1")


def test_goodreads_cools_down_after_uncleared_waf():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="old=1", cookie_refresh_url="http://r:5080")
        p = gr.Goodreads(c, LOG)
        seen = []
        def fake(method, url, **kw):
            seen.append(url)
            return Resp(503, "") if urlparse(url).hostname == "r" else Resp(202, "", {"x-amzn-waf-action": "challenge"})
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"):
            try:
                p.check_auth()
                assert False
            except AuthError:
                pass
            n = len(seen)
            try:
                p.check_auth()
                assert False
            except AuthError as e:
                assert "pausing after a WAF challenge" in str(e)
        assert len(seen) == n                                 # nothing sent to Goodreads while cooling down


def test_goodreads_pauses_longer_and_ends_early():
    """Still blocked after a pause: the next is longer. A new bot-check cookie or Test login ends it at once."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1; aws-waf-token=old", cookie_refresh_url="http://r:5080")
        p = gr.Goodreads(c, LOG)
        now, asked, live = [1000.0], [], {"cookie": "a=1; aws-waf-token=old"}

        def fake(method, url, **kw):
            if urlparse(url).hostname == "r":
                return Resp(200, live["cookie"])
            asked.append(urlparse(url).path)
            if "/review/list" in url and "aws-waf-token=new" not in kw["headers"]["Cookie"]:
                return Resp(202, "", {"x-amzn-waf-action": "challenge"})
            return Resp(200, '<meta name="csrf-token" content="C">', url=url)

        def blocked():
            asked.clear()
            try:
                p.check_auth()
            except BotCheck as e:
                assert "My Books" in e.todo
                return len(asked), round((p._cooldown_until - now[0]) / 60)
            assert False, "should be blocked"
        with (mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"),
              mock.patch("time.monotonic", side_effect=lambda: now[0])):
            assert blocked() == (1, 15)                       # waiting a minute or two never clears My Books
            now[0] += 15 * 60 + 1
            p.search("dune")                                  # another page gets through: My Books is still blocked
            assert blocked() == (1, 60)                       # one request, no waits, and a longer pause
            now[0] += 120
            assert blocked() == (0, 58)                       # nothing sent during the pause
            p.try_now()
            assert blocked() == (1, 60)                       # Test login: tries at once, the pause gets no longer
            now[0] += 3601
            assert blocked() == (1, 240)
            now[0] += 240 * 60 + 1
            assert blocked() == (1, 240)                      # and never longer than that
            live["cookie"] = "a=1; aws-waf-token=new"         # you opened My Books in the refresher's browser
            now[0] += 61
            assert "OK" in p.check_auth() and p._blocked is None


def test_goodreads_pacing_and_reuse():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1", request_delay_seconds=3)
        p = gr.Goodreads(c, LOG)
        urls, slept = [], []
        def fake(method, url, **kw):
            urls.append((method, url))
            if "/book/show/" in url:
                return Resp(200, '<script>{"getBookByLegacyId": 1}</script>', url=url)
            return Resp(200, '<meta name="csrf-token" content="C">', url=url)
        b = Book(1, "T", pages=40, total_pages=100)
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep", side_effect=slept.append):
            p._pages("77")
            p._book_page("77")  # second fetch of the same book page is reused
            p.set_status("77", "reading", b)
            p.set_progress("77", b, True, 200)
        # the unchallenged address
        assert [u for m, u in urls if "/book/show/77" in u] == [gr.BASE + "/book/show/77.xml"]
        # one CSRF fetch (My Books) for both writes
        assert sum(1 for m, u in urls if u == gr.BASE + "/review/list") == 1
        assert not any(u == gr.BASE + "/" for m, u in urls)                 # never the bot-checked homepage
        assert len(slept) == len(urls) - 1 and all(2.9 < s <= 3 for s in slept)   # steady gap between requests


def test_goodreads_book_page_falls_back_when_xml_stops_working():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        p = gr.Goodreads(c, LOG)
        urls = []
        page = '<script>{"getBookByLegacyId": 1}</script>'
        def fake(method, url, **kw):
            urls.append(urlparse(url).path)
            if url.endswith(".xml"):
                return Resp(202, "", {"x-amzn-waf-action": "challenge"})          # say Goodreads closes it
            return Resp(200, page, url=url)
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"):
            for i in range(5, 9):
                assert p._book_page(str(i)).text == page
        assert urls == ["/book/show/5.xml", "/book/show/5", "/book/show/6.xml", "/book/show/6",   # one challenge
                        "/book/show/7.xml", "/book/show/7", "/book/show/8"]     # isn't the end; three running are
        with mock.patch("requests.request", return_value=Resp(404, "")), mock.patch("time.sleep"):
            p2 = gr.Goodreads(c, LOG)
            p2._book_page("9")
        assert p2._xml_pages                                                   # a missing book isn't a reason to stop
        with mock.patch("requests.request", return_value=Resp(200, "<html>odd</html>")), mock.patch("time.sleep"):
            p2._book_page("10")
        assert p2._xml_pages                                                   # nor a page neither address shows


def test_goodreads_searches_through_autocomplete():
    """Autocomplete for a book's first search and for ISBNs (an ISBN hit only if the page shows that ISBN); the search
    page when autocomplete has nothing or gives another edition."""
    assert gr.isbn_forms("0-8125-5070-6") == {"0812550706", "9780812550702"} == gr.isbn_forms("9780812550702")
    assert gr.isbn_forms("") == set() and "080442957X" in gr.isbn_forms("9780804429573")
    ac = [{"bookId": 375802, "title": "Ender's Game (Ender's Saga, #1)", "author": {"name": "Orson Scott Card"},
           "imageUrl": "https://i.gr-assets.com/x.jpg", "numPages": 324}]
    assert gr.autocomplete_results(ac) == [{"id": "375802", "title": "Ender's Game (Ender's Saga, #1)",
                                            "authors": ["Orson Scott Card"], "cover": "https://i.gr-assets.com/x.jpg",
                                            "pages": 324}]
    assert gr.autocomplete_results({"error": 1}) == [] and gr.autocomplete_results([{"title": "no id"}]) == []
    def page(bid, isbn13):
        cache = {"ROOT_QUERY": {'getBookByLegacyId({"legacyId":"%s"})' % bid: {"__ref": "Book:1"}},
                 "Book:1": {"details": {"isbn13": isbn13, "format": "Paperback", "language": {"name": "English"},
                                        "numPages": 324}}}
        return "<script>%s</script>" % json.dumps(cache)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        p = gr.Goodreads(c, LOG)
        paths = []
        shown = {"375802": "9780812550702"}
        def fake(method, url, **kw):
            u = urlparse(url)
            paths.append(u.path)
            if u.path == "/book/auto_complete":
                assert kw["params"]["format"] == "json" and kw["headers"]["X-Requested-With"] == "XMLHttpRequest"
                return Resp(200, ac if kw["params"]["q"] != "nothing" else [], url=url)
            if u.path.startswith("/book/show/"):
                bid = u.path.split("/")[-1].split(".")[0]
                return Resp(200, page(bid, shown.get(bid, "9780000000002")), url=url)
            if u.path == "/search":
                return Resp(200, "", url="https://www.goodreads.com/book/show/999")
            return Resp(404, "", url=url)
        with mock.patch("requests.request", side_effect=fake), mock.patch("time.sleep"):
            assert p.lookup_isbn("0812550706").id == "375802"
            assert paths == ["/book/auto_complete", "/book/show/375802.xml"]           # the page fetched once
            assert p.search_book("Ender's Game", ["Orson Scott Card"])[0]["pages"] == 324 and "/search" not in paths
            # autocomplete's edition isn't that ISBN
            shown["375802"] = "9781111111113"
            paths.clear()
            p.lookup_isbn("0812550706")
            assert "/search" in paths
            paths.clear()
            p.search_book("nothing", [])
            assert paths == ["/book/auto_complete", "/search"]


def test_goodreads_bootstraps_empty_cookie_from_refresher():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="", cookie_refresh_url="http://r:5080")
        p = gr.Goodreads(c, LOG)
        seen = []
        def fake(method, url, **kw):
            seen.append((method, url))
            return Resp(200, "boot=1") if urlparse(url).hostname == "r" else Resp(200, 'csrf-token', url=url)
        with mock.patch("requests.request", side_effect=fake):
            p.check_auth()
        assert seen[0] == ("GET", "http://r:5080/cookie") and c["goodreads"]["cookie"] == "boot=1"


def test_goodreads_auth_failure_without_refresher():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        p = gr.Goodreads(c, LOG)
        with mock.patch("requests.request",
                        return_value=Resp(302, "", {"location": "https://www.goodreads.com/user/sign_in"})):
            try:
                p.check_auth()
                assert False
            except AuthError as e:
                assert "no Cookie Auto-Refresh URL" in str(e)


def test_goodreads_writes_and_headers():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        p = gr.Goodreads(c, LOG)
        calls = []
        def fake(method, url, **kw):
            calls.append((method, url, kw.get("data"), kw.get("params"), kw["headers"]))
            return Resp(200, '<meta name="csrf-token" content="C">', url=url)
        b = Book(1, "T", pages=40, total_pages=100)
        with mock.patch("requests.request", side_effect=fake), mock.patch.object(p, "set_date_finished") as dated:
            p.set_status("77", "reading", b)
            p.set_progress("77", b, True, 200)
            p.set_progress("77", b, False, 200)
            p.set_rating("77", 4.4, b)
            p.set_status("77", "read", b)
            assert dated.call_count == 0                     # no finish date in Hardcover: none invented
            b.finished_on = "2026-02-03"
            p.set_status("77", "read", b)
            dated.assert_called_once_with("77", "2026-02-03", None, None)
        posts = [x for x in calls if x[0] == "POST"]
        assert posts[0][2] == {"book_id": "77", "name": "currently-reading", "a": ""}
        assert (posts[0][4]["X-Prototype-Version"] == "1.7" and posts[0][4]["X-CSRF-Token"] == "C"
                and posts[0][4]["Cookie"] == "a=1")
        # mapped to the 200-page edition
        assert posts[1][1].endswith("/user_status.json") and posts[1][2]["user_status[page]"] == 80
        assert posts[2][2]["user_status[percent]"] == 40
        assert posts[3][1].endswith("/review/rate/77") and posts[3][3]["rating"] == "4.25" and posts[3][2] == ""
        assert posts[4][2]["name"] == "read" and dated.call_count == 1


def _flight_page(sessions, chunk=True):
    flight = '0:{"readingSessions":%s,"bookId":"kca://book/abc","userFormattedText":"my review"}' % json.dumps(sessions)
    html = "<script>self.__next_f.push(%s)</script>" % json.dumps([1, flight])
    if chunk:
        html += ('<script src="/_next/static/chunks/app/review/edit/%5Bid%5D/page-1.js"></script>'
                 '<script src="/_next/static/chunks/webpack-1.js"></script>')
    return html


def test_goodreads_date_finished_flow():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        p = gr.Goodreads(c, LOG)
        state = {"saved": None, "gets": 0}
        action = "ab" * 20
        js = 'x=createServerReference("%s",callServer,void 0,findSourceMapURL,"submitReviewFormAction")' % action
        def fake(method, url, **kw):
            if method == "GET" and url.endswith("/review/edit/77"):
                state["gets"] += 1
                sess = [] if not state["saved"] else state["saved"]["readingSessions"]
                return Resp(200, _flight_page(sess), url=url)
            if method == "GET" and "/_next/static/chunks/" in url:
                assert "webpack" not in url
                return Resp(200, js, url=url)
            if method == "POST":
                assert kw["headers"]["Next-Action"] == action and kw["headers"]["Content-Type"].startswith("text/plain")
                state["saved"] = json.loads(kw["data"])[0]
                return Resp(200, '1:{"legacyId":"1"}', url=url)
            return Resp(200, '<meta name="csrf-token" content="C">', url=url)
        with mock.patch("requests.request", side_effect=fake):
            assert p.set_date_finished("77", "2026-03-04") is True
        pl = state["saved"]
        assert pl["reviewText"] == "my review" and pl["initialReadingSessions"] == []
        s = pl["readingSessions"][0]
        assert s["state"] == "COMPLETED" and s["endedDate"] == {"__typename": "NullableDate", "year": 2026, "month": 3,
                                                                "day": 4}


def test_goodreads_finished_sessions_logic():
    fin = {"__typename": "NullableDate", "year": 2026, "month": 3, "day": 4}
    reading = {"bookId": "kca://b", "state": "READING", "startedDate": {"year": 2026, "month": 1, "day": 1}}
    out, already, err = gr.prepare_finished_sessions([reading], "kca://b", fin, 1)
    assert out[0]["endedDate"] == fin and not already and not err                      # closes the active session
    assert gr.prepare_finished_sessions([{"endedDate": fin}], "kca://b", fin, 1)[1] is True
    assert gr.prepare_finished_sessions([{}] * 25, "kca://b", fin, 1)[2]
    start = {"__typename": "NullableDate", "year": 2026, "month": 2, "day": 1}
    out, already, _ = gr.prepare_finished_sessions([], "kca://b", fin, 1, start)        # a new read: Hardcover's start
    assert out[0]["startedDate"] == start and out[0]["endedDate"] == fin and not already
    # unknown: none, not the finish
    assert gr.prepare_finished_sessions([], "kca://b", fin, 1)[0][0]["startedDate"] is None
    # no start, or the same-day placeholder
    for old_start in (None, fin):
        out, already, _ = gr.prepare_finished_sessions([{"startedDate": old_start, "endedDate": fin}], "kca://b", fin,
                                                       1, start)
        assert out[0]["startedDate"] == start and not already
    shelved = {"id": "s1", "bookId": "kca://b", "state": "COMPLETED", "startedDate": None, "endedDate": None}
    out, _, _ = gr.prepare_finished_sessions([shelved], "kca://b", fin, 1, start)        # Goodreads' own undated read
    assert len(out) == 1 and out[0]["id"] == "s1" and out[0]["endedDate"] == fin and out[0]["startedDate"] == start
    dated = {"startedDate": None, "endedDate": {"year": 2019, "month": 5, "day": 1}}
    # several reads: a new one is added
    out, _, _ = gr.prepare_finished_sessions([shelved, dated], "kca://b", fin, 1)
    assert len(out) == 3 and out[0] == shelved
    real = {"year": 2026, "month": 1, "day": 9}                                         # a start you set yourself stays
    assert gr.prepare_finished_sessions([{"startedDate": real, "endedDate": fin}], "kca://b", fin, 1, start)[1] is True


# ------------------------------------------------------------------ storygraph
SEARCH_HTML = '''<div class="pane"><div class="book-title-author-and-series"><h3><a href="/books/aaa-1">The
    Hobbit</a></h3>
<p><a href="/authors/t">J.R.R. Tolkien</a></p></div><p class="text-xs">310 pages</p>
<div class="edition-info" data-book-id="aaa-1"><p>Format: Audio</p></div></div>
<div class="pane"><img src="/covers/bbb-2.jpg"><div class="book-title-author-and-series"><h3><a href="/books/bbb-2">The
Hobbit</a></h3>
<p><a href="/authors/t">J.R.R. Tolkien</a></p></div><p class="text-xs">310 pages</p>
<div class="edition-info" data-book-id="bbb-2"><p>Format: Paperback</p></div></div>'''


def _page(button=None, pages=310, other=None, review=None, fmt="Paperback", rid="x", lang="English",
          other_text="Currently reading another edition"):
    h = '<meta name="csrf-token" content="CS">'
    if button:
        h += f'<button class="read-status-label bg">{button}</button>'
    h += f'<input name="read_status[book_num_of_pages]" value="{pages}">'
    h += f'<div class="edition-info" data-book-id="{rid}"><p>Format: {fmt}</p><p>Language: {lang}</p></div>'
    if other:
        h += f'<a href="/books/{other}">{other_text}</a>'
    if review:
        h += f'<a href="{review[0]}">{review[1]}</a>'
    return h


def test_storygraph_search_and_status_parsing():
    res = sg.parse_search(SEARCH_HTML)
    assert [(r["id"], r["format"]) for r in res] == [("aaa-1", "Audio"), ("bbb-2", "Paperback")]   # audio kept, marked
    assert res[1]["authors"] == ["J.R.R. Tolkien"] and res[1]["pages"] == 310
    assert res[1]["cover"] == "https://app.thestorygraph.com/covers/bbb-2.jpg"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S")
        with mock.patch("requests.request", return_value=Resp(200, SEARCH_HTML)):
            # wanted editions first
            assert [r["id"] for r in sg.StoryGraph(c, LOG).search("hobbit")] == ["bbb-2", "aaa-1"]
    info = sg.parse_book_page(_page("Currently Reading", review=("/reviews/9", "See review")), "x")
    assert (info["status"] == "reading" and info["pages"] == 310 and info["review_href"] == "/reviews/9"
            and info["csrf"] == "CS")
    assert (sg.parse_book_page(_page("Read"), "x")["status"] == "read"
            and sg.parse_book_page(_page("To-Read"), "x")["status"] == "want")
    for label, want in (("Read", "read"), ("Rereading", "reading"), ("Currently reading", "reading"),
                        ("To-Read", "want")):
        # the button as StoryGraph writes it now
        assert sg.parse_book_page(_page() + SG_BUTTON.format(label), "x")["status"] == want


# StoryGraph's own status button (December 2026): a ">" sits inside its data-action
SG_BUTTON = ('<button class="read-status-label h-[40px] w-full" data-status-menu-target="button" '
             'data-action="click->status-menu#toggle" '
             'aria-haspopup="true" aria-expanded="false" title="Book marked as read" '
             'aria-label="Book marked as read">{}</button>')


def _read_form(rid, started=None, finished=None):
    """A read's dates form as StoryGraph sends it: a menu each for the day, month and year of the start and the
    finish."""
    def menu(name, chosen):
        opts = [str(n) for n in (range(2026, 2019, -1) if "year" in name else range(1, 32))]
        return f'<select name="read_instance[{name}]"><option value=""></option>' + "".join(
            '<option %svalue="%s">%s</option>' % ('selected="selected" ' if o == chosen else "", o,
                                                  o) for o in opts) + "</select>"
    def parts(day):
        return [str(int(x)) for x in day.split("-")] if day else ["", "", ""]
    (sy, sm, sd), (y, m, d) = parts(started), parts(finished)
    return (f'<turbo-stream action="update" target="edit_{rid}"><template>'
            f'<form class="edit_read_instance" action="/read_instances/{rid}" '
            'accept-charset="UTF-8" method="post"><input type="hidden" name="_method" value="patch">'
            '<input type="hidden" name="authenticity_token" value="RT">'
            + menu("start_day", sd) + menu("start_month", sm) + menu("start_year", sy)
            + menu("day", d) + menu("month", m) + menu("year", y)
            + '<input type="hidden" name="book_id" value="x">'
            f'<input type="hidden" name="read_instance_id" value="{rid}">'
            '<input type="submit" name="commit" value="Update"></form></template></turbo-stream>')


def test_storygraph_read_dates():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        calls = []
        st = {"status": "Read", "reads": {77: [None, "2026-04-20"]}, "keep": True}
        def fake(method, url, **kw):
            path = url.replace(sg.BASE, "")
            calls.append((method, path, kw.get("data")))
            m = re.search(r"read_instance_id=(\d+)|/read_instances/(\d+)", path)
            rid = m and int(m.group(1) or m.group(2))
            if method == "GET" and rid:
                return Resp(200, _read_form(rid, *st["reads"][rid]), url=url)
            if method == "GET":
                href = "/edit-read-instance-from-book?book_id=x&amp;read_instance_id="
                links = "".join(f'<a data-method="get" href="{href}{i}">e</a>' for i in st["reads"])
                return Resp(200, _page() + SG_BUTTON.format(st["status"]) + links, url=url)
            if "update-status" in path:                      # finishing a book makes its read, dated today
                st["status"] = "Read"
                st["reads"][78] = ["2026-11-30", "2026-12-07"]
                return Resp(302, "", {"location": "/books/x"})
            if rid and st["keep"]:
                f = dict(kw["data"])
                def day(pre):
                    y, mo, d = (f[f"read_instance[{pre}{k}]"] for k in ("year", "month", "day"))
                    return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}" if y and mo and d else None
                st["reads"][rid] = [day("start_"), day("")]
            return Resp(200, "")
        def posts():
            return [(u, dict(d)) for m, u, d in calls if m == "POST"]
        lost = Book(1, "The Lost World", status="read", started_on="2026-04-10", finished_on="2026-04-20")
        with mock.patch("requests.request", side_effect=fake):
            state = p.read_state("x")
            assert (state["status"] == "read" and state["finished_dates"] == {"2026-04-20"}
                    and state["started_dates"] == set())
            assert state["known"] == {"rating", "finished_on", "started_on"}
            p.set_status("x", "read", lost)                   # already Read: only the dates go, on the read's own form
            (url, sent), = posts()
            assert url == "/read_instances/77" and sent["_method"] == "patch" and sent["authenticity_token"] == "RT"
            assert ([sent[f"read_instance[{k}]"]
                     for k in ("start_year", "start_month", "start_day", "year", "month", "day")]
                    == ["2026", "4", "10", "2026", "4", "20"])
            assert sent["read_instance_id"] == "77" and "commit" not in sent
            assert p.read_state("x")["started_dates"] == {"2026-04-10"}
            calls.clear()
            p.set_status("x", "read", lost)  # dates already right: left alone
            assert posts() == []
            p.set_status("x", "read", Book(1, "T", status="read", started_on="2026-05-01", finished_on="2026-04-20"))
            assert posts() == []                              # a start after the finish isn't a start for this read
            p.set_status("x", "read", Book(1, "T", status="read"))
            assert posts() == []                              # no finish date on Hardcover: no dates to send
            st["reads"][77] = ["2026-04-01", "2026-04-19"]
            calls.clear()
            p.set_status("x", "read", Book(1, "T", status="read", finished_on="2026-04-20"))
            (url, sent), = posts()                            # only a finish date: the start there stays as it was
            assert (sent["read_instance[day]"] == "20" and sent["read_instance[start_day]"] == "1"
                    and st["reads"][77] == ["2026-04-01", "2026-04-20"])
            st.update(status="Currently reading")
            calls.clear()
            p.set_status("x", "read", Book(1, "T", status="read", started_on="2026-11-01", finished_on="2026-12-05"))
            # finished, then the new read is dated
            assert [u for u, _ in posts()] == ["/update-status.js", "/read_instances/78"]
            assert st["reads"][78] == ["2026-11-01", "2026-12-05"] and st["reads"][77] == ["2026-04-01", "2026-04-20"]
            calls.clear()
            p.set_status("x", "read", lost)  # an older read finished that day: that one, not the newest
            assert [u for u, _ in posts()] == ["/read_instances/77"] and st["reads"][77] == ["2026-04-10", "2026-04-20"]
            st["keep"] = False
            calls.clear()
            late = Book(1, "T", status="read", finished_on="2026-04-21")
            # StoryGraph kept its own dates: said, and the status stands
            with mock.patch.object(p.log, "warning") as warned:
                p.set_status("x", "read", late)
            assert "didn't keep" in str(warned.call_args)
            try:
                p._set_read_dates("x", late)
                assert False
            except ProviderError as e:
                assert "didn't keep" in str(e)
            st.update(reads={}, status="Read")
            calls.clear()
            p.set_status("x", "read", lost)                   # no read to edit on the page: none is made
            assert posts() == [] and p.read_state("x")["known"] == {"rating"}


def test_storygraph_edition_redirect_and_audio_refusal():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        pages = {"/books/one": _page(None, other="two", rid="one"),
                 "/books/two": _page("Currently Reading", 500, rid="two"),
                 "/books/aud": _page("Currently Reading", 0, fmt="Audio", rid="aud")}
        def fake(method, url, **kw):
            return Resp(200, pages[url.replace(sg.BASE, "")], url=url)
        with mock.patch("requests.request", side_effect=fake):
            m = p.finalize({"id": "one", "title": "T", "pages": 310})
            assert (m.id, m.pages, m.switch_from) == ("two", 500, None)   # follows to the edition you have a status on
            pages["/books/aud/editions"] = _editions([("aud", "English", "Audio", 0, True)])
            assert p.finalize({"id": "aud", "title": "T"}) is None  # audio, and its work has no other edition


def _editions(rows):
    """An editions page: rows of (id, language, format, pages, is_yours[, isbn]). Other panes point at yours."""
    mine = next((r[0] for r in rows if r[4]), None)
    out = '<meta name="csrf-token" content="CS">'
    for r in rows:
        bid, lang, fmt, pages, yours = r[:5]
        isbn = r[5] if len(r) > 5 else ""
        out += (f'<div class="book-pane"><a href="/books/{bid}">t</a><p class="text-xs">{pages} pages</p>'
                f'<div class="edition-info"><p>ISBN/UID: {isbn}</p><p>Format: {fmt}</p><p>Language: {lang}</p></div>')
        out += '<button class="read-status-label">read</button>' if yours else (
            f'<a href="/books/{mine}">You\'ve read another edition</a>' if mine else "")
        out += "</div>"
    return out


def test_storygraph_picks_the_right_edition():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        posts = []
        pages = {
            # audiobook found by search, no status: go to its work's editions, take the English print one
            "/books/aud": _page(None, 0, fmt="Audio", rid="aud"),
            "/books/aud/editions": _editions([("aud", "English", "Audio", 0, False),
                                              ("sk", "Slovak", "Paperback", 624, False),
                                              ("en-dig", "English", "Digital", 600, False),
                                              ("en-pb", "English", "Paperback", 583, False)]),
            # your entry is on the German edition: link the English one and move your entry there
            "/books/de": _page("read", 700, fmt="Paperback", rid="de", lang="German"),
            "/books/de/editions": _editions([("de", "German", "Paperback", 700, True),
                                             ("en-hc", "English", "Hardcover", 896, False, "978X"),
                                             ("en-pb2", "English", "Paperback", 604, False, "978Y")]),
            # the English candidate says "You've read another edition" -> that's the German one
            "/books/en-hc": _page(None, 896, other="de", other_text="You've read another edition", rid="en-hc"),
            "/books/en-hc/editions": _editions([("de", "German", "Paperback", 700, True),
                                                ("en-hc", "English", "Hardcover", 896, False)]),
            "/books/en-pb2/editions": _editions([("de", "German", "Paperback", 700, True),
                                                 ("en-pb2", "English", "Paperback", 604, False)]),
        }
        def fake(method, url, **kw):
            path = url.replace(sg.BASE, "")
            if method == "POST":
                posts.append((path, dict(kw.get("data") or {})))
                # after the switch your status is there
                pages["/books/en-pb2"] = _page("read", 604, rid="en-pb2")
                return Resp(302, "")
            return Resp(200, pages[path], url=url)
        with mock.patch("requests.request", side_effect=fake):
            m = p.finalize({"id": "aud", "title": "Cibola Burn"})
            assert (m.id, m.pages, m.switch_from) == ("en-pb", 583, None)          # print before digital, never Slovak
            m = p.finalize({"id": "de", "title": "Dune", "want_isbns": ["978Y"]})
            # Hardcover's ISBN wins among English
            assert (m.id, m.switch_from) == ("en-pb2", "de") and "German" in m.note
            m = p.finalize({"id": "en-hc", "title": "Dune"})
            # English candidate, entry moved to it
            assert (m.id, m.switch_from) == ("en-hc", "de")
            p.switch_edition("de", "en-pb2")
        assert posts == [("/switch-editions",
                          {"authenticity_token": "CS", "from_book_id": "de", "to_book_id": "en-pb2"})]
        c["common"]["preferred_language"] = ""                                        # blank = any language
        with mock.patch("requests.request", side_effect=fake):
            assert p.finalize({"id": "de", "title": "Dune"}).id == "de"
        c["common"].update(preferred_language="English", avoid_audiobooks=False)
        with mock.patch("requests.request", side_effect=fake):
            assert p.finalize({"id": "aud", "title": "Cibola Burn"}).id == "aud"     # audiobooks allowed if you say so


def test_audiobook_books_get_audiobook_editions():
    """Your Hardcover edition is an audiobook ("Listened"): prefer an audiobook edition, fall back to print."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        pages = {
            "/books/pb": _page(None, 300, rid="pb"),
            "/books/pb/editions": _editions([("pb", "English", "Paperback", 300, False),
                                             ("de-aud", "German", "Audio", 0, False),
                                             ("en-aud", "English", "Audio", 0, False)]),
            "/books/only-print": _page(None, 250, rid="only-print"),
            "/books/only-print/editions": _editions([("only-print", "English", "Paperback", 250, False)]),
            "/books/mine-print": _page("read", 280, rid="mine-print"),
            "/books/mine-print/editions": _editions([("mine-print", "English", "Hardcover", 280, True),
                                                     ("aud-x", "English", "Audio", 0, False, "AUDX")]),
            "/books/mine-only": _page("read", 280, rid="mine-only"),
            "/books/mine-only/editions": _editions([("mine-only", "English", "Hardcover", 280, True)]),
        }
        with mock.patch("requests.request", side_effect=lambda m, url,
                        **kw: Resp(200, pages[url.replace(sg.BASE, "")], url=url)):
            # English audiobook, not German
            assert p.finalize({"id": "pb", "title": "T", "want_audio": True}).id == "en-aud"
            assert p.finalize({"id": "pb", "title": "T"}).id == "pb"                              # read in print: print
            # no audiobook: print
            assert p.finalize({"id": "only-print", "title": "T", "want_audio": True}).id == "only-print"
            m = p.finalize({"id": "mine-print", "title": "T", "want_audio": True})
            # your entry moves to audio
            assert (m.id, m.switch_from) == ("aud-x", "mine-print") and "listened" in m.note
            m = p.finalize({"id": "mine-print", "title": "T"})
            # read in print: it stays
            assert (m.id, m.switch_from) == ("mine-print", None)
            m = p.finalize({"id": "mine-only", "title": "T", "want_audio": True})
            # no audiobook edition: stays
            assert (m.id, m.switch_from) == ("mine-only", None)
        assert p.edition_problem("English", "Audio", want_audio=True) is None
        # language still applies
        assert p.edition_problem("German", "Audio", want_audio=True)
        c["goodreads"].update(enabled=True, cookie="a=1")
        g = gr.Goodreads(c, LOG)
        cache = {"ROOT_QUERY": {'getBookByLegacyId({"legacyId":"9"})': {"__ref": "Book:1"}},
                 "Book:1": {"details": {"numPages": None, "format": "Audible Audio", "language": {"name": "English"}}}}
        with mock.patch("requests.request", return_value=Resp(200, "<script>%s</script>" % json.dumps(cache), url="u")):
            assert g.finalize({"id": "9", "want_audio": True}).id == "9"
    ub = {"id": 1, "book": {"title": "T"}, "edition": {"reading_format_id": 2}}
    assert book_from_ub(ub).audio is True and book_from_ub(dict(ub, edition={"reading_format_id": 1})).audio is False
    assert book_from_ub(dict(ub, edition=None)).audio is False


def test_hardcover_edition_cleanup_and_set_edition():
    from heliograph.hardcover import HardcoverClient, HardcoverError
    hc = HardcoverClient("T")
    hc._uid = 42
    sent = []
    ub = {"id": 5, "user_id": 42, "book_id": 900, "edition_id": 111,
          "user_book_reads": [{"id": 70, "edition_id": 111, "started_at": "2024-01-02", "finished_at": "2024-02-03",
                               "progress_pages": 300, "progress_seconds": None},
                              {"id": 71, "edition_id": 999, "started_at": None, "finished_at": None,
                               "progress_pages": 5, "progress_seconds": None}]}
    editions = {222: {"id": 222, "book_id": 900, "language": {"language": "English"}},
                333: {"id": 333, "book_id": 901, "language": {"language": "English"}},
                444: {"id": 444, "book_id": 900, "language": {"language": "German"}}}
    def post(url, json=None, **kw):
        q, v = json["query"], json["variables"]
        sent.append((q.split("(")[0].split()[0], v))
        if "user_books(where: {user_id" in q:
            data = {"user_books": [{"id": 5, "book_id": 900, "book": {"title": "Glas"},
                                    "edition": {"id": 111, "title": "Glas", "reading_format_id": 1,
                                                "edition_format": "Paperback",
                                                "language": {"language": "German"}}},
                                   {"id": 6, "book_id": 901, "book": {"title": "Fine"},
                                    "edition": {"id": 5, "language": {"language": "English"}}}]}
        elif "editions(where: {book_id" in q:
            data = {"editions": [{"id": 223, "reading_format_id": 4, "users_count": 900},
                                 {"id": 222, "reading_format_id": 1, "users_count": 500}]}
        elif q.startswith("query($id: Int!, $e: Int!)"):
            data = {"user_books": [ub], "editions": [editions.get(v["e"])] if v["e"] in editions else []}
        elif "update_user_book_read" in q:
            data = {"update_user_book_read": {"id": v["id"], "error": None}}
        elif "update_user_book" in q:
            data = {"update_user_book": {"id": v["id"], "error": "nope" if v["e"] == 666 else None}}
        else:
            data = {"user_books": []}
        return Resp(200, {"data": data})
    with mock.patch("requests.post", side_effect=post):
        books = hc.edition_cleanup("English")
        assert [b["id"] for b in books] == [5] and books[0]["suggested"] == 222      # same format beats more-used ebook
        assert books[0]["current"]["language"] == "German" and len(books[0]["candidates"]) == 2
        for bad, msg in ((333, "different book"), (444, "German")):
            sent.clear()
            try:
                hc.set_edition(5, bad, "English")
                assert False
            except HardcoverError as e:
                assert msg in str(e)
            assert not any("update" in s[0] or "mutation" in s[0] for s in sent)   # nothing written
        sent.clear()
        assert hc.set_edition(5, 222, "English") == {"old": 111, "new": 222, "reads_moved": 1}
        muts = [v for q, v in sent if q == "mutation"]
        assert muts[0] == {"id": 5, "e": 222}
        assert muts[1] == {"id": 70,
                           "o": {"started_at": "2024-01-02", "finished_at": "2024-02-03", "progress_pages": 300,
                                           # dates kept, other read untouched
                                           "progress_seconds": None, "edition_id": 222}}
        assert len(muts) == 2
        editions[666] = {"id": 666, "book_id": 900, "language": {"language": "English"}}
        try:
            hc.set_edition(5, 666, "English")
            assert False
        except HardcoverError as e:
            assert "refused" in str(e)
        ub["user_id"] = 7
        try:
            hc.set_edition(5, 222)
            assert False
        except HardcoverError as e:
            assert "isn't in your" in str(e)


def test_state_keeps_audio_and_upgrades_old_databases():
    import sqlite3
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, "s.db")
        db = sqlite3.connect(path)                                   # a 0.2.0 database: no audio column
        db.execute("""create table books(ub_id integer primary key, title text, authors text, status text, pages
            integer,
            total_pages integer, rating real, isbn13 text, isbn10 text, book_id integer, edition_id integer,
            finished_on text, seen_at real)""")
        db.execute("insert into books values(7,'Old','[]','read',null,null,null,null,null,null,null,null,0)")
        db.commit()
        db.close()
        s = State(path)
        assert s.get_book(7).audio is False and s.get_book(7).title == "Old"
        s.upsert_book(Book(8, "Heard", audio=True), 1)
        assert s.get_book(8).audio is True and [b.ub_id for b in s.books()] == [7, 8]


def test_edition_problem_rules():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        p = sg.StoryGraph(cfg(tmp), LOG)
        assert p.edition_problem("English", "Paperback") is None
        # unknown passes
        assert p.edition_problem("Not specified", "Hardcover") is None and p.edition_problem("", "") is None
        assert p.edition_problem("english", "Kindle Edition") is None
        assert "German" in p.edition_problem("German", "Paperback")
        assert ("audiobook" in p.edition_problem("English", "Audible Audio")
                and "audiobook" in p.edition_problem("English", "Audio CD"))


def test_goodreads_and_fable_refuse_wrong_editions():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        g = gr.Goodreads(c, LOG)
        def apollo(lang, fmt):
            cache = {"ROOT_QUERY": {'getBookByLegacyId({"legacyId":"77"})': {"__ref": "Book:1"}},
                     "Book:1": {"details": {"numPages": 412, "format": fmt, "language": {"name": lang}}}}
            return Resp(200, "<script>%s</script>" % json.dumps(cache), url="https://www.goodreads.com/book/show/77")
        with mock.patch("requests.request", return_value=apollo("English", "Paperback")):
            assert g.finalize({"id": "77"}).pages == 412
        g._page_cache.clear()
        with mock.patch("requests.request", return_value=apollo("English", "Audible Audio")):
            assert g.finalize({"id": "77"}) is None
        g._page_cache.clear()
        with mock.patch("requests.request", return_value=apollo("Spanish", "Paperback")):
            assert g.finalize({"id": "77"}) is None
            assert g.check_edition("77") == ("Spanish", "Paperback")
        c["fable"].update(enabled=True, id_token="I", refresh_token="R", token_expires_at=time.time() + 3000,
                          user_id="U")
        f = fb.Fable(c, LOG)
        def eds(lang, fmt):
            return Resp(200, {"results": [{"is_current_book": True, "page_count": 300, "display_isbn": "1",
                                            "language": {"name": lang}, "format": {"name": fmt}}]})
        with mock.patch("requests.request", return_value=eds("English", "Hardcover")):
            assert f.finalize({"id": "B"}).pages == 300
        with mock.patch("requests.request", return_value=eds("Ukrainian", "Paperback")):
            assert f.finalize({"id": "B"}) is None and f.check_edition("B") == ("Ukrainian", "Paperback")


def test_storygraph_writes():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        calls = []
        review_form = ('<form action="/reviews/9" method="post"><input type="hidden" name="_method" value="patch">'
                       '<input type="hidden" name="authenticity_token" value="FT">'
                       '<input name="stars_integer" value="2">'
                       '<textarea name="review[explanation]">nice</textarea></form>')
        def fake(method, url, **kw):
            calls.append((method, url.replace(sg.BASE, ""), kw.get("data"), kw.get("params"), kw["headers"]))
            if "/reviews/9/edit" in url:
                return Resp(200, review_form, url=url)
            if method == "GET":
                return Resp(200, _page("Currently Reading", 400, review=("/reviews/9", "See review")), url=url)
            return Resp(302 if "update-status" in url else 200, "", {"location": "/books/x"})
        b = Book(1, "T", pages=100, total_pages=200, rating=4.25)
        with mock.patch("requests.request", side_effect=fake):
            p.set_status("x", "read", b)
            p.set_progress("x", b, True, None)
            p.set_progress("x", b, False, None)
            p.set_rating("x", 4.25, b)
        posts = [x for x in calls if x[0] == "POST"]
        assert posts[0][1] == "/update-status.js" and posts[0][3] == {"book_id": "x", "status": "read"}
        # 100/200 of the 400-page edition
        assert (posts[1][2]["read_status[progress_number]"] == 200
                and posts[1][2]["read_status[progress_type]"] == "pages")
        assert (posts[2][2]["read_status[progress_number]"] == 50
                and posts[2][2]["read_status[progress_type]"] == "percentage")
        fields = dict(posts[3][2])
        assert (posts[3][1] == "/reviews/9" and fields["_method"] == "patch" and fields["stars_integer"] == "4"
                and fields["stars_decimal"] == "25")
        assert fields["review[explanation]"] == "nice" and fields["authenticity_token"] == "FT"


def test_storygraph_form_roundtrip():
    html = '''<form action="/reviews/55" method="post"><input type="hidden" name="_method" value="patch">
      <textarea name="review[explanation]">nice</textarea><select name="review[pace]"><option value="">-</option>
      <option value="fast" selected>fast</option></select><input type="checkbox" name="x" value="1">
      <input type="checkbox" name="y" value="1" checked><input type="hidden" name="review[mood_ids][]" value="2">
      <input type="hidden" name="review[mood_ids][]" value="5"><input type="submit" name="button"></form>'''
    f = sg.parse_forms(html)[0]
    assert ["review[pace]", "fast"] in f["fields"] and ["y", "1"] in f["fields"] and ["x", "1"] not in f["fields"]
    assert [v for n, v in f["fields"] if n == "review[mood_ids][]"] == ["2", "5"]
    assert sg.star_fields(4.5) == ("4", "50") and sg.star_fields(3) == ("3", "")


# ------------------------------------------------------------------ fable / pagebound
def test_fable_flow():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["fable"].update(enabled=True, id_token="J", refresh_token="R", token_expires_at=time.time() + 3000,
                          user_id="U1")
        p = fb.Fable(c, LOG)
        calls = []
        def fake(method, url, **kw):
            path = url.replace("https://api.fable.co", "")
            calls.append((method, path, kw.get("json")))
            assert kw["headers"]["Authorization"] == "JWT J"
            if path == "/api/books/B1":
                return Resp(200, {"response": {"status": "want_to_read"}})
            if path == "/api/books/B1/editions/":
                return Resp(200,
                            {"results": [{"display_isbn": "x", "page_count": 0},
                                         {"is_current_book": True, "page_count": 320}]})
            if path.startswith("/api/books/search/"):
                return Resp(200,
                            {"response": {"books": [{"id": 5, "title": "T", "isbn": "111",
                                                     "authors": [{"name": "A"}]}]}})
            if path.startswith("/api/v2/users/U1/book_lists?"):
                return Resp(200,
                            {"results": [{"type": "system", "system_type": t, "id": "L-" + t}
                                         for t in fb.SYSTEM_TYPE.values()]})
            if path.endswith("/reviews/B1"):
                return Resp(404, "")
            return Resp(201, {})
        b = Book(1, "T", pages=40, total_pages=100, rating=4.5)
        with mock.patch("requests.request", side_effect=fake):
            m = p.lookup_isbn("111")
            assert m.id == "5"
            assert p._edition_pages("B1", None) == 320
            p.set_status("B1", "reading", b)
            p.set_progress("B1", b, True, 320)
            p.set_progress("B1", b, False, 320)
            p.set_rating("B1", 4.5, b)
        post = [x for x in calls if x[0] == "POST"]
        assert (post[0][2]["book_list_ids"] == ["L-current_reading"]
                and "L-current_reading" not in post[0][2]["exclude_from"])
        assert (post[1][2]["selected_mode"] == "page_count" and post[1][2]["current_page"] == 128
                and post[1][2]["page_count"] == 320)
        assert post[2][2]["selected_mode"] == "percentage" and post[2][2]["current_percentage"] == 40
        assert post[3][1] == "/api/books/B1/reviews" and post[3][2]["rating"] == 4.5
        # read dates go as Fable's "Edit read dates" sends them
        calls.clear()
        shelf = {"B1": "finished"}
        def dated(method, url, **kw):
            path = url.replace("https://api.fable.co", "")
            if path.startswith("/api/books/") and path.count("/") == 3:
                return Resp(200, {"response": {"status": shelf.get(path.rsplit("/", 1)[1], "want_to_read")}})
            if path.endswith("/reading_status"):
                calls.append((method, path, kw.get("json")))
                kept = dict(kw["json"])
                return Resp(404, "") if "B404" in path else Resp(200,
                                                                 dict(kept, book_finished_at="2026-12-07")
                                                                 if "B5" in path else kept)
            return fake(method, url, **kw)
        done = Book(1, "T", status="read", finished_on="2026-04-20", started_on="2026-04-10")
        with mock.patch("requests.request", side_effect=dated):
            # already on Finished: no list move, the dates still go
            p.set_status("B1", "read", done)
            assert calls == [("PATCH", "/api/users/U1/books/B1/reading_status", {
                "status": "finished", "book_finished_at": "2026-04-20", "book_finished_date_type": "full",
                "book_started_at": "2026-04-10", "book_started_date_type": "full"})]
            calls.clear()
            p.set_status("B3", "read", done)  # newly finished: the list move, then the dates
            assert [(m, u.rsplit("/", 1)[1]) for m, u, _ in calls] == [("POST", "book"), ("PATCH", "reading_status")]
            calls.clear()
            shelf["B1"] = "current_reading"
            # never finished on Hardcover: no finish kept
            p.set_status("B1", "reading", Book(1, "T", status="reading"))
            assert calls == [("PATCH", "/api/users/U1/books/B1/reading_status",
                              {"status": "reading", "book_finished_at": None})]
            calls.clear()
            p.set_status("B404", "reading", Book(1, "T", status="reading"))
            shelf["B404"] = "current_reading"
            p.set_status("B404", "reading", Book(1, "T", status="reading"))     # nothing kept for it: nothing to clear
            calls.clear()
            p.set_status("B1", "reading", Book(1, "T", status="reading", finished_on="2024-08-09"))
            assert calls == []                                     # a re-read: the earlier finish stays
            late = Book(1, "T", status="read", finished_on="2026-04-20", started_on="2026-05-01")
            shelf["B1"] = "finished"
            p.set_status("B1", "read", late)  # a start after the finish isn't sent
            assert "book_started_at" not in calls[-1][2] and calls[-1][2]["book_finished_at"] == "2026-04-20"
            shelf["B5"] = "finished"
            # Fable answered with another date: said, and the status stands
            with mock.patch.object(p.log, "warning") as warned:
                p.set_status("B5", "read", done)
            assert "didn't keep" in str(warned.call_args)
            try:
                p._set_read_dates("B5", "read", done)
                assert False
            except fb.ProviderError as e:
                assert "didn't keep" in str(e)
            calls.clear()
            p.set_status("B1", "read", Book(1, "T", status="read"))
            assert calls == []                                     # no finish date on Hardcover: none invented
        calls.clear()                                              # already reviewed: the review is updated in place
        def reviewed(method, url, **kw):
            if url.endswith("/reviews/B2") and method == "GET":
                return Resp(200, {"id": "R9", "rating": "4.00", "review": "Good", "labels": ["x"]})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=reviewed):
            p.set_rating("B2", 5, b)
        assert [(m, u) for m, u, _ in calls if m != "GET"] == [("PATCH", "/api/books/B2/reviews/R9")]
        assert calls[-1][2]["rating"] == 5.0 and calls[-1][2]["review"] == "Good" and calls[-1][2]["labels"] == ["x"]
        uid = "78D23960-2135-4233-b11c-a7811bb77ade"                  # linking by hand: an id, or a book link
        assert p.parse_ref(uid) == uid.lower() and p.parse_ref("https://fable.co/x/" + uid) == uid.lower()
        assert p.parse_ref("12345") is None and p.parse_ref("https://fable.co/book/white-sand") is None
        def by_isbn(method, url, **kw):
            if "/api/books/search/" in url and "9781524110062" in url:
                return Resp(200, {"response": {"books": [{"id": "B9", "isbn": "9781524110062"}]}})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=by_isbn):
            assert p.parse_ref("https://fable.co/book/white-sand-volume-3-by-brandon-sanderson-9781524110062") == "B9"
        def by_code(method, url, **kw):                              # books without an ISBN: Fable's own code
            if "/api/books/search/" in url and "wPSzpunzYm" in url:
                return Resp(200, {"response": {"books": [{"id": "B7", "isbn": "wPSzpunzYm"}]}})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=by_code):
            assert p.parse_ref("https://fable.co/book/"
                               "the-hope-of-elantris-elantris-15-by-brandon-sanderson-wPSzpunzYm") == "B7"
        fm = "4e571c3d-9b18-4f03-85de-c345f73c56a1"
        def not_in_search(method, url, **kw):                       # Fable's search lacks it; its page names it
            if url == "https://fable.co/book/fullmetal-alchemist-vol-2-by-hiromu-arakawa-9781591169239":
                return Resp(200, '[\\"$\\",\\"$L7e\\",null,{\\"bookId\\":\\"%s\\"}]' % fm)
            if "/api/books/search/" in url:
                return Resp(200, {"response": {"books": []}})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=not_in_search):
            assert p.parse_ref("https://fable.co/book/"
                               "fullmetal-alchemist-vol-2-by-hiromu-arakawa-9781591169239?x=1") == fm
            assert p._id_from_page("../evil") is None
        # "open ↗": the book view links through Heliograph; the fable.co address is looked up once, then remembered
        uid = uid.lower()
        assert p.book_url(uid) == f"/api/open/fable/{uid}" and p.book_url("") is None
        page = "https://fable.co/book/the-hope-of-elantris-by-brandon-sanderson-wPSzpunzYm"
        looked = []
        def book(method, url, **kw):
            if url.endswith(f"/api/books/{uid}/"):
                looked.append(url)
                return Resp(200, {"response": {"id": uid, "url": page}})
            return fake(method, url, **kw)
        p.state = State(os.path.join(tmp, "fable.db"))
        with mock.patch("requests.request", side_effect=book):
            assert p.web_url(uid) == page and p.web_url(uid) == page and len(looked) == 1
        # Fable busy for a moment: asked again; still failing: the real error, not "no page"
        uid2, seq = "11111111-2222-3333-4444-555555555555", [503, 200]
        def busy(method, url, **kw):
            if url.endswith(f"/api/books/{uid2}/"):
                return Resp(seq.pop(0) if seq else 503, {"response": {"id": uid2, "url": page}})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=busy), mock.patch("time.sleep"):
            assert p.web_url(uid2) == page
            p.state.set(f"fable_url:{uid2}", "")
            try:
                p.web_url(uid2)
                assert False
            except ProviderError as e:
                assert "503" in str(e)
        # no address in the reply: Fable's search for the book has it
        uid3 = "99999999-2222-3333-4444-555555555555"
        def bare(method, url, **kw):
            if url.endswith(f"/api/books/{uid3}/"):
                return Resp(200, {"response": {"id": uid3, "title": "Bare", "isbn": "9780000000002"}})
            if "/api/books/search/" in url and "9780000000002" in url:
                return Resp(200, {"response": {"books": [{"id": uid3, "url": page}]}})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=bare):
            assert p.web_url(uid3) == page
        assert (p._page({"url": "https://evil.example/book/x"}) is None
                and p._cand({"id": 1, "url": page})["url"] == page)
        with mock.patch("requests.request", side_effect=reviewed):
            assert p.read_state("B2")["rating"] == 4.0                 # Fable's rating is a string
            assert p.read_state("B1")["rating"] is None                # not reviewed


def test_storygraph_adds_a_book_from_your_hardcover_edition():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S")
        p, posts = sg.StoryGraph(c, LOG), []
        form = '<meta name="csrf-token" content="TOK">'
        def get(method, url, **kw):
            if url.endswith("/books/new"):
                return Resp(200, form, url=url)
            if url.endswith("/authors"):
                return Resp(200, [{"id": "A2", "name": "Ann Leeds"}, {"id": "A1", "name": "Ann Lee"}], url=url)
            if url.endswith("/publishers"):
                return Resp(200, [{"id": "P1", "name": "Tor Books"}], url=url)
            return Resp(200, "<html></html>", url=url)
        def post(url, **kw):
            posts.append((url, kw))
            return Resp(302, "", headers={"location": sg.BASE + "/books/11111111-2222-3333-4444-555555555555"})
        b = Book(1, "Far Shore", authors=["Ann Lee"], status="want")
        b.details = {"title": "Far Shore", "pages": 300, "published": "2020-05-01", "year": 2019,
                     "isbn": "978-0-00-000000-2", "format": "Ebook", "language": "English", "publisher": "Tor Books "}
        with (mock.patch("requests.request", side_effect=get), mock.patch("requests.post", side_effect=post),
              mock.patch.object(p, "lookup_isbn", return_value=None)):
            assert p.add_to_catalog(None, b) == "11111111-2222-3333-4444-555555555555"
        url, kw = posts[-1]
        sent = dict(kw["data"])
        assert url == sg.BASE + "/books" and sent["authenticity_token"] == "TOK"
        assert [v for k, v in kw["data"] if k == "book[author_ids][]"] == ["", "A1"]       # the exact name only
        assert (sent["book[isbn]"], sent["book[format]"], sent["book[number_of_pages]"]) == ("9780000000002", "digital",
                                                                                          "300")
        assert sent["book[original_publication_year]"] == "2019" and sent["book[language]"] == "english"
        assert sent["book[number_of_hours]"] == ""                                       # an audiobook's length only
        assert sent["book[published_book_attributes][publisher_id]"] == "P1"
        # it's there already (found by ISBN): that one, nothing added
        posts.clear()
        with mock.patch.object(p, "lookup_isbn", return_value=Match("OLD")):
            assert p.add_to_catalog(None, b) == "OLD" and not posts


def test_fable_adds_a_book_from_its_isbn():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["fable"].update(enabled=True, id_token="I", refresh_token="R", token_expires_at=time.time() + 3000,
                          user_id="U")
        f, sent, made = fb.Fable(c, LOG), [], []
        def fake(method, url, **kw):
            path = url.replace(fb.API, "")
            sent.append((method, path, kw.get("json")))
            if path == "/api/books/9780000000002":
                return Resp(200, {"response": {"id": "B1"}}) if made else Resp(404, {})
            if path.startswith("/api/v2/users/U/book_lists?"):
                return Resp(200, {"results": [{"id": "L1", "type": "system", "system_type": "want_to_read"},
                                              {"id": "L2", "type": "system", "system_type": "finished"}]})
            if method == "POST" and path == "/api/v2/users/U/book_lists/book_bulk":
                made.append(kw["json"])
                return Resp(201, {})
            return Resp(404, {})
        b = Book(1, "Far Shore", authors=["Ann Lee"], status="want", isbn13="9780000000002", total_pages=300)
        with mock.patch("requests.request", side_effect=fake):
            assert f.add_to_catalog(None, b) == "B1"
            assert made[0]["book_list_ids"] == ["L1"] and made[0]["books"][0]["isbn"] == "9780000000002"
            assert made[0]["books"][0]["title"] == "Far Shore" and made[0]["books"][0]["author"] == "Ann Lee"
            assert f.add_to_catalog(None, b) == "B1" and len(made) == 1     # Fable has it now: nothing made twice
            try:
                f.add_to_catalog(None, Book(2, "No ISBN", status="want"))
                assert False
            except ValueError:
                pass
            try:                                                 # Fable needs an author
                f.add_to_catalog(None, Book(3, "Nobody's", status="want", isbn13="9780000000019"))
                assert False
            except ValueError as e:
                assert "author" in str(e)


def test_adding_a_missing_book():
    from heliograph.hardcover import HardcoverClient, HardcoverError
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True, id_token="I", refresh_token="R", api_token="A",
                              token_expires_at=time.time() + 3000)
        p, sent = pb.Pagebound(c, LOG), []
        with mock.patch("requests.request", side_effect=lambda m, u, **kw: sent.append((m, u, kw["json"]))
                        or Resp(200, {})):
            p.add_to_catalog("777")
        assert sent == [("POST", pb.API + "/api/v1/goodreads/add_book",
                         {"goodreads_url": "https://www.goodreads.com/book/show/777"})]
    hc = HardcoverClient("t")
    added = Resp(200, {"data": {"upsert_book": {"id": 5, "edition_id": 6}}})
    with mock.patch("requests.post", return_value=added) as r:
        assert hc.add_to_catalog("777") == (5, 6)
        assert r.call_args.kwargs["json"]["variables"] == {"b": {"external_id": "777", "platform_id": 1}}
    refused = Resp(403, {"error": "insufficient_scope"})
    refused.text = '{"error":"insufficient_scope","scope":"write:catalog:append"}'
    with mock.patch("requests.post", return_value=refused):
        try:
            hc.add_to_catalog("777")
            assert False
        except HardcoverError as e:
            assert "Sign in to Hardcover again" in str(e)


SG_PANE = """<div class="book-pane" data-book-id="{id}"><div class="book-cover"><a href="/books/{id}">
<img alt="" src="https://cdn.thestorygraph.com/{id}"/></a></div><div class="book-title-author-and-series">
<p><a href="/series/2">Mistborn</a></p><h3><a href="/books/{id}">The Well of Ascension</a><p>
<a href="/authors/a1">Brandon Sanderson</a><a href="/authors/a1">Brandon Sanderson</a></p></h3></div>
<p class="text-xs">590 pages \u2022 hardcover \u2022 2007</p><div class="hidden edition-info" data-book-id="{id}">
<p><span>ISBN/UID:</span> 9780765316882</p><p><span>Format:</span> {fmt}</p><p><span>Language:</span> English</p>
<p><span>Edition Pub Date:</span> 21 Aug 2007</p><p><span>Publisher:</span> Tor Books</p></div>{status}</div>"""


def test_storygraph_and_fable_list_a_books_editions():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        def page(*rows, more=False):
            return "".join(SG_PANE.format(id=i, fmt=f, status='<button class="read-status-label">read</button>'
                                          if mine else "") for i, f, mine in rows) + (
                '<a href="/books/one/editions?page=2">Next</a>' if more else "")
        pages = {1: page(("one", "Hardcover", False), ("two", "Audio", True), more=True),
                 2: page(("two", "Audio", True), ("three", "Paperback", False))}
        def fake(method, url, **kw):
            assert url == sg.BASE + "/books/one/editions"
            return Resp(200, pages[(kw.get("params") or {}).get("page", 1)], url=url)
        with mock.patch("requests.request", side_effect=fake):
            got = p.edition_list("one")
        assert [(e["id"], e["format"], e["yours"], e["entry"]) for e in got["editions"]] == [
            ("one", "Hardcover", True, False), ("two", "Audio", False, True), ("three", "Paperback", False, False)]
        e = got["editions"][0]
        assert (e["title"], e["authors"], e["publisher"], e["year"], e["pages"], e["isbn"], e["cover"]) == (
            "The Well of Ascension", ["Brandon Sanderson"], "Tor Books", "2007", 590, "9780765316882",
            "https://cdn.thestorygraph.com/one")
        assert got["book"]["id"] == "one" and got["book"]["title"] == "The Well of Ascension"
        # Fable: its editions, a page at a time
        c["fable"].update(enabled=True, id_token="J", refresh_token="R", token_expires_at=time.time() + 3000,
                          user_id="U1")
        f = fb.Fable(c, LOG)
        def ffake(method, url, **kw):
            path = url.replace(fb.API, "")
            if path == "/api/books/B1/editions/?limit=20&offset=0":
                return Resp(200, {"next": fb.API + "/api/books/B1/editions/?limit=20&offset=20", "results": [
                    {"id": "B1", "title": "T", "format": {"name": "eBook"}, "page_count": 592,
                     "language": {"name": "English"}, "published_date": "2010-04-01", "display_isbn": "978",
                     "cover_image": "https://cdn.fable.co/covers/978.jpg", "is_current_book": True}]})
            if path == "/api/books/B1/editions/?limit=20&offset=20":
                return Resp(200, {"next": None, "results": [{"id": "B2", "format": {"name": "Audiobook"},
                                                             "audio_duration": 3600}]})
            return Resp(404, {})
        with mock.patch("requests.request", side_effect=ffake):
            got = f.edition_list("B1")
        assert [(e["id"], e["format"], e["yours"], e["year"]) for e in got["editions"]] == [
            ("B1", "eBook", True, "2010"), ("B2", "audio", False, None)]
        assert got["book"]["title"] == "T" and got["book"]["cover"].endswith("978.jpg")


def test_pagebound_editions_are_listed_and_picked():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True, id_token="I", refresh_token="R", api_token="A",
                              token_expires_at=time.time() + 3000)
        p, held, sent = pb.Pagebound(c, LOG), {"ed": 1}, []
        def fake(method, url, **kw):
            path = url.replace(pb.API, "")
            if method == "PUT":
                sent.append((path, kw.get("json")))
                held["ed"] = kw["json"]["user_book"]["edition_id"] if held.get("takes", True) else held["ed"]
                return Resp(200, {})
            if path == "/api/v1/editions?book_uuid=UU":
                return Resp(200, {"total_pages": 2, "editions": [{"id": 1, "format": "Kindle", "pages": 861,
                                                                  "pub_date": "10/27/2009"}],
                                  "book": {"title": "Book", "author_name": "A. Writer", "pub_year": 2009,
                                           "image_url": "https://x/c.jpg", "user_book": {"edition_id": held["ed"]}}})
            if path == "/api/v1/editions?book_uuid=UU&page=2":
                return Resp(200, {"editions": [{"id": 2, "format": "Paperback", "isbn13": "978"}]})
            if path == "/api/v1/editions/7":                         # yours, past the pages read
                return Resp(200, {"id": 7, "format": "Audiobook"})
            if path == "/api/v1/books/UU":
                return Resp(200, {"book": {"id": 5, "user_book": {"id": 9, "uuid": "ubu", "status": "current",
                                                                   "edition_id": held["ed"]}}})
            return Resp(404, {})
        with mock.patch("requests.request", side_effect=fake):
            got = p.edition_list("5:UU")
            assert got["book"] == {"id": "5:UU", "title": "Book", "authors": ["A. Writer"], "cover": "https://x/c.jpg",
                                   "year": "2009", "url": "https://pagebound.co/books/UU"}
            assert [(e["id"], e["format"], e["yours"], e["year"]) for e in got["editions"]] == [
                (1, "Kindle", True, "2009"), (2, "Paperback", False, None)]
            held["ed"] = 7
            assert [(e["id"], e["yours"]) for e in p.edition_list("5:UU")["editions"]] == [(7, True), (1, False),
                                                                                       (2, False)]
            held["ed"] = 1
            assert p.set_edition("5:UU", 2) and sent == [("/api/v1/user_books/ubu", {"user_book": {"edition_id": 2}})]
            held["takes"] = False                                     # it answers but keeps the old one: said so
            try:
                p.set_edition("5:UU", 1)
                raise AssertionError("expected an error")
            except pb.ProviderError as e:
                assert "kept" in str(e)


def test_pagebound_flow():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True, id_token="I", refresh_token="R", api_token="A",
                              token_expires_at=time.time() + 3000)
        p = pb.Pagebound(c, LOG)
        calls = []
        state = {"has": False}
        def fake(method, url, **kw):
            path = url.replace(pb.API, "")
            calls.append((method, path, kw.get("json")))
            if path == "/api/v1/books/UU":
                ub = {"id": 9, "uuid": "ubu", "status": "current", "book_id": 5, "page_count": 200,
                      "current_reading_instance":
                      {"id": 33, "user_book_id": 9, "current": True}} if state["has"] else None
                return Resp(200, {"book": {"id": 5, "uuid": "UU", "page_count": 200, "user_book": ub}})
            if method == "POST" and path == "/api/v1/user_books":
                state["has"] = True
            return Resp(201, {})
        b = Book(1, "T", pages=50, total_pages=200, finished_on="2026-02-03")
        with mock.patch("requests.request", side_effect=fake):
            p.set_status("5:UU", "reading", b)
            p.set_progress("5:UU", b, True, 200)
            p.set_rating("5:UU", 4.75, b)
            p.set_status("5:UU", "read", b)
        post = {x[1]: x[2] for x in calls if x[0] == "POST"}
        assert (post["/api/v1/user_books"]["user_book"]["status"] == "current"
                and post["/api/v1/user_books"]["user_book"]["book_id"] == 5)
        ru = post["/api/v1/reading_updates"]
        assert (ru["reading_update"]["total_progress"] == 25 and ru["reading_update"]["total_pages_read"] == "50"
                and ru["progress_method"] == "pages")
        assert post["/api/v1/reviews"]["review"]["overall_rating"] == 4.5          # half stars, floored
        put = [x for x in calls if x[0] == "PUT"][-1]
        assert put[2]["status"] == "finished" and put[2]["finished_reading_at"] == "2/3/2026"
        assert put[2]["challenge_year"] == 2026                  # counts toward that year's goal on Pagebound
        # a year you chose stays
        assert pb.status_payload("read", {"challenge_year": 2025}, "2026-01-02")["challenge_year"] == 2025
        assert pb.status_payload("want", None)["challenge_year"] is None
        assert pb.status_payload("reading", None)["total_minutes"] is None
        undated = pb.status_payload("read", None)                          # no dates in Hardcover: none sent
        assert "finished_reading_at" not in undated and "started_reading_at" not in undated
        assert "started_reading_at" in pb.status_payload("reading", None)   # starting a book is dated today
        calls.clear()                              # already rated: the review is changed in place, never posted again
        def rated(method, url, **kw):
            path = url.replace(pb.API, "")
            if path.startswith("/api/v1/user_books?page=1&q="):
                calls.append((method, path, None))
                return Resp(200,
                            {"user_books": [{"book_id": 5, "review": {"id": 77, "overall_rating": "3.0"}}],
                             "total_pages": 1})
            return fake(method, url, **kw)
        with mock.patch("requests.request", side_effect=rated):
            p.set_rating("5:UU", 4.5, b)
            # same as Pagebound has: nothing sent
            p.set_rating("5:UU", 3, b)
        writes = [(m, u, j) for m, u, j in calls if m != "GET"]
        assert writes == [("PUT", "/api/v1/reviews/77", {"review": {"overall_rating": 4.5}})]


def test_pagebound_search_candidates():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True)
        p = pb.Pagebound(c, LOG)
        hit = {"hits": [{"document": {"id": 5, "uuid": "UU", "title": "The Hobbit", "author_name": "J.R.R. Tolkien",
                                      "page_count": 310}}]}
        with mock.patch("requests.get", return_value=Resp(200, hit)):
            m = p.find(Book(1, "The Hobbit", authors=["J.R.R. Tolkien"], isbn13="978"), True, True)
        assert (m.id, m.pages) == ("5:UU", 310)           # ISBN is skipped (no ISBN lookup), title matched by score
        with mock.patch("requests.get", return_value=Resp(200, hit)):
            assert p.find(Book(1, "Totally Different", authors=["Someone"]), True, True) is None
        sent = []
        def rec(url, **kw):
            sent.append(kw["params"])
            return Resp(200, hit)
        with mock.patch("requests.get", side_effect=rec):
            p.search_book("The Hobbit", ["J.R.R. Tolkien", "A `Quote"])
        assert sent[0]["q"] == "The Hobbit" and sent[0]["query_by"] == "title"       # author kept out of the query...
        assert sent[0]["filter_by"] == "author_name:=[`J.R.R. Tolkien`,`A Quote`]"   # ...and used as a filter instead
        assert "filter_by" not in sent[1] and sent[1]["q"] == "The Hobbit"            # then the title alone


def test_pagebound_link_from_url():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True, id_token="I", refresh_token="R", api_token="A",
                              token_expires_at=time.time() + 3000)
        p = pb.Pagebound(c, LOG)
        u = "8804d280-1d5a-4f53-8f31-d46b4d4d81b2"
        assert p.parse_ref(f"https://pagebound.co/books/{u}") == ":" + u
        assert p.parse_ref(f"https://pagebound.co/books/{u.upper()}?ref=x") == ":" + u
        assert p.parse_ref(u) == ":" + u and p.parse_ref("5:" + u) == "5:" + u
        assert p.parse_ref("https://pagebound.co/") is None and p.parse_ref("hello") is None
        seen = []
        def fake(method, url, **kw):
            seen.append(url.replace(pb.API, ""))
            return Resp(200, {"book": {"id": 4242, "uuid": u, "page_count": 310, "user_book": None}})
        with mock.patch("requests.request", side_effect=fake):
            m = p.finalize({"id": ":" + u})
        assert (m.id, m.pages) == (f"4242:{u}", 310) and seen == [f"/api/v1/books/{u}"]
        assert p.finalize({"id": "5:UU", "pages": 9}).id == "5:UU"          # picker candidates need no lookup
        assert p.book_url(f"4242:{u}") == f"https://pagebound.co/books/{u}"


# ------------------------------------------------------------------ config
def test_env_overrides():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        path = os.path.join(tmp, "c.json")
        c = Config(path)
        c["hardcover"]["token"] = "filetoken"
        c.save()
        os.environ.update({"HELIOGRAPH__hardcover__token": "envtoken", "HELIOGRAPH__goodreads__enabled": "true",
                           "HELIOGRAPH__common__poll_interval_minutes": "9", "HELIOGRAPH__fable__password": "pw"})
        try:
            c = Config(path)
            assert c["hardcover"]["token"] == "envtoken" and c["goodreads"]["enabled"] is True
            assert c["common"]["poll_interval_minutes"] == 9 and c["fable"]["password"] == "pw"
            c["goodreads"]["cookie"] = "refreshed=1"
            c.save()
            saved = json.load(open(path))
            assert saved["hardcover"]["token"] == "filetoken" and saved["goodreads"]["enabled"] is False
            assert saved["goodreads"]["cookie"] == "refreshed=1" and saved["fable"]["password"] == ""
        finally:
            for k in [k for k in os.environ if k.startswith("HELIOGRAPH__")]:
                del os.environ[k]


def test_goodreads_favorites_shelf_that_does_not_exist_yet():
    """Goodreads shows your whole library for a shelf that doesn't exist: that isn't "already on it"."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        g = gr.Goodreads(c, LOG)
        g._user_id = lambda: "1"
        row = ('<tr class="bookalike review"><td class="field title"><a href="/book/show/42">Dune</a></td></tr>')
        missing = Resp(200, "<html>" + row + "</html>", url="x")
        real = Resp(200, '<a title="x" class="selectedShelf" href="/review/list/1-x?tag=favorites&amp;view=table">'
                    + row + "</a>", url="x")
        g._req = lambda *a, **k: missing
        assert g._on_shelf("favorites", "42") is False
        g._req = lambda *a, **k: real
        assert g._on_shelf("favorites", "42") is True and g._on_shelf("favorites", "7") is False


def test_pagebound_read_dates_go_on_the_read():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True, id_token="I", refresh_token="R", api_token="A",
                              token_expires_at=time.time() + 3000)
        p = pb.Pagebound(c, LOG)
        calls = []
        read = {"id": 41, "finished": True, "current": False, "started_reading_at_date": None,
                "finished_reading_at_date": "11/20/2025", "format": "print", "tracking_mode": "pages"}
        def fake(method, url, **kw):
            path = url.replace(pb.API, "")
            calls.append((method, path, kw.get("json")))
            if path == "/api/v1/books/UU":
                return Resp(200, {"book": {"id": 5, "uuid": "UU", "user_book": {
                    "id": 9, "uuid": "ubu", "status": "finished", "current_reading_instance": None,
                    "reading_instances": [read]}}})
            if method == "PUT" and path == "/api/v1/reading_instances/41":       # the year there is ignored
                read.update(started_reading_at_date=kw["json"].get("started_reading_at"),
                            finished_reading_at_date=kw["json"].get("finished_reading_at"))
            if method == "POST" and path == "/api/v1/yearly_goal/add_book":
                read.update(challenge_year=kw["json"]["year"])
            return Resp(200, {})
        b = Book(1, "Nemesis Games", status="read", started_on="2025-11-10", finished_on="2025-11-20")
        with mock.patch("requests.request", side_effect=fake):
            seen = p.read_state("5:UU")
            assert seen["finished_dates"] == {"2025-11-20"}                     # seen on the finished read
            # no start there yet
            assert seen["started_dates"] == set() and seen["known"] == {"finished_on", "started_on"}
            p.set_status("5:UU", "read", b)
            assert p.read_state("5:UU")["started_dates"] == {"2025-11-10"}
            sent = [j for m, u, j in calls if u == "/api/v1/reading_instances/41"]
            assert (len(sent) == 1 and sent[0]["started_reading_at"] == "11/10/2025"
                    and sent[0]["finished_reading_at"] == "11/20/2025" and sent[0]["format"] == "print")
            goal = [j for m, u, j in calls if u == "/api/v1/yearly_goal/add_book"]
            assert goal == [{"book_id": 5, "year": 2025}]                       # counts toward 2025's reading goal
            calls.clear()
            p.set_status("5:UU", "read", b)                                      # dates already right: left alone
            assert not [u for m, u, j in calls if u.startswith("/api/v1/reading_instances")]


def test_pagebound_rating_taken_off():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["pagebound"].update(enabled=True, id_token="I", refresh_token="R", api_token="A",
                              token_expires_at=time.time() + 3000)
        p = pb.Pagebound(c, LOG)
        calls = []
        review = {"id": 77, "overall_rating": "0.5", "review": ""}
        def fake(method, url, **kw):
            path = url.replace(pb.API, "")
            calls.append((method, path))
            if path.startswith("/api/v1/user_books"):
                return Resp(200,
                            {"total_pages": 1,
                             "user_books": [{"book_id": 5, "review": dict(review) if review else None}]})
            return Resp(200, {})
        b = Book(1, "Bedlam", status="reading")
        with mock.patch("requests.request", side_effect=fake):
            assert p._ratings() == {5: 0.5}                                     # your ratings, from the reading list
            n = len(calls)
            p._ratings()
            assert len(calls) == n  # kept, not read again
            # no text: the review holding the stars goes
            assert p.clear_rating("5:UU", b) is True
            assert p._ratings() == {5: None}                                    # and the kept copy knows
            assert ("DELETE", "/api/v1/reviews/77") in calls
            calls.clear()
            review["review"] = "Loved it"
            assert p.clear_rating("5:UU", b) is False                          # your written review is never deleted
            assert not [c for c in calls if c[0] == "DELETE"]
            review.clear()
            # nothing to remove
            assert p.clear_rating("5:UU", b) is True and not [c for c in calls if c[0] == "DELETE"]


def test_start_date_of_a_book_in_progress():
    sincebook = Book(1, "Bedlam", status="reading", reading_since="2026-10-25")
    # Goodreads: the open session's start; the finished ones go back as they were
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["goodreads"].update(enabled=True, cookie="a=1")
        p = gr.Goodreads(c, LOG)
        state = {"saved": None, "posts": 0}
        done = {"bookId": "kca://book/abc", "state": "COMPLETED", "startedDate": None,
                "endedDate": {"__typename": "NullableDate", "year": 2024, "month": 8, "day": 9}}
        reading = {"bookId": "kca://book/abc", "state": "READING",
                   "startedDate": {"__typename": "NullableDate", "year": 2026, "month": 10, "day": 26},
                   "endedDate": None}
        action = "ab" * 20
        js = 'x=createServerReference("%s",callServer,void 0,findSourceMapURL,"submitReviewFormAction")' % action
        def fake(method, url, **kw):
            if method == "GET" and url.endswith("/review/edit/77"):
                return Resp(200, _flight_page(state["saved"]["readingSessions"] if state["saved"] else [done, reading]),
                            url=url)
            if method == "GET" and "/_next/static/chunks/" in url:
                return Resp(200, js, url=url)
            if method == "POST" and url.endswith("/review/edit/77"):
                state["posts"] += 1
                state["saved"] = json.loads(kw["data"])[0]
                return Resp(200, '1:{"legacyId":"1"}', url=url)
            return Resp(200, '<meta name="csrf-token" content="C">', url=url)
        with mock.patch("requests.request", side_effect=fake):
            p.set_reading_start("77", "2026-10-25")
            pl = state["saved"]
            assert pl["readingSessions"][0] == done and pl["addToUpdateFeed"] is False
            assert pl["readingSessions"][1]["startedDate"] == {"__typename": "NullableDate", "year": 2026, "month": 10,
                                                               "day": 25}
            p.set_reading_start("77", "2026-10-25")
            assert state["posts"] == 1  # already right: nothing sent
    # StoryGraph: the "Started …" journal entry of the read in progress
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c = cfg(tmp)
        c["storygraph"].update(enabled=True, session_cookie="S", remember_user_token="R")
        p = sg.StoryGraph(c, LOG)
        st = {"day": (26, 10, 2026)}
        posts = []
        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        def fake(method, url, **kw):
            path = url.replace(sg.BASE, "")
            if method == "GET" and path.startswith("/edit-journal-entry-from-book"):
                d, m, y = st["day"]
                return Resp(200,
                            '<form action="/update-journal-entry-from-book" method="post"><input type="hidden" '
                            'name="_method" value="patch">'
                            f'<input name="authenticity_token" value="T"><input name="journal_entry[day]" value="{d}">'
                            f'<input name="journal_entry[month]" value="{m}">'
                            f'<input name="journal_entry[year]" value="{y}">'
                            '<input name="journal_entry_id" value="J1"></form>', url=url)
            if method == "GET":
                d, m, y = st["day"]
                return Resp(200,
                            _page() + SG_BUTTON.format("Rereading")
                            + '<a data-method="get" href="/edit-journal-entry-from-book?'
                            'book_id=x&amp;journal_entry_id=J1">'
                            f'<p class="clear-both mt-1">Started {months[m - 1]} {d}, {y} '
                            '<svg role="button"></svg></p></a>', url=url)
            f = dict(kw["data"])
            posts.append((path, f))
            st["day"] = (int(f["journal_entry[day]"]), int(f["journal_entry[month]"]), int(f["journal_entry[year]"]))
            return Resp(200, "")
        with mock.patch("requests.request", side_effect=fake):
            now = p.read_state("x")
            assert (now["status"] == "reading" and now["reading_since"] == "2026-10-26"
                    and "reading_since" in now["known"])
            p.set_status("x", "reading", sincebook)                # already reading: only the date changes
            (path, f), = posts
            assert (path == "/update-journal-entry-from-book" and f["_method"] == "patch"
                    and f["journal_entry_id"] == "J1")
            assert p.read_state("x")["reading_since"] == "2026-10-25"
            p.set_status("x", "reading", sincebook)
            assert len(posts) == 1
    # Pagebound: a book put on Current gets Hardcover's start, not today
    assert pb.status_payload("reading", None, None, "2026-10-25")["started_reading_at"] == pb.form_date("2026-10-25")
    was_finished = {"status": "finished", "started_reading_at": "01/01/2024"}
    assert pb.status_payload("reading", was_finished)["started_reading_at"] == pb.pb_date()


ALL = [test_storygraph_and_fable_list_a_books_editions, test_pagebound_editions_are_listed_and_picked,
       test_storygraph_adds_a_book_from_your_hardcover_edition,
       test_fable_adds_a_book_from_its_isbn,
       test_adding_a_missing_book, test_start_date_of_a_book_in_progress, test_pagebound_rating_taken_off,
       test_goodreads_keeps_its_form_token, test_goodreads_reads_a_books_shelves_from_its_editor,
       test_goodreads_blocked_my_books_stops_nothing_else,
       test_goodreads_blocked_search_stops_only_books_that_need_it,
       test_goodreads_favorites_shelf_that_does_not_exist_yet, test_matching, test_page_mapping, test_goodreads_helpers,
       test_goodreads_refresher_on_waf,
       test_goodreads_waf_challenge_waits_and_retries_the_same_request,
       test_goodreads_pauses_longer_and_ends_early,
       test_goodreads_book_page_falls_back_when_xml_stops_working,
       test_goodreads_searches_through_autocomplete,
       test_goodreads_refresher_accounts, test_profile_links, test_goodreads_cools_down_after_uncleared_waf,
       test_goodreads_pacing_and_reuse,
       test_goodreads_bootstraps_empty_cookie_from_refresher, test_goodreads_auth_failure_without_refresher,
       test_goodreads_writes_and_headers, test_goodreads_date_finished_flow, test_goodreads_finished_sessions_logic,
       test_storygraph_search_and_status_parsing, test_storygraph_edition_redirect_and_audio_refusal,
       test_storygraph_picks_the_right_edition, test_edition_problem_rules,
       test_goodreads_and_fable_refuse_wrong_editions,
       test_audiobook_books_get_audiobook_editions, test_state_keeps_audio_and_upgrades_old_databases,
       test_hardcover_edition_cleanup_and_set_edition,
       test_storygraph_writes, test_storygraph_form_roundtrip, test_storygraph_read_dates, test_fable_flow,
       test_pagebound_flow, test_pagebound_read_dates_go_on_the_read,
       test_pagebound_search_candidates, test_pagebound_link_from_url, test_env_overrides]

if __name__ == "__main__":
    for t in ALL:
        try:
            t()
        except Exception:
            print("FAILED:", t.__name__)
            raise
    print("provider tests passed")
