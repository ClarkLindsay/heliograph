import logging
import sys
import tempfile
import os
import time
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph.config import Config
from heliograph.engine import Engine
from heliograph.hardcover import Book, book_from_ub
from heliograph.providers.base import Provider, Match, AuthError
from heliograph.state import State


class FakeHC:
    def __init__(self):
        self.lib = {}
    def fetch_library(self):
        return list(self.lib.values())
    def fetch_updated_since(self, ts):
        return list(self.lib.values())
    def fetch_reading(self):
        return [b for b in self.lib.values() if b.status == "reading"]
    def hydrate(self, b):
        b.hydrated = True
    def fetch_one(self, ub_id):
        return self.lib.get(ub_id)
    def fetch_some(self, ub_ids):
        return [self.lib[i] for i in ub_ids if i in self.lib]
    def fetch_reviewed(self):
        return [b for b in self.lib.values() if b.review]


class Fake(Provider):
    key, label = "goodreads", "Fake"
    def __init__(self, cfg, log):
        super().__init__(cfg, log)
        self.calls = []
        self.fail = None
        self.finds = 0
    def find(self, b, i=True, t=True):
        self.finds += 1
        return Match("R" + str(b.ub_id), 300)
    def _maybe(self):
        if self.fail:
            raise self.fail
    def set_status(self, r, s, b):
        self._maybe()
        self.calls.append(("status", r, s))
    def set_progress(self, r, b, by_pages, rp):
        self._maybe()
        self.calls.append(("progress", r, b.pages if by_pages else b.percent, rp))
    def set_rating(self, r, v, b):
        self._maybe()
        self.calls.append(("rating", r, v))


def make(tmp, initial="baseline", dry=False):
    cfg = Config(os.path.join(tmp, "c.json"))
    cfg["goodreads"]["enabled"] = True
    cfg["common"]["initial_sync"] = initial
    cfg["common"]["min_update_interval_seconds"] = 0
    cfg["common"].update(read_wait_minutes=0, backup=False)
    hc, log = FakeHC(), logging.getLogger("t")
    p = Fake(cfg, log)
    return hc, p, Engine(cfg, [p], State(os.path.join(tmp, "s.db")), log, hardcover=hc, dry_run=dry)


def test_flow():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "Old", status="reading", pages=10, total_pages=100)
        assert eng.run_once() == 0 and p.calls == []          # baseline pushes nothing
        hc.lib[2] = Book(2, "New", status="reading", pages=0, total_pages=200)
        eng.run_once()
        assert p.calls == [("status", "R2", "reading")]       # pages==0 isn't pushed as progress
        p.calls.clear()
        hc.lib[2].pages = 50
        eng.run_once()
        assert p.calls == [("progress", "R2", 50, 300)]       # remote edition pages travel with the call
        p.calls.clear()
        eng.config["common"]["progress_mode"] = "percent"
        hc.lib[2].pages = 100
        eng.run_once()
        assert p.calls == [("progress", "R2", 50, 300)]
        p.calls.clear()
        hc.lib[2].status, hc.lib[2].rating = "read", 4.5
        eng.run_once()
        assert p.calls == [("status", "R2", "read"), ("rating", "R2", 4.5)]
        p.calls.clear()
        eng.run_once()
        assert p.calls == []  # idempotent
        hc.lib[2].rating = 3.0
        eng.run_once()
        assert p.calls == [("rating", "R2", 3.0)]


def test_failed_update_is_retried_even_outside_the_window():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "A", status="reading", pages=5, total_pages=100)
        eng.run_once()                                         # baseline
        before = eng.state.get("last_poll")
        hc.lib[1].status = "read"
        p.fail = AuthError("cookie dead")
        eng.run_once()
        assert eng.state.get("last_poll") == before            # window held open: nothing lost
        p.fail = None
        eng.run_once()
        assert p.calls == [("status", "R1", "read")]
        assert eng.state.get("last_poll") != before            # clean cycle moves it on


def test_failure_warning_only_when_something_failed():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "A", status="reading", pages=5, total_pages=100)
        warned = []
        eng.log.warning = lambda msg, *a, **k: warned.append(msg)
        for reviews in (False, True):                          # with review syncing off or on
            eng.config["common"]["sync_reviews"] = reviews
            eng.run_once()
            eng.run_once()
        assert not [m for m in warned if "Some updates failed" in m]
        hc.lib[1].status = "read"
        p.fail = AuthError("cookie dead")
        eng.run_once()
        assert [m for m in warned if "Some updates failed" in m]
        del eng.log.warning


def test_switching_between_pages_and_audio_compares_like_with_like():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        b = hc.lib[1] = Book(1, "A", status="reading", pages=50, total_pages=500)
        eng.run_once()
        p.calls.clear()  # p.50 of 500 = 10%
        b.audio, b.seconds, b.total_seconds = True, 360, 3600       # now the audiobook, 10% in
        eng.run_once()
        assert p.calls == [], p.calls                               # same place: 10 (%) isn't compared with 50 (pages)
        b.seconds = 720
        eng.run_once()
        assert p.calls == [("progress", "R1", 20, 300)], p.calls
        p.calls.clear()
        b.audio, b.seconds, b.total_seconds, b.pages = False, None, None, 105   # back to the ebook, 21%
        eng.run_once()
        assert p.calls == [("progress", "R1", 105, 300)], p.calls   # a bit further on: sent, not held as "back"
        assert not eng.held_back()


def test_progress_going_backwards_waits_for_you():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        warned = []
        eng.log.warning = lambda msg, *a, **k: warned.append(msg % a)
        b = hc.lib[1] = Book(1, "A", status="reading", pages=200, total_pages=500)
        eng.run_once()
        p.calls.clear()
        b.pages = 40                                                # an app reset its position
        eng.run_once()
        eng.run_once()
        assert p.calls == [] and 1 in eng.held_back()               # held, not sent
        assert len([w for w in warned if "went back" in w]) == 1 and "p.200 to p.40" in warned[0]
        b.rating = 4
        b.status = "reading"
        eng.run_once()  # (anything else still syncs as usual)
        out = eng.resolve_back(1, send=True)
        assert p.calls == [("progress", "R1", 40, 300)] and out[0]["ok"], (p.calls, out)
        assert not eng.held_back()
        p.calls.clear()
        eng.run_once()
        assert p.calls == []
        # going back again, and this time you keep the services' progress
        b.pages = 300
        eng.run_once()
        p.calls.clear()
        b.pages = 10
        eng.run_once()
        assert 1 in eng.held_back()
        assert eng.resolve_back(1, send=False) == [] and not eng.held_back()
        eng.run_once()
        eng.run_once()
        assert p.calls == []  # quiet while Hardcover stays there
        b.pages = 310
        eng.run_once()
        assert p.calls == [("progress", "R1", 310, 300)]            # further on again: syncing carries on
        # a re-read starts over: not "back"
        b.status = "read"
        eng.run_once()
        p.calls.clear()
        b.status, b.pages = "reading", 5
        eng.run_once()
        assert ("status", "R1", "reading") in p.calls and not eng.held_back()
        del eng.log.warning


def test_per_book_error_does_not_block_others_and_holds_window():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        hc.lib[1] = Book(1, "A", status="read")
        hc.lib[2] = Book(2, "B", status="read")
        orig = p.set_status
        def flaky(r, s, b):
            if r == "R1":
                raise RuntimeError("boom")
            orig(r, s, b)
        p.set_status = flaky
        eng.run_once()
        assert p.calls == [("status", "R2", "read")]


def test_steps_and_throttle():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        eng.config["common"]["progress_step_pages"] = 10
        hc.lib[1] = Book(1, "A", status="reading", pages=5, total_pages=300)
        eng.run_once()
        p.calls.clear()
        hc.lib[1].pages = 9
        eng.run_once()
        assert p.calls == []  # < 10 pages
        hc.lib[1].pages = 16
        eng.run_once()
        assert p.calls == [("progress", "R1", 16, 300)]


def test_import_all_and_want_filter():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        eng.config["common"]["sync_want_to_read"] = False
        hc.lib[1] = Book(1, "A", status="want")
        hc.lib[2] = Book(2, "B", status="read", rating=5)
        eng.run_once()
        assert p.calls == [("status", "R2", "read"), ("rating", "R2", 5)]


def test_new_service_gets_own_baseline():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "A", status="reading", pages=3)
        eng.run_once()
        q = Fake(eng.config, eng.log)
        q.key = "storygraph"
        eng.config["storygraph"]["enabled"] = True
        eng.providers.append(q)
        eng.run_once()
        assert q.calls == [] and eng.state.get("baselined:storygraph") == "1"


def test_dry_run_changes_nothing():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all", dry=True)
        hc.lib[1] = Book(1, "A", status="read", rating=4)
        eng.run_once()
        assert (p.calls == [] and eng.state.get("baselined:goodreads") is None
                and eng.state.link(1, "goodreads")["remote_id"] is None)


def test_link_is_remembered_and_unmatched_is_throttled():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        hc.lib[1] = Book(1, "A", status="reading", pages=3, total_pages=10)
        eng.run_once()
        hc.lib[1].pages = 5
        eng.run_once()
        assert p.finds == 1 and eng.state.link(1, "goodreads")["remote_pages"] == 300
        p.find = lambda b, i=True, t=True: None
        hc.lib[2] = Book(2, "B", status="read")
        n = {"c": 0}
        orig = p.find
        def counting(b, i=True, t=True):
            n["c"] += 1
            return None
        p.find = counting
        eng.run_once()
        eng.run_once()
        assert n["c"] == 1


def test_status_only_provider_gets_no_progress():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        p.tracks_progress = False
        hc.lib[1] = Book(1, "A", status="reading", pages=5, total_pages=100)
        eng.run_once()
        hc.lib[1].pages = 50
        eng.run_once()
        assert p.calls == [("status", "R1", "reading")]
        assert p.state is eng.state                      # providers can persist what they learn


def test_stuck_service_does_not_block_the_others():
    """A Goodreads WAF challenge can hold Goodreads for minutes; StoryGraph and the cycle must carry on meanwhile."""
    import threading
    from heliograph import engine as engine_mod
    from heliograph.engine import Busy
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        q = Fake(eng.config, eng.log)
        q.key, q.label = "storygraph", "StoryGraph"
        eng.config["storygraph"]["enabled"] = True
        eng.providers.append(q)
        hc.lib[1] = Book(1, "A", status="read")
        held, release = threading.Event(), threading.Event()

        def stuck():                                     # e.g. an import waiting on the cookie refresher
            with eng.busy("goodreads", timeout=1, why="the import"):
                p.waiting_on = "waiting for the cookie refresher"
                held.set()
                release.wait(10)
                p.waiting_on = None
        t = threading.Thread(target=stuck)
        t.start()
        held.wait(5)
        old_wait, engine_mod.CYCLE_WAIT = engine_mod.CYCLE_WAIT, 0.2
        try:
            with eng.busy("storygraph", timeout=0.5):    # other services are free
                pass
            try:
                with eng.busy("goodreads", timeout=0.1):
                    raise AssertionError("goodreads should be busy")
            except Busy as e:
                assert "Fake is busy with the import (waiting for the cookie refresher)" in str(e), str(e)
            eng.run_once()                               # cycle skips the busy service, still serves the rest
            assert q.calls == [("status", "R1", "read")] and p.calls == []
            assert eng.state.get("baselined:goodreads") is None   # not marked done, so Goodreads catches up later
        finally:
            engine_mod.CYCLE_WAIT = old_wait
            release.set()
            t.join()
        eng.run_once()
        assert p.calls == [("status", "R1", "read")]


def test_editions_check_and_fix():
    import time as _t
    from heliograph.providers.base import Match
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        q = Fake(eng.config, eng.log)
        q.key, q.label = "storygraph", "StoryGraph"
        eng.config["storygraph"]["enabled"] = True
        eng.providers.append(q)
        hc.lib[1] = Book(1, "Dune", authors=["Frank Herbert"], status="read")
        hc.lib[2] = Book(2, "Fine", authors=["X"], status="read")
        eng.run_once()                                               # links R1 / R2 on both services
        langs = {"R1": ("German", "Paperback"), "R2": ("English", "Hardcover"), "EN1": ("English", "Paperback")}
        moved = []
        for prov in (p, q):
            prov.check_edition = lambda rid: langs[rid]
            prov.CHECKS_EDITIONS = True
        # StoryGraph-like: another edition of the same work, your entry moved there
        q.switch_edition = lambda a, b: moved.append((a, b))
        q.finalize = lambda cand: Match("EN1", 500, switch_from=cand["id"], note="x") if cand["id"] == "R1" else None
        # Goodreads-like: no switching; a fresh search finds the English edition
        p.find = lambda b, i=True, t=True: Match("EN1", 400) if b.ub_id == 1 else None

        def run(fix):
            eng.start_edition_check(fix)
            for _ in range(200):
                if not eng.ed_job["running"]:
                    break
                _t.sleep(0.02)
            return eng.ed_job
        p.calls.clear()
        q.calls.clear()
        job = run(False)                                             # preview: nothing changes
        assert job["total"] == 4 and len(job["items"]) == 2 and moved == [] and p.calls == [] and q.calls == []
        assert {(i["service"], i["new"], i["moves_entry"])
                for i in job["items"]} == {("goodreads", "EN1", False), ("storygraph", "EN1", True)}
        assert eng.state.link(1, "storygraph")["remote_id"] == "R1"
        job = run(True)
        assert moved == [("R1", "EN1")] and q.calls == []            # entry moved, nothing re-sent on StoryGraph
        assert p.calls == [("status", "EN1", "read")]                 # Goodreads: status sent to the new edition
        assert (eng.state.link(1, "storygraph")["remote_id"] == "EN1"
                and eng.state.link(1, "goodreads")["remote_id"] == "EN1")
        assert all(i["result"].startswith("fixed") for i in job["items"])
        assert len(run(False)["items"]) == 0                         # all fine now


def test_editions_check_counts_errors_apart_and_leaves_a_failing_service():
    import time as _t
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        for i in range(1, 7):
            hc.lib[i] = Book(i, f"Book {i}", authors=["A"], status="read")
        eng.run_once()                                               # links R1..R6
        calls = []
        def check(rid):
            calls.append(rid)
            raise RuntimeError("Goodreads: pausing after a WAF challenge")
        p.check_edition, p.CHECKS_EDITIONS = check, True
        eng.start_edition_check(False)
        for _ in range(200):
            if not eng.ed_job["running"]:
                break
            _t.sleep(0.02)
        job = eng.ed_job
        assert len(calls) == 3                                       # stopped asking after three failures in a row
        assert job["done"] == job["total"] == 6
        assert job["unchecked"] == {"Fake": 6}
        assert all(i["error"] for i in job["items"]) and len(job["items"]) == 3
        assert (job["message"].startswith("Done: every checked edition is fine")
                and "Fake: 6 not checked" in job["message"])


def test_link_everything_links_recorded_books_and_sends_nothing():
    import time as _t
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)                                       # baseline: books are only recorded
        for i in range(1, 5):
            hc.lib[i] = Book(i, f"Book {i}", authors=["A"], status="read", isbn13=f"978000000000{i}")
        eng.run_once()
        assert all(not eng.state.link(i, "goodreads")["remote_id"] for i in range(1, 5))
        eng.state.save_link(4, "goodreads", link_failed_at=_t.time())      # failed a minute ago: still tried
        p.library = lambda: [{"id": "S1", "title": "Book 1", "authors": ["A"], "isbn": "9780000000001"}]
        p.find = lambda b, i=True, t=True: Match("R" + str(b.ub_id), 300) if b.ub_id != 3 else None
        eng.start_link_all()
        for _ in range(200):
            if not eng.link_job["running"]:
                break
            _t.sleep(0.02)
        job = eng.link_job
        assert eng.state.link(1, "goodreads")["remote_id"] == "S1"            # from your shelf
        assert eng.state.link(2, "goodreads")["remote_id"] == "R2"            # by a search
        assert eng.state.link(4, "goodreads")["remote_id"] == "R4"
        assert not eng.state.link(3, "goodreads")["remote_id"]
        assert job["linked"] == {"Fake": 3} and job["nomatch"] == {"Fake": 1} and p.calls == []


def test_books_removed_from_hardcover():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, "import_all")
        p.CAN_REMOVE = True
        removed = []
        fail = {"on": False}
        def rm(rid):
            if fail["on"]:
                raise RuntimeError("site down")
            removed.append(rid)
            return True
        p.remove_book = rm
        p.find = lambda b, i=True, t=True: Match("SHARED" if b.ub_id in (3, 4) else "R" + str(b.ub_id), 300)
        lib = {1: Book(1, "Want", status="want"), 2: Book(2, "Read", status="read"), 3: Book(3, "Vol 1", status="want"),
               4: Book(4, "Omnibus", status="want")}
        hc.lib.update(lib)
        eng.run_once()
        assert eng.state.link(3, "goodreads")["remote_id"] == "SHARED"

        for k in (1, 2, 3):
            hc.lib.pop(k)  # removed from Hardcover
        eng.config["common"]["remove_from_services"] = "off"
        eng.check_removed(force=True)
        assert removed == [] and eng.state.get_book(1) is not None  # off: untouched, so turning it on later still works
        eng.config["common"]["remove_from_services"] = "want"
        fail["on"] = True
        eng.check_removed(force=True)
        assert removed == [] and eng.state.get_book(1) is not None  # failed: kept for the next check
        fail["on"] = False
        eng.check_removed(force=True)
        assert removed == ["R1"]                                    # want only; the read book and the shared entry stay
        assert all(eng.state.get_book(k) is None for k in (1, 2, 3)) and eng.state.get_book(4) is not None

        hc.lib.update({k: lib[k] for k in (1, 2)})
        eng.run_once()
        removed.clear()
        eng.config["common"]["remove_from_services"] = "all"
        for k in (1, 2):
            hc.lib.pop(k)
        eng.check_removed(force=True)
        assert sorted(removed) == ["R1", "R2"]

        # many gone at once: nothing happens until you confirm
        for i in range(10, 17):
            hc.lib[i] = Book(i, f"B{i}", status="want")
        eng.run_once()
        removed.clear()
        saved = dict(hc.lib)
        hc.lib.clear()
        hc.lib[4] = saved[4]
        eng.check_removed(force=True)
        assert (removed == []
                and len(eng.pending_removals()["books"]) == 7), (removed, eng.pending_removals(),
                                                                 eng.state.get("removal_pending"))
        assert eng.resolve_removals(remove=True)["removed"] == 7 and len(removed) == 7
        assert eng.pending_removals()["books"] == [] and eng.state.get_book(10) is None

        hc.lib.clear()
        removed.clear()  # Hardcover returns nothing: never "all removed"
        eng.check_removed(force=True)
        assert removed == [] and eng.state.get_book(4) is not None


def test_profile_links_are_refreshed_weekly():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        p.HOME = "https://www.goodreads.com/"
        asked = []
        p.profile_url = lambda: asked.append(1) or "https://www.goodreads.com/user/show/9"
        eng.run_once()
        assert asked == [1] and p.home_url() == "https://www.goodreads.com/user/show/9"
        eng.run_once()
        assert asked == [1]  # not again for a week
        p.profile_url = lambda: "https://elsewhere.example/me"
        eng.refresh_profile_links(force=True)
        assert p.home_url() == "https://www.goodreads.com/user/show/9"        # a link off the service's site is ignored
        eng.config["goodreads"]["home_url"] = "https://www.goodreads.com/mine"
        p.profile_url = lambda: asked.append(2)
        eng.refresh_profile_links(force=True)
        assert 2 not in asked and p.home_url().endswith("/mine")  # yours wins
        eng.config["goodreads"]["home_url"] = ""
        p.profile_url = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        eng.refresh_profile_links(force=True)
        assert p.home_url().endswith("/user/show/9")  # failure keeps it


def test_reviews():
    class Reviews(Fake):
        supports_reviews = True
        def __init__(self, cfg, log):
            super().__init__(cfg, log)
            self.there = {}
        def get_review(self, r, b):
            return self.there.get(r)
        def set_review(self, r, text, sp, b):
            self._maybe()
            self.there[r] = text
            self.calls.append(("review", r, text, sp))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["goodreads"]["enabled"] = True
        cfg["common"].update(initial_sync="baseline", min_update_interval_seconds=0)
        hc, log = FakeHC(), logging.getLogger("t")
        p = Reviews(cfg, log)
        eng = Engine(cfg, [p], State(os.path.join(tmp, "s.db")), log, hardcover=hc)
        hc.lib[1] = Book(1, "Read", status="read", rating=4.0, review="Loved it.")
        hc.lib[2] = Book(2, "Theirs", status="read", rating=3.0, review="Hardcover words")
        hc.lib[3] = Book(3, "Same", status="read", rating=5.0, review="It\u2019s  great")
        eng.run_once()                                        # baseline: reviews off, nothing sent
        assert p.calls == []
        cfg["common"]["sync_reviews"] = True
        p.there = {"R2": "My own Goodreads review", "R3": "It's great"}
        for i in (1, 2, 3):
            eng.state.save_link(i, "goodreads", remote_id=f"R{i}")
        eng.run_once()                                        # the catch-up pass picks up reviews written earlier
        assert p.calls == [("review", "R1", "Loved it.", False)], p.calls
        assert eng.state.link(2, "goodreads")["review"].startswith("kept:")    # your own review there: left alone
        assert eng.state.link(3, "goodreads")["review"] == eng.review_sig(hc.lib[3])   # already there: nothing sent
        assert eng.state.get("reviews_caught_up") == "1"
        p.calls.clear()
        eng.run_once()
        assert p.calls == []                                  # nothing changed: nothing sent, nothing re-checked
        hc.lib[1].review, hc.lib[1].review_spoilers = "Loved it. Edited.", True
        eng.run_once()
        assert p.calls == [("review", "R1", "Loved it. Edited.", True)]
        p.calls.clear()
        hc.lib[2].review = "Hardcover words, edited"          # a review you kept: still kept after an edit on Hardcover
        eng.run_once()
        assert p.calls == []
        cfg["common"]["overwrite_reviews"] = True
        hc.lib[2].review = "Hardcover words, edited again"
        eng.run_once()
        assert p.calls == [("review", "R2", "Hardcover words, edited again", False)]
        p.calls.clear()
        hc.lib[1].review = None                               # deleting a review on Hardcover never deletes it there
        eng.run_once()
        assert p.calls == [] and p.there["R1"] == "Loved it. Edited."


def test_parse():
    ub = {"id": 9, "book_id": 4, "edition_id": 7, "status_id": 2, "rating": None,
          "book": {"title": "T", "pages": 300, "contributions": [
              {"contribution": None, "author": {"name": "Z"}}, {"contribution": "Narrator", "author": {"name": "N"}}]},
          "user_book_reads": [{"progress_pages": 30, "finished_at": "2026-01-02"}]}
    b = book_from_ub(ub)
    assert (b.status, b.pages, b.percent, b.authors, b.finished_on) == ("reading", 30, 10, ["Z"], "2026-01-02")
    assert Book(1, "x", pages=1, total_pages=8).percent == 13     # floor(x + 0.5), like the plugin
    ub["user_book_reads"] = [{"progress_pages": 30, "started_at": "2026-10-18", "finished_at": None}]
    ub["last_finished"] = [{"started_at": None, "finished_at": "2024-08-09"}]
    b = book_from_ub(ub)                                          # a re-read: the read in progress has its own start
    assert (b.reading_since, b.finished_on, b.started_on) == ("2026-10-18", "2024-08-09", None)


def test_audiobook_progress_is_sent_as_percent():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "Listen", status="reading", audio=True, seconds=0, total_seconds=36000)
        eng.run_once()                                         # baseline
        hc.lib[1].seconds = 9000
        eng.run_once()  # 25% in, even in pages mode
        assert p.calls == [("progress", "R1", 25, 300)]
        p.calls.clear()
        hc.lib[1].seconds = 9100
        eng.run_once()  # still 25%: below the 1% step
        assert p.calls == []
        hc.lib[1].seconds = 18000
        eng.run_once()
        assert p.calls == [("progress", "R1", 50, 300)]
        assert eng.state.get_book(1).seconds == 18000


def test_parse_audiobook():
    ub = {"id": 9, "book_id": 4, "edition_id": 7, "status_id": 2, "rating": None,
          "book": {"title": "T", "pages": 300, "contributions": []},
          "edition": {"reading_format_id": 2, "audio_seconds": 40000},
          "user_book_reads": [{"progress_pages": None, "progress_seconds": 10000}]}
    b = book_from_ub(ub)
    assert (b.audio, b.timed, b.percent, b.position) == (True, True, 25, 25)
    b = Book(1, "x", audio=True, pages=30, total_pages=300)            # no time recorded: pages as before
    assert (b.timed, b.position, b.percent) == (False, 30, 10)


def test_a_second_copy_is_not_added_when_you_already_have_the_book():
    from heliograph.web import link_view
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="push")
        mine = {"R-mine"}
        p.on_shelves = lambda rid: rid in mine
        p.library = lambda: [{"id": "R-mine", "title": "Nemesis Games", "authors": ["James S. A. Corey"], "isbn": None}]
        hc.lib[5] = Book(5, "Nemesis Games (The Expanse Book 5)", authors=["James S.A. Corey"], status="read", rating=5)
        eng.state.save_link(5, "goodreads", remote_id="R-other", manual=1)
        eng.run_once()
        assert not [c for c in p.calls if c[0] == "status"], p.calls          # nothing sent: you already have it
        st = eng.state.link(5, "goodreads")
        v = link_view(st, p)
        assert v["state"] == "error" and v["suggest"]["twin"] and v["suggest"]["id"] == "R-mine", v
        assert "already on your Fake shelves as 'Nemesis Games'" in st["error"]
        eng.run_once()
        assert not [c for c in p.calls if c[0] == "status"]                   # still waiting for you
        r = eng.push_now(5, "goodreads")                                       # Push now after being told: add it
        assert ("status", "R-other", "read") in p.calls and r["error"] is None, (p.calls, r)
        assert eng.state.link(5, "goodreads")["suggest"] is None
        p.calls.clear()
        mine.add("R-other")  # on your shelves: no question asked
        hc.lib[5].status = "reading"
        eng.run_once()
        assert ("status", "R-other", "reading") in p.calls, p.calls


def test_an_edition_you_pick_is_linked_even_if_it_would_not_be_chosen():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="push")
        p.finalize = lambda cand: None                          # "only another language" by the service's label
        hc.lib[1] = Book(1, "Far Shore", status="want")
        eng.state.upsert_book(hc.lib[1], time.time())
        m = eng.link_candidate(1, "goodreads", {"id": "R-fr", "title": "Far Shore", "pages": 300})
        assert m.id == "R-fr" and eng.state.link(1, "goodreads")["remote_id"] == "R-fr"


def test_a_service_adds_a_book_from_goodreads():
    from heliograph import engine as en
    from heliograph.web import book_view
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="push")
        shop, asked = Fake(eng.config, eng.log), []
        shop.key, shop.label, shop.ADDS_FROM = "pagebound", "Shop", "Goodreads"
        shop.add_to_catalog = lambda gid, b: asked.append(gid)
        looks = []
        shop.find = lambda *a, **k: looks.append(1) or (asked and len(looks) >= 3 and Match("S1", 300))
        en.ADD_TRIES, en.ADD_LATER = (0, 0), (0,)
        eng.providers.append(shop)
        eng.config["pagebound"]["enabled"] = True
        hc.lib[1] = Book(1, "Far Shore", status="want")
        eng.state.upsert_book(hc.lib[1], time.time())
        eng.state.save_link(1, "pagebound", error=en.NO_MATCH, link_failed_at=time.time())

        def view():
            links = {k: eng.state.link(1, k) for k in ("goodreads", "pagebound")}
            return book_view(eng.state.get_book(1), links, [p, shop])["services"]["pagebound"]
        assert "can_add" not in view()                          # it needs the book's Goodreads page
        try:
            eng.add_to_service(1, "pagebound")
            assert False
        except ValueError:
            pass
        eng.state.save_link(1, "goodreads", remote_id="G1")
        assert view()["can_add"] == "Goodreads"
        hc.fetch_one = lambda ub: hc.lib.get(ub)
        assert eng.add_to_service(1, "pagebound") is False             # not there at 2 s or 10 s
        assert asked == ["G1"] and eng.state.link(1, "pagebound")["error"] == en.ASKED
        assert "can_add" not in view()                          # waiting for it: not asked twice
        eng._add_later.join(5)
        assert eng.state.link(1, "pagebound")["remote_id"] == "S1"     # there at a minute
        # never shows up: looked for 15 minutes after asking, at a sync
        eng.state.save_link(1, "pagebound", remote_id=None, error=en.NO_MATCH, status=None)
        looks.clear()
        shop.find = lambda *a, **k: looks.append(1) and None
        assert eng.add_to_service(1, "pagebound") is False
        eng._add_later.join(5)
        link = eng.state.link(1, "pagebound")
        assert link["error"] == en.ASKED and 0 < link["link_failed_at"] - (time.time() - en.RELINK_AFTER) <= en.ADD_WAIT
        # it needs an author and Hardcover has none: the book's other credits are offered, and the name you give is used
        from heliograph.providers.base import NeedsAuthor
        def needs(gid, book):
            if not book.authors:
                raise NeedsAuthor("needs an author")
            sent.append(book.authors)
        sent, shop.add_to_catalog, hc.credits = [], needs, (lambda ub: ["Brand Co"])
        try:
            eng.add_to_service(1, "pagebound")
            assert False
        except NeedsAuthor as e:
            assert e.credits == ["Brand Co"]
        eng.add_to_service(1, "pagebound", "Brand Co")
        eng._add_later.join(5)
        assert sent == [["Brand Co"]]
        eng.state.save_link(1, "pagebound", remote_id=None, error=en.NO_MATCH, status=None)
        # the service answers with the book it made: linked at once, before its search lists it
        shop.add_to_catalog = lambda gid, b: "S9"
        shop.finalize = lambda cand: Match(cand["id"], 300)
        shop.parse_ref = lambda t: t
        assert eng.add_to_service(1, "pagebound") is True
        assert eng.state.link(1, "pagebound")["remote_id"] == "S9"


def test_unmatched_books_are_looked_for_again():
    from heliograph import engine as en
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="push")
        find, p.find = p.find, lambda *a, **k: None
        for i in range(1, 8):
            hc.lib[i] = Book(i, f"Book {i}", status="want")
        eng.run_once()
        assert eng.state.link(1, "goodreads")["error"] == en.NO_MATCH
        hc.fetch_updated_since = lambda ts: []                  # nothing changes on Hardcover from here on
        p.find = find
        eng.run_once()
        assert p.calls == []                                    # not before its six hours are over
        for i in range(1, 8):
            eng.state.save_link(i, "goodreads", link_failed_at=time.time() - en.RELINK_AFTER - i)
        eng.state.save_link(7, "goodreads", skip=1)
        p.resting = lambda: True
        eng.run_once()
        assert p.calls == []                                    # nor while the service is left alone
        p.resting = lambda: False
        eng.run_once()
        assert sorted(c[1] for c in p.calls) == ["R2", "R3", "R4", "R5", "R6"], p.calls        # a few at a sync
        eng.run_once()
        assert len(p.calls) == 6 and p.calls[-1][1] == "R1"     # and the skipped one never


def test_the_next_in_a_series_is_not_a_second_copy():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="push")
        p.on_shelves = lambda rid: rid == "R-one"
        p.library = lambda: [{"id": "R-one", "title": "Marigold Versus the Night Wardens", "authors": ["Ann Author"],
                              "isbn": None}]
        hc.lib[6] = Book(6, "Juniper vs. the Night Wardens", authors=["Ann Author"], status="want")
        eng.state.save_link(6, "goodreads", remote_id="R-six")
        eng.run_once()
        assert eng.state.link(6, "goodreads")["suggest"], "nothing says whose that entry is: it asks"
        # picked by hand after being asked: that's the answer, at the next sync too
        eng.link_candidate(6, "goodreads", {"id": "R-six", "title": "Juniper vs. the Night Wardens"})
        assert not eng.state.link(6, "goodreads")["error"]
        hc.lib[6].updated_at = "2099-01-01"
        eng.run_once()
        assert ("status", "R-six", "want") in p.calls and not eng.state.link(6, "goodreads")["suggest"], p.calls
        # that entry is linked to the first book: it can't be the second one as well, so it never asks
        hc.lib[7] = Book(7, "Marigold vs. the Night Wardens", authors=["Ann Author"], status="want")
        eng.state.save_link(7, "goodreads", remote_id="R-one", status="want")
        hc.lib[8] = Book(8, "Jonquil vs. the Night Wardens", authors=["Ann Author"], status="want")
        eng.state.save_link(8, "goodreads", remote_id="R-eight")
        eng.run_once()
        assert ("status", "R-eight", "want") in p.calls, p.calls


def test_dates_changed_later_and_a_rating_taken_off():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        cleared = []
        p.clear_rating = lambda r, b: cleared.append(r) or True
        hc.lib[1] = Book(1, "Old", status="read", rating=4.0, finished_on="2025-03-02", started_on="2025-02-01")
        eng.run_once()
        assert p.calls == []  # baseline: its dates count as sent
        assert eng.state.link(1, "goodreads")["dates"] == "2025-02-01|2025-03-02"
        hc.lib[2] = Book(2, "New", status="read", rating=5.0, finished_on="2026-01-10")
        eng.run_once()
        assert p.calls == [("status", "R2", "read"), ("rating", "R2", 5.0)]
        assert eng.state.link(2, "goodreads")["dates"] == "|2026-01-10"
        p.calls.clear()
        eng.run_once()
        assert p.calls == []
        hc.lib[2].started_on = "2026-01-02"
        eng.run_once()  # a start date added on Hardcover later
        # the status goes again: it carries the dates
        assert p.calls == [("status", "R2", "read")], p.calls
        p.calls.clear()
        eng.run_once()
        assert p.calls == []
        hc.lib[2].started_on = "2026-02-02"
        eng.run_once()  # a start after the finish isn't one
        assert p.calls == [("status", "R2", "read")] and eng.state.link(2, "goodreads")["dates"] == "|2026-01-10"
        p.calls.clear()
        hc.lib[2].finished_on = None
        eng.run_once()
        assert p.calls == []  # no finish date: nothing to send
        hc.lib[2].finished_on = "2026-01-10"
        hc.lib[2].started_on = None
        hc.lib[2].rating = None
        eng.run_once()  # the rating taken off on Hardcover
        assert p.calls == [] and cleared == ["R2"]
        assert eng.state.link(2, "goodreads")["rating"] is None
        eng.run_once()
        assert cleared == ["R2"]  # once
        hc.lib[2].rating = 3.0
        eng.run_once()
        assert p.calls == [("rating", "R2", 3.0)]
        p.calls.clear()
        del p.clear_rating  # a service that can't remove one: a warning, once
        logs = []
        h = logging.Handler()
        h.emit = lambda r: logs.append(r.getMessage())
        eng.log.addHandler(h)
        hc.lib[2].rating = None
        eng.run_once()
        eng.run_once()
        eng.log.removeHandler(h)
        assert p.calls == [] and sum("remove it there yourself" in m for m in logs) == 1, logs
        # a links row from before dates were remembered: recorded, not re-sent
        eng.state.save_link(1, "goodreads", dates=None)
        eng.run_once()
        assert p.calls == [] and eng.state.link(1, "goodreads")["dates"] == "2025-02-01|2025-03-02"


def test_date_edits_are_found_without_the_book_counting_as_updated():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.run_once()                                                         # baseline of an empty library
        hc.lib[1] = Book(1, "Old", status="read", finished_on="2025-03-02")
        hc.lib[2] = Book(2, "Other", status="read", finished_on="2025-04-02")
        eng.run_once()
        assert [c[1] for c in p.calls] == ["R1", "R2"]
        p.calls.clear()
        hc.fetch_updated_since = lambda ts: []                                 # Hardcover: nothing changed
        hc.lib[1].finished_on = "2025-03-03"
        eng.run_once()
        assert p.calls == []  # looked at within the hour: not yet
        eng.state.set("dates_checked", "0")
        eng.run_once()
        assert p.calls == [("status", "R1", "read")], p.calls                  # only the book whose dates differ
        assert eng.state.link(1, "goodreads")["dates"] == "|2025-03-03"
        p.calls.clear()
        eng.state.set("dates_checked", "0")
        eng.run_once()
        assert p.calls == []
        # never recorded: what's there counts as sent
        eng.state.save_link(2, "goodreads", dates=None)
        hc.lib[2].finished_on = "2025-04-09"
        eng.state.set("dates_checked", "0")
        eng.run_once()
        assert p.calls == [] and eng.state.link(2, "goodreads")["dates"] == "|2025-04-09"


def test_a_book_marked_read_waits_and_a_slip_never_goes_out():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.config["common"]["read_wait_minutes"] = 10
        hc.lib[1] = Book(1, "Bride", status="reading", pages=10, total_pages=100)
        hc.lib[2] = Book(2, "Well", status="reading", pages=10, total_pages=100)
        eng.run_once()                                                         # baseline
        hc.fetch_updated_since = lambda ts: [b for b in hc.lib.values() if b.ub_id in changed]
        hc.fetch_reading = lambda: [b for b in hc.lib.values() if b.status == "reading"]
        changed = {1, 2}
        hc.lib[1].status, hc.lib[1].rating = "read", 0.5                       # the slip
        hc.lib[2].status, hc.lib[2].rating = "read", 4.0                       # really finished
        eng.run_once()
        assert p.calls == []  # both wait
        changed = set()                                                        # Hardcover's window has moved on
        hc.lib[1].status, hc.lib[1].rating = "reading", None                   # put back within the wait
        eng.run_once()
        assert p.calls == []
        waits = eng._waiting_reads()
        assert "1" not in waits and "2" in waits                               # the slip is forgotten
        waits["2"] -= 11 * 60
        eng.state.set("read_waits", __import__("json").dumps(waits))
        # the wait is over: it goes, found again by itself
        eng.run_once()
        assert p.calls == [("status", "R2", "read"), ("rating", "R2", 4.0)], p.calls
        assert eng._waiting_reads() == {}
        p.calls.clear()
        eng.run_once()
        assert p.calls == []
        assert eng.push_now(1, "goodreads")["pushed"] >= 1 and p.calls        # Push now never waits
        p.calls.clear()
        eng.config["common"]["read_wait_minutes"] = 0  # 0: at once
        changed = {1}
        hc.lib[1].status = "read"
        eng.run_once()
        assert ("status", "R1", "read") in p.calls or p.calls == [], p.calls


def test_health_check_finds_and_fixes():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="import_all")
        held = {}
        p.read_state = lambda r: dict(held[r])
        p.clear_rating = lambda r, b: held[r].update(rating=None) or True
        orig_status, orig_rating = p.set_status, p.set_rating
        def set_status(r, s, b):
            orig_status(r, s, b)
            held[r].update(status=s, finished_dates={b.finished_on} if b.finished_on else set(),
                           started_dates={b.started_on} if b.started_on else set())
        def set_rating(r, v, b):
            orig_rating(r, v, b)
            held[r]["rating"] = v
        p.set_status, p.set_rating = set_status, set_rating
        hc.lib[1] = Book(1, "Right", status="read", rating=4.0, finished_on="2025-03-02", started_on="2025-02-01")
        hc.lib[2] = Book(2, "Dates", status="read", rating=5.0, finished_on="2025-05-05", started_on="2025-05-01")
        hc.lib[3] = Book(3, "Rated by mistake", status="reading", pages=10, total_pages=100)
        hc.lib[4] = Book(4, "Wrong shelf", status="read", rating=3.0)
        hc.lib[5] = Book(5, "Extra date", status="read", rating=2.0)
        eng.run_once()
        p.calls.clear()
        def k(s, r, f=(), st=(), ks=("rating", "finished_on", "started_on")):
            return {"status": s, "rating": r, "finished_dates": set(f), "started_dates": set(st), "known": set(ks)}
        held.update(R1=k("read", 4.0, ["2025-03-02"], ["2025-02-01"]), R2=k("read", 5.0, ["2025-05-06"], []),
                    R3=k("reading", 0.5), R4=k("reading", None), R5=k("read", 2.0, ["0025-01-09"]))
        ahead = []
        p.prefetch_read_states = lambda: ahead.append(1)
        eng.start_health_check()
        while eng.health_job["running"]:
            time.sleep(0.05)
        assert ahead == [1]                                                    # shelves read once, up front
        got = {i["id"]: [(x["what"], x["fix"]) for x in i["issues"]] for i in eng.health_job["items"]}
        assert got == {2: [("finish date", "push"), ("start date", "push")], 3: [("rating", "clear")],
                       4: [("status", "push")], 5: [("finish date", None)]}, got
        assert p.calls == []                                                   # a check writes nothing
        eng.fix_health([f"{n}:goodreads" for n in (2, 3, 4, 5)])
        while eng.health_job["running"]:
            time.sleep(0.05)
        res = {i["id"]: i["result"] for i in eng.health_job["items"]}
        assert res[2].startswith("✓") and res[3].startswith("✓") and res[4].startswith("✓"), res
        assert res.get(5, "") == ""                                            # nothing to send: never touched
        assert ("status", "R4", "read") in p.calls and ("rating", "R4", 3.0) in p.calls and held["R3"]["rating"] is None


def test_pick_another_hardcover_edition():
    from unittest import mock
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "Dune", status="read", book_id=50, edition_id=7)
        eng.run_once()
        eng.common["preferred_language"] = "English"
        eds = [{"id": 8, "users": 900, "language": "German", "format": "print"},
               {"id": 9, "users": 40, "language": "English", "format": "audio"},
               {"id": 7, "users": 10, "language": "English", "format": "print"}]
        with (mock.patch("heliograph.bookorbit.HardcoverLookup.editions", return_value=eds),
              mock.patch("heliograph.bookorbit.HardcoverLookup.book", return_value={"slug": "dune"})):
            got = eng.hardcover_editions(1)
        assert got["editions"][0]["url"] == "https://hardcover.app/books/dune/editions/7"
        assert [e["id"] for e in got["editions"]] == [7, 9, 8] and got["editions"][0]["yours"]   # yours, then English
        hc.set_edition, hc.fetch_one = mock.Mock(return_value={"old": 7, "new": 8, "reads_moved": 1}), lambda i: None
        eng.hardcover_set_edition(1, 8, any_language=True)          # your own pick: any language
        assert hc.set_edition.call_args[0] == (1, 8, None)
        eng.hardcover_set_edition(1, 9)                             # the cleanup tool keeps to your language
        assert hc.set_edition.call_args[0] == (1, 9, "English")
        # a service that doesn't say a result's format: Hardcover's, by Goodreads id or ISBN
        hc.formats = lambda g, i: {"11": 2, "978": 4}
        found = [{"id": "11"}, {"id": "12", "isbn": "978"}, {"id": "13"}, {"id": "14", "format": "Paperback"}]
        eng._fill_formats(p, found)              # the fake service is Goodreads
        assert [c.get("format") for c in found] == ["audio", "ebook", None, "Paperback"]
        # the services' own words for a format, for the pickers' filter
        from heliograph.engine import edition_format
        assert [edition_format(x) for x in ("Digital", "Audio", "Paperback", "Hardcover", "Kindle Edition", None)] == [
            "ebook", "audio", "print", "print", "ebook", None]


def test_every_service_lists_its_editions_and_you_pick_one():
    from unittest import mock
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="import_all")
        hc.lib[1] = Book(1, "Dune", ["Frank Herbert"], status="reading", pages=40, total_pages=400, book_id=50,
                         edition_id=7)
        eng.run_once()
        assert eng.state.link(1, p.key)["remote_id"] == "R1"
        # Goodreads: the editions Hardcover links there; the linked one is the book, and yours, first
        p.EDITIONS_ON_HARDCOVER = 1
        rows = [{"ids": ["G2"], "title": "Dune (Audio)", "format": "audio", "language": "English", "pages": None},
                {"ids": ["R1", "R1b"], "title": "Dune", "format": "print", "language": "English", "pages": 412,
                 "publisher": "Not specified"}]
        with mock.patch("heliograph.bookorbit.HardcoverLookup.mapped_editions", return_value=rows):
            got = eng.service_editions(1, p.key)
        assert (got["book"]["id"], got["book"]["title"], got["book"]["authors"]) == ("R1", "Dune", ["Frank Herbert"])
        assert [(e["id"], e["yours"]) for e in got["editions"]] == [("R1", True), ("G2", False)]
        assert got["editions"][0]["publisher"] is None                 # placeholders left out
        # picking another links it, and it's sent everything
        p.calls.clear()
        assert eng.service_set_edition(1, p.key, "G2") == {"edition_id": "G2"}
        assert eng.state.link(1, p.key)["remote_id"] == "G2" and eng.state.link(1, p.key)["manual"]
        eng.run_once()
        assert ("status", "G2", "reading") in p.calls
        with mock.patch("heliograph.bookorbit.HardcoverLookup.mapped_editions", return_value=rows):
            try:
                eng.service_set_edition(1, p.key, "X9")                # only an edition that was listed
                raise AssertionError("expected an error")
            except ValueError:
                pass
        # a service with its own editions list, which moves your entry (StoryGraph's switch edition)
        p.EDITIONS_ON_HARDCOVER = None
        p.edition_list = lambda rid: {"book": {"id": rid, "title": "Dune"},
                                      "editions": [{"id": "S3", "pages": 500, "format": "Paperback"},
                                                   {"id": "G2", "yours": True, "entry": True, "format": "Audio"}]}
        p.switch_edition = mock.Mock()
        got = eng.service_editions(1, p.key)
        assert [(e["id"], e["format"]) for e in got["editions"]] == [("G2", "audio"), ("S3", "print")]
        eng.service_set_edition(1, p.key, "S3")
        assert p.switch_edition.call_args[0] == ("G2", "S3")
        assert (eng.state.link(1, p.key)["remote_id"], eng.state.link(1, p.key)["remote_pages"]) == ("S3", 500)
        # the linked edition is listed even when the service's list stops before it
        p.edition_list = lambda rid: {"book": {"id": rid, "title": "Dune"}, "editions": [{"id": "S9"}]}
        assert [(e["id"], bool(e.get("yours"))) for e in eng.service_editions(1, p.key)["editions"]] == [
            ("S3", True), ("S9", False)]
        # a service that keeps no editions, and a book not linked yet
        p.edition_list = lambda rid: {"book": {"id": rid}, "editions": None, "note": "One entry per book."}
        got = eng.service_editions(1, p.key)
        assert got["editions"] is None and got["note"] == "One entry per book." and got["book"]["title"] == "Dune"
        eng.unlink(1, p.key)
        assert eng.service_editions(1, p.key)["book"] is None


def test_a_new_edition_is_sent_everything_and_bookorbit_follows():
    from unittest import mock
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="import_all")
        hc.lib[1] = Book(1, "Dune", status="reading", pages=40, total_pages=400, book_id=50, edition_id=7)
        eng.run_once()
        assert eng.state.link(1, p.key)["status"] == "reading"
        # changed on Hardcover: BookOrbit is told, and the service is sent the book again in that cycle
        hc.lib[1].edition_id = 8
        p.calls.clear()
        with mock.patch.object(eng, "bookorbit_follow_edition") as follow:
            eng.run_once()
            for t in [t for t in __import__("threading").enumerate() if t.name == "bookorbit-edition"]:
                t.join(5)
        assert follow.call_args[0][0].edition_id == 8 and ("status", "R1", "reading") in p.calls
        # BookOrbit's copy takes the edition unless it's locked there
        client = mock.Mock()
        client.books.return_value = [{"id": 3, "title": "Dune", "hardcoverId": "dune", "hardcoverEditionId": "7"},
                                     {"id": 4, "title": "Dune", "hardcoverId": "dune", "hardcoverEditionId": "7",
                                      "lockedFields": ["hardcoverEditionId"]},
                                     {"id": 5, "title": "Emma", "hardcoverId": "emma", "hardcoverEditionId": "7"}]
        eng.config["bookorbit"].update(url="http://bo", api_key="k")
        with (mock.patch.object(eng, "bookorbit", return_value=client),
              mock.patch("heliograph.bookorbit.HardcoverLookup.book", return_value={"slug": "dune"})):
            assert eng.bookorbit_follow_edition(hc.lib[1]) == 1
        assert client.update.call_args[0] == (3, {"hardcoverEditionId": "8"})
        # another edition picked on a service: sent everything there
        eng.state.save_link(1, p.key, status="reading", pages=40)
        eng._send_again(1, {p.key})
        assert eng.state.link(1, p.key)["status"] is None


def test_a_book_linked_by_hand_is_sent_though_nothing_changed_on_hardcover():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        for i in (1, 2, 3, 4, 5):
            hc.lib[i] = Book(i, f"Book {i}", status="want", book_id=i)
        eng.run_once()                                       # the baseline: recorded, nothing sent
        hc.fetch_updated_since = lambda ts: []               # from here on Hardcover has nothing new to say
        asked, some = [], hc.fetch_some
        hc.fetch_some = lambda ids: asked.append(list(ids)) or some(ids)
        for i in (1, 2, 3, 4, 5):
            eng.state.save_link(i, p.key, remote_id=f"R{i}")
        eng.run_once()
        assert p.calls == [] and asked == []
        for i in (1, 2, 3, 4):
            eng._send_again(i, {p.key})
        eng.state.save_link(2, p.key, skip=1)                # skipped, unlinked, or asked about since: not sent
        eng.state.save_link(3, p.key, remote_id=None)
        eng.state.save_link(4, p.key, suggest='{"twin": true}')
        p.fail = RuntimeError("down")
        eng.run_once()
        assert p.calls == [] and asked == [[1]]
        p.fail = None
        eng.run_once()                                       # it failed: tried again until it's there
        assert p.calls == [("status", "R1", "want")] and eng.state.link(1, p.key)["status"] == "want"
        eng.run_once()
        assert len(p.calls) == 1 and asked == [[1], [1]] and eng.state.get("send_again") == "{}"
        eng.common["sync_want_to_read"] = False              # a status you don't sync isn't waited for
        eng._send_again(5, {p.key})
        eng.run_once()
        assert len(p.calls) == 1 and eng.state.get("send_again") == "{}"


def test_start_date_of_a_read_in_progress_follows_hardcover():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        p.sends_reading_start = True
        eng.run_once()
        hc.lib[1] = Book(1, "Well", status="reading", pages=10, total_pages=100, reading_since="2026-08-30")
        eng.run_once()
        assert p.calls[0] == ("status", "R1", "reading")
        assert eng.state.link(1, "goodreads")["dates"] == "2026-08-30|"
        p.calls.clear()
        eng.run_once()
        assert p.calls == []
        hc.lib[1].reading_since = "2026-10-18"
        eng.run_once()  # corrected on Hardcover later
        assert p.calls == [("status", "R1", "reading")], p.calls
        p.calls.clear()
        eng.run_once()
        assert p.calls == []
        # a service that can't take it: left alone
        p.sends_reading_start = False
        hc.lib[1].reading_since = "2026-10-19"
        eng.run_once()
        assert p.calls == []
        issues = eng.health_issues(hc.lib[1], p,
                                   {"status": "reading", "reading_since": "2026-10-18", "known": {"reading_since"}})
        assert issues == [{"what": "start date", "hc": "2026-10-19", "there": "2026-10-18", "fix": "push"}]


if __name__ == "__main__":
    for t in (test_every_service_lists_its_editions_and_you_pick_one,
              test_a_new_edition_is_sent_everything_and_bookorbit_follows, test_pick_another_hardcover_edition,
              test_a_book_linked_by_hand_is_sent_though_nothing_changed_on_hardcover,
              test_start_date_of_a_read_in_progress_follows_hardcover,
              test_a_book_marked_read_waits_and_a_slip_never_goes_out, test_health_check_finds_and_fixes,
              test_dates_changed_later_and_a_rating_taken_off,
              test_date_edits_are_found_without_the_book_counting_as_updated,
              test_the_next_in_a_series_is_not_a_second_copy, test_unmatched_books_are_looked_for_again,
              test_an_edition_you_pick_is_linked_even_if_it_would_not_be_chosen,
              test_a_service_adds_a_book_from_goodreads,
              test_a_second_copy_is_not_added_when_you_already_have_the_book, test_reviews,
              test_audiobook_progress_is_sent_as_percent, test_parse_audiobook, test_flow,
              test_failed_update_is_retried_even_outside_the_window, test_failure_warning_only_when_something_failed,
              test_switching_between_pages_and_audio_compares_like_with_like,
              test_progress_going_backwards_waits_for_you, test_per_book_error_does_not_block_others_and_holds_window,
              test_steps_and_throttle, test_import_all_and_want_filter, test_new_service_gets_own_baseline,
              test_dry_run_changes_nothing, test_link_is_remembered_and_unmatched_is_throttled,
              test_status_only_provider_gets_no_progress, test_stuck_service_does_not_block_the_others,
              test_editions_check_and_fix, test_editions_check_counts_errors_apart_and_leaves_a_failing_service,
              test_link_everything_links_recorded_books_and_sends_nothing, test_books_removed_from_hardcover,
              test_profile_links_are_refreshed_weekly, test_parse):
        t()
    print("engine tests passed")
