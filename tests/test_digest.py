import os
import sys
import tempfile
import time
from datetime import date, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import alerts, digest
from heliograph.hardcover import Book
from heliograph.providers.base import AuthError
from test_engine import make


def read(title, finished, rating=None):
    return {"started_at": None, "finished_at": finished, "edition": {},
            "user_book": {"rating": rating, "book": {"id": hash(title) % 1000, "title": title,
                                                     "contributions": [{"contribution": None,
                                                                        "author": {"name": "A. Writer"}}]}}}


def engine(tmp):
    hc, p, eng = make(tmp)
    hc.user_id = 7
    progress = [{"metadata": {"progress_pages_was": 10, "progress_pages": 60}},       # a book you didn't finish
                {"metadata": {"progress_pages_was": 60, "progress_pages": 90}},
                {"metadata": {"progress_pages_was": 300, "progress_pages": 0}},       # a reread starting: no count
                {"metadata": {"pages_delta": 20}},                                     # only the step is known
                {"metadata": {"progress_seconds_was": 100, "progress_seconds": 900}}]  # an audiobook without pages

    def q(query, v):
        if "user_book_reads" in query:
            return {"user_book_reads": [read("Dune", "2026-12-08", 4.5), read("Emma", "2026-12-10")]}
        if "reading_journals" in query:
            return {"reading_journals": progress}
        return {"goals": []}
    hc._q = q
    eng.hc = lambda: hc
    eng.bo_stuck = []
    eng.config["alerts"].update(ntfy_url="https://ntfy.example/t", weekly_digest=True, digest_day="thursday")
    return hc, p, eng


def test_when_it_is_due():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = engine(tmp)
        cfg, st = eng.config["alerts"], eng.state
        thu_evening = datetime(2026, 12, 10, 18, 5)                   # a Thursday
        assert digest.due(cfg, st, thu_evening)
        assert not digest.due(cfg, st, datetime(2026, 12, 10, 17, 59))    # before 6 pm
        assert not digest.due(cfg, st, datetime(2026, 12, 11, 19, 0))     # Friday
        st.set(digest.SENT_KEY, "2026-12-10")
        assert not digest.due(cfg, st, datetime(2026, 12, 10, 21, 0))     # already sent today
        assert digest.due(cfg, st, datetime(2026, 12, 17, 18, 0))         # next week
        cfg["weekly_digest"] = False
        assert not digest.due(cfg, st, datetime(2026, 12, 17, 18, 0))


def test_what_it_says():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = engine(tmp)
        eng.state.upsert_book(Book(1, "Carl", status="reading", pages=40, total_pages=100), time.time())
        now = time.time()
        for kind in ("status", "progress", "progress"):
            eng.state.add_history(1, "goodreads", kind, "x", now)
        eng.state.add_history(1, "goodreads", "error", "failed: 503", now)
        eng.state.add_history(1, "goodreads", "status", "old", now - 30 * 86400)   # last month: not counted
        alerts.note_auth(eng.state, "goodreads", AuthError("cookie expired"))
        eng.config["alerts"]["after_minutes"] = 0
        with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="")):
            alerts.check(eng)
        title, msg = digest.compose(eng, date(2026, 12, 10))
        assert title == "Your week in books: 2 finished"
        assert msg.startswith("Dec 4 – Dec 10\n")
        assert "• Dune by A. Writer ★4.5" in msg and "• Emma by A. Writer\n" in msg
        assert "Reading now:\n• Carl — 40%" in msg
        assert "Pages read: 100" in msg                    # from your progress, finished or not
        assert "Sent to your services this week: 3 update(s) (Fake 3)" in msg and "Failures this week: 1 book(s)" in msg
        assert "Needs you: Fake: login failing" in msg
        # the email version: the same facts, drawn as tiles, covers, bars and chips
        html = digest.html(digest.build(eng, date(2026, 12, 10)))
        for bit in ("Your week in books: 2 finished", "Dec 4 – Dec 10", "Dune", "A. Writer", "★ 4.5", "Carl",
                    "40%", "Fake <b>3</b>", "Needs you: Fake: login failing", ">updates sent<",
                    ">100<", "Sent to your services"):
            assert bit in html, bit
        # with Heliograph's address known (where you last opened it) and slugs, the parts link where they say
        eng.state.set("app_url", "https://helio.example")
        d = digest.build(eng, date(2026, 12, 10))
        d["slugs"] = {7: "dune"}
        d["finished"][0]["book_id"] = 7
        d["homes"] = {"Fake": "https://fake.example/me"}
        html = digest.html(d)
        for url in ('href="https://hardcover.app/books/dune"', 'href="https://fake.example/me"',
                    'href="https://helio.example/?tab=reading"' if d["goal"] else 'href="https://helio.example/"',
                    'href="https://helio.example/?tab=tools&amp;sub=log"',
                    'href="https://helio.example/?tab=settings&amp;sec=alerts"'):
            assert url in html, url
        eng.config["alerts"]["app_url"] = "https://mine.example/"            # your own address wins
        assert alerts.app_url(eng) == "https://mine.example"
        # Hardcover away: the rest still goes out
        hc._q = mock.Mock(side_effect=RuntimeError("down"))
        title, msg = digest.compose(eng, date(2026, 12, 10))
        assert title == "Your week in books" and "Hardcover couldn't be reached" in msg and "Reading now" in msg


def test_sent_once_a_week_after_a_sync():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = engine(tmp)
        with mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="")) as post:
            assert digest.maybe_send(eng, datetime(2026, 12, 10, 18, 30))
            assert not digest.maybe_send(eng, datetime(2026, 12, 10, 19, 30))
        assert post.call_count == 1 and post.call_args[1]["json"]["title"] == "Your week in books: 2 finished"
        assert post.call_args[1]["json"]["tags"] == ["books"] and post.call_args[1]["json"]["priority"] == 3
        # the sync cycle sends it when it's due
        eng.state.set(digest.SENT_KEY, "")
        hc.fetch_updated_since = lambda ts: []
        hc.fetch_reading = lambda: []
        with (mock.patch("heliograph.digest.datetime") as dt,
              mock.patch("requests.post", return_value=mock.Mock(status_code=200, text="")) as post):
            dt.now.return_value = datetime(2026, 12, 10, 18, 30)
            eng.run_once()
        assert [c[1]["json"]["title"] for c in post.call_args_list] == ["Your week in books: 2 finished"]


if __name__ == "__main__":
    for t in (test_when_it_is_due, test_what_it_says, test_sent_once_a_week_after_a_sync):
        t()
    print("digest tests passed")
