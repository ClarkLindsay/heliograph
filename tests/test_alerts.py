import json
import os
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph import alerts
from heliograph.engine import Engine
from heliograph.hardcover import Book
from heliograph.providers.base import AuthError, BotCheck
from heliograph.state import State
from test_engine import make


class Sent:
    """Catches what goes out by ntfy and webhook."""
    def __init__(self):
        self.posts = []

    def __call__(self, url, **kw):
        self.posts.append((url, kw.get("json"), kw.get("headers") or {}))
        return mock.Mock(status_code=200, text="ok")


def with_ntfy(eng, after=15):
    eng.config["alerts"].update(ntfy_url="https://ntfy.example/my-topic", ntfy_token="TK", after_minutes=after)


def test_delivery_by_ntfy_webhook_and_email():
    cfg = {"ntfy_url": "https://ntfy.example/sub/path/my-topic", "ntfy_token": "TK",
           "webhook_url": "https://hooks.example/x", "email_to": "me@example.org", "smtp_host": "mail.example",
           "smtp_port": 587, "smtp_security": "starttls", "smtp_user": "u", "smtp_password": "pw", "smtp_from": ""}
    assert alerts.channels(cfg) == ["ntfy", "webhook", "email"]
    assert alerts.channels({"email_to": "me@example.org"}) == []          # email needs a server too
    sent, smtp = Sent(), mock.MagicMock()
    with mock.patch("requests.post", side_effect=sent), mock.patch("smtplib.SMTP", return_value=smtp):
        assert alerts.send(cfg, "Goodreads: login failing", "café ✓") == {"ntfy": None, "webhook": None,
                                                                         "email": None}
    (u1, j1, h1), (u2, j2, _) = sent.posts
    # ntfy's JSON publishing goes to the server root (any path before the topic kept), with the topic inside
    assert u1 == "https://ntfy.example/sub/path/" and j1["topic"] == "my-topic" and h1["Authorization"] == "Bearer TK"
    assert j1["title"] == "Goodreads: login failing" and j1["message"] == "café ✓" and j1["priority"] == 4
    assert u2 == "https://hooks.example/x" and j2["text"].startswith("Goodreads: login failing\n") and j2["content"]
    inner = smtp
    inner.starttls.assert_called_once()
    inner.login.assert_called_once_with("u", "pw")
    msg = inner.send_message.call_args[0][0]
    assert msg["Subject"] == "Heliograph: Goodreads: login failing" and msg["To"] == "me@example.org"
    # text for apps that want it, and HTML in the app's look with the icon attached inline (no remote picture)
    assert "café ✓" in msg.get_body(("plain",)).get_content()
    page = msg.get_body(("html",))
    html = page.get_content()
    assert "Goodreads: login failing" in html and "café ✓" in html and "⚠ Needs you" in html
    assert "cid:heliograph-logo" in html and "prefers-color-scheme:dark" in html
    logo = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert len(logo) == 1 and logo[0]["Content-ID"] == "<heliograph-logo>" and logo[0].get_content()[:4] == b"\x89PNG"
    # what goes in is escaped
    with mock.patch("smtplib.SMTP", return_value=smtp):
        alerts.send({k: v for k, v in cfg.items() if k.startswith(("smtp", "email"))}, "<b>x</b>", "a & <i>b</i>")
    html = smtp.send_message.call_args[0][0].get_body(("html",)).get_content()
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "a &amp; &lt;i&gt;b&lt;/i&gt;" in html and "<i>b</i>" not in html
    # one channel failing never stops the others, and says why
    with mock.patch("requests.post", side_effect=OSError("no route")), mock.patch("smtplib.SMTP", return_value=smtp):
        res = alerts.send(cfg, "t", "m")
    assert res["ntfy"] == "no route" and res["webhook"] == "no route" and res["email"] is None
    assert "topic" in alerts.send({"ntfy_url": "https://ntfy.example/"}, "t", "m")["ntfy"]


def test_each_channel_used_for_what_you_pick():
    cfg = {"ntfy_url": "https://ntfy.example/t", "email_to": "me@example.org", "smtp_host": "mail.example",
           "ntfy_for": "alerts", "email_for": "digest"}
    assert alerts.channels(cfg) == ["ntfy", "email"]
    assert alerts.channels(cfg, "alerts") == ["ntfy"] and alerts.channels(cfg, "digest") == ["email"]
    assert alerts.channels({"ntfy_url": "https://ntfy.example/t"}, "digest") == ["ntfy"]     # unset: both
    with mock.patch("requests.post", side_effect=Sent()), mock.patch("smtplib.SMTP", return_value=mock.MagicMock()):
        assert list(alerts.send(cfg, "t", "m")) == ["ntfy"]                      # a problem: ntfy only
        assert list(alerts.send(cfg, "t", "m", fixed=True)) == ["ntfy"]
        assert list(alerts.send(cfg, "t", "m", level="digest")) == ["email"]
        assert list(alerts.send(cfg, "t", "m", level="test")) == ["ntfy", "email"]   # the test tries them all
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.bo_stuck = []
        eng.config["alerts"].update(ntfy_url="https://ntfy.example/t", ntfy_for="digest", after_minutes=0)
        alerts.note_auth(eng.state, "goodreads", BotCheck("WAF challenge", "Open My Books."))
        title, msg = alerts.problems(eng)[0]["login:goodreads"]                   # says what to do, not "login failing"
        assert title == "Fake: browser check needed" and "Open My Books." in msg
        alerts.note_auth(eng.state, "goodreads", AuthError("cookie expired"))
        with mock.patch("requests.post", side_effect=Sent()) as post:
            assert alerts.check(eng, now=1_000_000) == [] and not post.called     # no channel takes alerts


def test_a_channel_turned_off_sends_nothing_and_keeps_its_settings():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.bo_stuck = []
        cfg = eng.config["alerts"]
        cfg.update(ntfy_url="https://ntfy.example/t", ntfy_token="tk", ntfy_for="off", after_minutes=0)
        alerts.note_auth(eng.state, "goodreads", AuthError("cookie expired"))
        with mock.patch("requests.post", side_effect=Sent()) as post:
            assert alerts.check(eng, now=1_000_000) == []
            assert alerts.send(cfg, "t", "m", level="test") == {} and alerts.send(cfg, "t", "m", level="digest") == {}
            assert not post.called and alerts.active(eng)                        # still listed on Home
            cfg["ntfy_for"] = "all"                                              # back on: what's still wrong is sent
            assert alerts.check(eng, now=1_000_300) == [("Fake: login failing", False)]
        assert cfg["ntfy_url"] == "https://ntfy.example/t" and cfg["ntfy_token"] == "tk"


def test_login_alert_waits_then_is_sent_once_and_fixed_once():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.bo_stuck = []
        with_ntfy(eng)
        alerts.note_auth(eng.state, "goodreads", AuthError("cookie expired"))
        sent, t0 = Sent(), 1_000_000
        with mock.patch("requests.post", side_effect=sent):
            assert alerts.check(eng, now=t0) == []                     # not yet: it may clear itself
            assert alerts.check(eng, now=t0 + 14 * 60) == []
            assert alerts.check(eng, now=t0 + 15 * 60) == [("Fake: login failing", False)]
            assert alerts.check(eng, now=t0 + 30 * 60) == []           # once, not every cycle
            assert "cookie expired" in sent.posts[0][1]["message"]
            # a restart (a new engine on the same state) neither repeats it nor calls it fixed
            eng2 = Engine(eng.config, [p], State(os.path.join(tmp, "s.db")), eng.log, hardcover=hc)
            eng2.bo_stuck = []
            assert alerts.check(eng2, now=t0 + 40 * 60) == []
            alerts.note_auth(eng2.state, "goodreads", None)
            assert alerts.check(eng2, now=t0 + 45 * 60) == [("Fixed: Fake: login failing", True)]
            assert alerts.check(eng2, now=t0 + 50 * 60) == []
        assert len(sent.posts) == 2 and sent.posts[1][1]["priority"] == 3
        assert alerts.load(eng2.state) == {}


def test_a_blip_that_clears_itself_never_alerts():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.bo_stuck = []
        with_ntfy(eng)
        sent = Sent()
        with mock.patch("requests.post", side_effect=sent):
            alerts.note_auth(eng.state, "goodreads", AuthError("timeout"))
            alerts.check(eng, now=1000)
            alerts.note_auth(eng.state, "goodreads", None)
            assert alerts.check(eng, now=1000 + 20 * 60) == []         # gone before it was ever sent: no "fixed"
        assert sent.posts == []


def test_failing_books_and_bookorbit_and_nothing_set_up():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.config["alerts"]["after_minutes"] = 0
        eng.bo_stuck = None
        for i in range(1, 8):
            eng.state.upsert_book(Book(i, f"Book {i}", status="reading"), time.time())
            eng.state.save_link(i, "goodreads", remote_id=f"R{i}", error="500 from Goodreads", error_at=time.time())
        now, unknown = alerts.problems(eng)
        assert "bookorbit:stuck" in unknown and "bookorbit:stuck" not in now      # not checked yet: carried over
        title, message = now["books:goodreads"]
        assert title == "Fake: 7 book(s) keep failing" and "• Book 1: 500 from Goodreads" in message
        assert "…and 2 more" in message
        # a failing login says it once, not once per book as well
        alerts.note_auth(eng.state, "goodreads", AuthError("signed out"))
        assert set(alerts.problems(eng)[0]) == {"login:goodreads"}
        eng.config["alerts"]["failing_books"] = False
        alerts.note_auth(eng.state, "goodreads", None)
        assert alerts.problems(eng)[0] == {}
        eng.bo_stuck = [{"title": "Dune", "bookorbit": 40, "hardcover": 10}]
        assert "“Dune”" in alerts.problems(eng)[0]["bookorbit:stuck"][1]
        # nothing set up: problems are still tracked (the Dashboard shows them) but nothing is sent
        with mock.patch("requests.post") as post:
            assert alerts.check(eng) == [] and not post.called
        assert [a["title"] for a in alerts.active(eng)] == ["BookOrbit: progress isn't reaching Hardcover (1 book(s))"]
        # a disabled service's old login failure isn't a problem
        alerts.note_auth(eng.state, "goodreads", AuthError("x"))
        p.cfg["enabled"] = False
        assert "login:goodreads" not in alerts.problems(eng)[0]


def test_the_sync_cycle_records_logins_and_checks_for_problems():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        with_ntfy(eng, after=0)
        hc.lib[1] = Book(1, "Old", status="reading", pages=10, total_pages=100)
        sent = Sent()
        with mock.patch("requests.post", side_effect=sent):
            eng.run_once()                                       # baseline
            hc.lib[2] = Book(2, "New", status="reading", pages=5, total_pages=200)
            p.fail = AuthError("Goodreads signed you out")
            eng.run_once()
            assert json.loads(eng.state.get("auth_failed")) == {"goodreads": "Goodreads signed you out"}
            assert [j["title"] for _, j, _ in sent.posts] == ["Fake: login failing"]
            p.fail = None
            eng.run_once()                                       # the retry works: its login is fine again
            assert alerts.auth_failures(eng.state) == {}
            assert [j["title"] for _, j, _ in sent.posts][-1] == "Fixed: Fake: login failing"
            # Hardcover itself failing stops the whole sync
            hc.fetch_updated_since = mock.Mock(side_effect=RuntimeError("Hardcover: 401 token rejected"))
            try:
                eng.run_once()
            except RuntimeError:
                pass
            assert sent.posts[-1][1]["title"] == "Syncing has stopped"
            assert "401 token rejected" in sent.posts[-1][1]["message"]


def test_dry_run_sends_nothing():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, dry=True)
        with_ntfy(eng, after=0)
        hc.lib[1] = Book(1, "Old", status="reading", pages=10, total_pages=100)
        p.fail = AuthError("signed out")
        with mock.patch("requests.post") as post:
            eng.run_once()
            eng.run_once()
        assert not post.called and eng.state.get("auth_failed") is None


class Resp:
    def __init__(self, status=200, text="", headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}
        self.url, self.history, self.cookies, self.content = "", [], {}, text.encode()

    def json(self):
        return json.loads(self.text)


CHALLENGE = Resp(403, "<title>Just a moment...</title>", {"cf-mitigated": "challenge"})


def test_every_service_behind_cloudflare_says_so_and_is_left_alone():
    from heliograph.config import Config
    from heliograph.providers import fable, librarything, pagebound, storygraph
    from heliograph.providers.base import is_challenge
    assert is_challenge(CHALLENGE) and is_challenge(Resp(503, "x cf_chl_opt x"))
    assert not is_challenge(Resp(403, "Forbidden")) and not is_challenge(Resp(200, "Just a moment... (a novel)"))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        far = time.time() + 9e6
        cfg["storygraph"].update(session_cookie="S", remember_user_token="R")
        cfg["librarything"]["session_cookie"] = "cookie_userid=u; cookie_usernum=1; cookie_userchecksum=c"
        cfg["fable"].update(id_token="t", refresh_token="r", token_expires_at=far, expires_at=far)
        cfg["pagebound"].update(id_token="t", refresh_token="r", api_token="a", token_expires_at=far)
        log = mock.Mock()
        for p, ask in ((storygraph.StoryGraph(cfg, log), lambda p: p._req("GET", "/books/x")),
                       (librarything.LibraryThing(cfg, log), lambda p: p._req("/home")),
                       (fable.Fable(cfg, log), lambda p: p._req("/x")),
                       (pagebound.Pagebound(cfg, log), lambda p: p._req("/x"))):
            p._ensure_token = p._ensure = lambda **kw: None         # signed in already
            with mock.patch("requests.request", return_value=CHALLENGE) as asked:
                for _ in range(3):                              # asked once, then left alone
                    try:
                        ask(p)
                        assert False, p.label
                    except BotCheck as e:
                        assert e.blocked and p.label in str(e) and "Cloudflare" in str(e), e
                assert asked.call_count == 1 and p.resting(), (p.label, asked.call_count)
                first = p._paused_until
                p._paused_until = 0                             # the pause ran out, still blocked: a longer one
                try:
                    ask(p)
                    assert False
                except BotCheck:
                    pass
                assert p._paused_until > first + 20 * 60
                p.try_now()                                     # Test login asks at once
                assert not p.resting()


def test_storygraph_restricting_access_stops_heliograph_until_you_test_the_login():
    from heliograph.config import Config
    from heliograph.providers import storygraph
    from heliograph.state import State
    page = Resp(403, "<title>Access restricted</title> Unusual activity detected")

    def ask(p):
        try:
            p._req("GET", "/books/x")
        except BotCheck as e:
            return e

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, state = Config(os.path.join(tmp, "c.json")), State(os.path.join(tmp, "s.db"))
        cfg["storygraph"].update(session_cookie="S", remember_user_token="R")

        def start():
            p = storygraph.StoryGraph(cfg, mock.Mock())
            p.state = state
            return p
        p = start()
        with mock.patch("requests.request", return_value=page) as asked:
            for _ in range(3):
                e = ask(p)
                assert e.blocked and "restricted" in str(e) and "Test login" in e.todo
            p = start()                                         # a restart doesn't knock again either
            assert ask(p) and p.resting() and asked.call_count == 1
            p.try_now()
            assert ask(p) and p.resting() and asked.call_count == 2
        with mock.patch("requests.request", return_value=Resp(200, "ok")) as asked:
            assert ask(p) and not asked.called
            p.try_now()
            assert ask(p) is None and not p.resting() and not start().resting()


def test_storygraph_is_told_who_is_asking():
    from heliograph import __version__
    from heliograph.config import Config
    from heliograph.providers import storygraph
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["storygraph"].update(session_cookie="S", remember_user_token="R")
        p = storygraph.StoryGraph(cfg, mock.Mock())
        with mock.patch("requests.request", return_value=Resp(200, "ok")) as asked:
            p._req("GET", "/")
        h = asked.call_args.kwargs["headers"]
        assert h["User-Agent"] == f"Heliograph/{__version__}"           # its own name, never a browser's
        assert not any(k.startswith("Sec-") for k in h), h


def test_a_service_that_blocks_heliograph_is_one_clear_alert_and_nothing_is_lost():
    from heliograph import engine as eng_mod
    from datetime import datetime, timedelta, timezone
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.bo_stuck = []
        with_ntfy(eng, after=0)
        hc.lib[1] = Book(1, "Dune", status="reading", pages=10, total_pages=100)
        eng.run_once()
        sent, lines = Sent(), []
        eng.log = mock.Mock(info=lambda m, *a, **k: lines.append(m % a))
        with mock.patch("requests.post", side_effect=sent):
            hc.lib[1].pages = 50
            p.fail = BotCheck("Fake is showing a browser check (Cloudflare)", "Nothing to do.", blocked=True)
            eng.run_once()
            assert [j["title"] for _, j, _ in sent.posts] == ["Fake is blocking Heliograph"]
            assert not any("progress" in x for x in lines), lines          # not said to be sent when it wasn't
            # a month on, the sync still holds its place for that service
            old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            eng.state.set("last_poll", old)
            eng.run_once()
            assert eng.state.get("last_poll") == old
            assert len(sent.posts) == 1                                     # said once
            p.fail = None
            eng.run_once()
            assert ("progress", "R1", 50, 300) in p.calls and any("progress p.50/100" in x for x in lines)
            assert sent.posts[-1][1]["title"] == "Fixed: Fake is blocking Heliograph"
            assert eng.state.get("last_poll") != old
            # one book failing for a week doesn't hold the rest up for ever
            hc.lib[1].pages, p.fail = 60, RuntimeError("500")
            eng.state.set("last_poll", old)
            eng.run_once()
            assert eng.state.get("last_poll") != old and eng_mod.MAX_CURSOR_HOLD < eng_mod.MAX_SERVICE_HOLD


def test_a_service_going_down_doesnt_call_its_failing_books_fixed():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.bo_stuck = []
        with_ntfy(eng, after=0)
        eng.state.upsert_book(Book(1, "Dune", status="reading"), time.time())
        eng.state.save_link(1, "goodreads", remote_id="R1", error="HTTP 403", error_at=time.time())
        with mock.patch("requests.post", side_effect=Sent()):
            assert alerts.check(eng) == [("Fake: 1 book(s) keep failing", False)]
            alerts.note_auth(eng.state, "goodreads", BotCheck("a check", blocked=True))
            assert alerts.check(eng) == [("Fake is blocking Heliograph", False)]
            alerts.note_auth(eng.state, "goodreads", None)
            eng.state.save_link(1, "goodreads", error=None)
            assert sorted(alerts.check(eng)) == [("Fixed: Fake is blocking Heliograph", True),
                                                 ("Fixed: Fake: 1 book(s) keep failing", True)]


def test_a_failed_login_is_only_fixed_once_the_service_answers():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "Dune", status="want")
        eng.run_once()
        alerts.note_auth(eng.state, "goodreads", AuthError("signed out"))
        p.check_auth = mock.Mock(side_effect=AuthError("still signed out"))
        eng.run_once()                                       # nothing to send there: that alone proves nothing
        assert alerts.auth_failures(eng.state) == {"goodreads": "still signed out"}
        p.check_auth = mock.Mock(side_effect=OSError("no answer"))
        eng.run_once()
        assert "goodreads" in alerts.auth_failures(eng.state)
        p.resting = lambda: True                             # being left alone: not even asked
        p.check_auth = mock.Mock(return_value="OK")
        eng.run_once()
        assert not p.check_auth.called and "goodreads" in alerts.auth_failures(eng.state)
        p.resting = lambda: False
        eng.run_once()
        assert alerts.auth_failures(eng.state) == {}


def test_jobs_beside_the_sync_that_keep_failing():
    """Each job of run_once, made to fail: every one of them must end up in an alert."""
    where = {"bo_ratings": "bookorbit_from_hardcover", "bo_reviews": "bookorbit_reviews_to_hardcover",
             "removed": "check_removed", "bo_progress": "bookorbit_check_progress", "lists": "sync_owned",
             "bo_owned": "bookorbit_owned_auto", "bo_shelves": "bookorbit_shelves_auto"}
    for name, method in list(where.items()) + [("notes", "notes.sync"), ("bo_want", "wantlist.maybe_run")]:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            hc, p, eng = make(tmp)
            eng.run_once()
            target = f"heliograph.{method}" if "." in method else None
            boom = (mock.patch(target, side_effect=OSError("boom")) if target
                    else mock.patch.object(eng, method, side_effect=OSError("boom")))
            key = "jobs:bookorbit" if alerts.JOBS[name][1] else "jobs:other"
            with boom:
                eng.run_once()
                assert key not in alerts.problems(eng)[0], name            # once may be a blip
                eng.run_once()
            assert alerts.JOBS[name][0] + ": boom" in alerts.problems(eng)[0][key][1], name
            alerts.note_job(eng.state, name, None)                         # not due yet, so it proves nothing
            assert key in alerts.problems(eng)[0], name
            alerts.note_job(eng.state, name, None, now=time.time() + alerts.JOB_RETRY + 1)
            assert key not in alerts.problems(eng)[0], name
    assert set(where) | {"notes", "bo_want", "bo_ebooks"} == set(alerts.JOBS)      # a new job needs a case here


def test_ratings_missed_while_bookorbit_was_away_are_copied_later():
    from test_bookorbit import owned_setup
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        dune = Book(10, "Dune", status="read", rating=4.0, slug="dune", book_id=7)
        eng, hc, gr, sg, plain = owned_setup(tmp, [dune])
        eng.config["bookorbit"]["from_hardcover"] = True
        eng.state.set("bookorbit_from_hc_done", "1")
        client = mock.Mock()
        client.books.side_effect = ConnectionError("away")
        client.hardcover_settings.return_value = {"enabled": False}
        client.version.return_value = (3, 12, 0)
        eng.bookorbit = lambda: client
        eng.state.set("bookorbit_retry_at", str(time.time()))
        try:
            eng.bookorbit_from_hardcover([dune])
            assert False
        except ConnectionError:
            pass
        client.books.side_effect = None
        client.books.return_value = [{"id": 1, "title": "Dune", "hardcoverId": "dune", "rating": None}]
        eng.bookorbit_from_hardcover([])                         # the book is no longer in this cycle, and not due yet
        assert not client.set_rating.called and eng.state.get("bookorbit_from_hc_missed") == "1"
        eng.state.set("bookorbit_retry_at", "0")                 # an hour later
        eng.bookorbit_from_hardcover([])
        client.set_rating.assert_called_once_with(1, 4)
        assert not eng.state.get("bookorbit_from_hc_missed")


def test_books_that_cant_be_marked_notes_and_removals():
    from test_bookorbit import owned_setup, wait
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, hc, gr, sg, plain = owned_setup(tmp, [Book(10, "Dune", status="want", book_id=7)], owned=[7])
        eng.state.save_link(10, "goodreads", remote_id="G10")
        gr.fail = RuntimeError("it isn't on your shelves")

        def run():
            eng.state.set("owned_failed", "{}")                  # as if the six hours were over
            eng.sync_owned()
            wait(eng, "_owned_thread")
        run()
        assert "marks:goodreads" not in alerts.problems(eng)[0]
        eng.sync_owned()                                         # waiting its six hours: kept, not counted again
        wait(eng, "_owned_thread")
        assert "marks:goodreads" not in alerts.problems(eng)[0]
        run()
        title, message = alerts.problems(eng)[0]["marks:goodreads"]
        assert title.startswith("Goodreads: 1 book(s)") and "“Dune”. it isn't on your shelves" in message, message
        eng.state.save_link(10, "goodreads", skip=1)             # you skipped it there: no longer a problem
        assert "marks:goodreads" not in alerts.problems(eng)[0]
        eng.state.save_link(10, "goodreads", skip=0)
        gr.fail = None
        run()
        assert "marks:goodreads" not in alerts.problems(eng)[0]
        late = {"to": ["goodreads"], "since": time.time() - 2 * 86400, "error": "Goodreads, 'Dune': 500"}
        eng.state.set("notes_queue", json.dumps([late, dict(late, since=time.time())]))
        eng.state.set("removal_pending", "[1, 2, 3]")
        now = alerts.problems(eng)[0]
        assert now["notes"][0].startswith("1 note(s)") and now["removals"][0].startswith("3 books")


if __name__ == "__main__":
    for t in (test_delivery_by_ntfy_webhook_and_email, test_each_channel_used_for_what_you_pick,
              test_a_channel_turned_off_sends_nothing_and_keeps_its_settings,
              test_login_alert_waits_then_is_sent_once_and_fixed_once,
              test_a_blip_that_clears_itself_never_alerts, test_failing_books_and_bookorbit_and_nothing_set_up,
              test_the_sync_cycle_records_logins_and_checks_for_problems, test_dry_run_sends_nothing,
              test_every_service_behind_cloudflare_says_so_and_is_left_alone, test_storygraph_is_told_who_is_asking,
              test_storygraph_restricting_access_stops_heliograph_until_you_test_the_login,
              test_a_service_that_blocks_heliograph_is_one_clear_alert_and_nothing_is_lost,
              test_a_service_going_down_doesnt_call_its_failing_books_fixed,
              test_a_failed_login_is_only_fixed_once_the_service_answers, test_jobs_beside_the_sync_that_keep_failing,
              test_ratings_missed_while_bookorbit_was_away_are_copied_later,
              test_books_that_cant_be_marked_notes_and_removals):
        t()
    print("alerts tests passed")
