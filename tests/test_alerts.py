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


if __name__ == "__main__":
    for t in (test_delivery_by_ntfy_webhook_and_email, test_each_channel_used_for_what_you_pick,
              test_a_channel_turned_off_sends_nothing_and_keeps_its_settings,
              test_login_alert_waits_then_is_sent_once_and_fixed_once,
              test_a_blip_that_clears_itself_never_alerts, test_failing_books_and_bookorbit_and_nothing_set_up,
              test_the_sync_cycle_records_logins_and_checks_for_problems, test_dry_run_sends_nothing):
        t()
    print("alerts tests passed")
