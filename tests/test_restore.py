"""Putting things back from a backup: what counts as gone or changed, and writing it to a made-up Hardcover."""
import copy
import json
import os
import sys
import tempfile
import time
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import backup, restore
from heliograph.hardcover import Book, HardcoverClient, HardcoverDailyLimit, book_from_ub
from test_backup import engine, ub


def book(i, title="Dune", reads=(), status=3, **kw):
    b = ub(i, title, reads, status, **kw)
    for n, r in enumerate(b["user_book_reads"]):
        r.update(id=i * 100 + n, edition_id=5, progress_pages=600, progress_seconds=None, finished_at_precision=None)
    return dict({"edition_id": 5, "private_notes": None, "privacy_setting_id": 1, "review_markdown": None,
                 "review_has_spoilers": False}, **b)


class HC(HardcoverClient):
    """A Hardcover that keeps what it's sent, and (like the real one can) adds a read when a book changes shelf."""
    LIMITED = False
    def __init__(self, books):
        super().__init__("t")
        self._uid, self.username, self.books, self.writes, self.n = 7, "reader", books, [], 9000
        self.own_read = False

    def _book(self, ub_id):
        return next(b for b in self.books if b["id"] == ub_id)

    def _shelf(self, b, fields):
        if "status_id" in fields and self.own_read:
            self.n += 1
            b["user_book_reads"].append({"id": self.n, "started_at": None, "finished_at": "2026-12-16"})

    def _q(self, q, v=None):
        if "insert_" not in q and "update_" not in q:
            if "user_books(" in q and "after" in v:
                return {"user_books": copy.deepcopy([b for b in self.books if b["id"] > v["after"]][:100])}
            if "$i: Int!" in q:
                return {"user_books": copy.deepcopy([b for b in self.books
                                                     if v["i"] == b["id"] or v["b"] == b["book_id"]])}
            return {"me": [{"lists": []}], "reading_journals": []}
        if self.LIMITED:
            raise HardcoverDailyLimit(3600)
        self.n += 1
        o = v["o"]
        if "insert_user_book(" in q:
            self.writes.append(("book", o))
            b = dict({"id": self.n, "user_book_reads": [], "rating": None, "review_raw": o.get("review_markdown"),
                      "book": {"title": "?"}}, **o)
            self.books.append(b)
            self._shelf(b, o)
            return {"insert_user_book": {"id": b["id"], "error": None}}
        if "update_user_book(" in q:
            self.writes.append(("set", v["id"], o))
            b = self._book(v["id"])
            b.update(o)
            self._shelf(b, o)
            return {"update_user_book": {"id": v["id"], "error": None}}
        if "insert_user_book_read(" in q:
            self.writes.append(("add", v["id"], o))
            self._book(v["id"])["user_book_reads"].append(dict(o, id=self.n))
            return {"insert_user_book_read": {"id": self.n, "error": None}}
        self.writes.append(("read", v["id"], o))
        for b in self.books:
            b["user_book_reads"] = [dict(o, id=v["id"]) if r["id"] == v["id"] else r for r in b["user_book_reads"]]
        return {"update_user_book_read": {"id": v["id"], "error": None}}

    def fetch_one(self, ub_id):
        b = self._book(ub_id)
        return Book(ub_id, b["book"]["title"], status=backup.STATUS.get(b["status_id"]), rating=b.get("rating"))


def wait(e):
    for _ in range(200):
        if not e.restore_job.get("running"):
            return e.restore_job
        time.sleep(0.02)
    raise AssertionError("still running")


def look(e, day=None):
    restore.look(e, day)
    return wait(e)["items"]


def put(e, items):
    restore.start(e, [i["key"] for i in items])
    return wait(e)


ONCE, TWICE = [("2021-01-01", "2021-02-01")], [("2021-01-01", "2021-02-01"), ("2026-01-01", "2026-02-01")]


def test_what_counts_as_gone_or_changed():
    def diff(old, **now):
        return [(d["kind"], d["lost"]) for d in restore.differences(old, dict(copy.deepcopy(old), **now))]
    b = book(1, reads=TWICE, review_raw="Loved it", private_notes="Lent to Sam")
    r1, r2 = b["user_book_reads"]
    assert diff(b) == []
    assert diff(b, rating=None, review_raw="", private_notes=None) == [("rating", True), ("review", True),
                                                                       ("notes", True)]
    assert diff(b, rating=3, review_raw="Loved  it\n") == [("rating", False)]        # spacing alone isn't a change
    assert diff(b, user_book_reads=[r2]) == [("dates", True)]
    assert diff(b, user_book_reads=[r1, dict(r2, finished_at=None)]) == [("dates", True)]
    assert diff(b, user_book_reads=[r1, dict(r2, finished_at="2026-03-01")]) == [("dates", False)]
    assert diff(b, user_book_reads=[r1, dict(r2, id=77)]) == []                      # the same read, under a new id
    assert diff(b, status_id=1) == [("status", True)]
    assert diff(b, status_id=2, user_book_reads=[r1, r2, dict(r2, id=78)]) == []     # reading it again
    assert diff(b, status_id=2) == [("status", False)]
    # moving on isn't a loss: started, then finished and rated
    going = book(2, reads=[("2026-12-01", None)], status=2, rating=None)
    done = [dict(going["user_book_reads"][0], finished_at="2026-12-10")]
    assert diff(going, status_id=3, rating=5, user_book_reads=done) == []
    assert diff(going, status_id=3, user_book_reads=[dict(done[0], id=79)]) == []
    assert diff(book(3, status=1), status_id=2) == []
    d = restore.differences(b, None)[0]
    assert d["kind"] == "book" and d["lost"] and len(d["was"]["reads"]) == 2 and d["was"]["status"] == "read"


def start(tmp, books):
    hc = HC(copy.deepcopy(books))
    e = engine(tmp, hc)
    backup.run(e, "2026-12-10")
    return e, hc


def test_a_lost_rating_and_date_go_back():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        e, hc = start(tmp, [book(1, "Dune", TWICE), book(2, "Emma", ONCE)])
        assert look(e) == [] and e.restore_job["added"] == 0
        hc.books[0].update(rating=None)
        hc.books[0]["user_book_reads"][1].update(started_at=None, progress_pages=610)
        hc.books.append(book(3, "New"))
        items = look(e, "2026-12-10")
        assert [(i["title"], i["kind"], i["lost"]) for i in items] == [("Dune", "rating", True),
                                                                       ("Dune", "dates", True)]
        assert items[1]["was"] == ["2026-01-01", "2026-02-01"] and items[1]["now"] == [None, "2026-02-01"]
        assert e.restore_job["added"] == 1 and not hc.writes                         # looking writes nothing
        job = put(e, items[:1])
        assert hc.writes == [("set", 1, {"rating": 4.5})] and items[0]["result"] == "✓ Put back", hc.writes
        assert not items[1]["result"] and "1 put back" in job["message"] and e.wake.is_set()
        assert e.state.get_book(1).rating == 4.5
        put(e, items)                                                                # only what's left
        kind, rid, o = hc.writes[-1]
        assert len(hc.writes) == 2 and kind == "read" and rid == 101
        assert o["started_at"] == "2026-01-01" and o["progress_pages"] == 610 and o["finished_at"] == "2026-02-01"
        assert look(e) == []


def test_something_that_changed_after_you_looked_is_left_alone():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        e, hc = start(tmp, [book(1, review_raw="Loved it")])
        hc.books[0].update(rating=None, review_raw=None)
        items = look(e)
        hc.books[0]["rating"] = 2
        job = put(e, items)
        assert hc.writes == [("set", 1, {"review_markdown": "Loved it", "review_has_spoilers": False})], hc.writes
        assert items[0]["result"].startswith("Not changed") and items[1]["result"].startswith("✓")
        assert "1 put back" in job["message"] and "1 not" in job["message"] and hc.books[0]["rating"] == 2


def test_a_removed_book_comes_back_whole():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        b = book(1, "Dune", TWICE, review_raw="Loved it. Twice.", review_markdown="Loved it.\n\n**Twice.**",
                 reviewed_at="2026-02-03T00:00:00", private_notes="Lent to Sam")
        e, hc = start(tmp, [b, book(2, "Emma", ONCE)])
        e.state.save_link(1, "goodreads", remote_id="77")
        backup.run(e, "2026-12-10")
        e.state.delete_book(1)
        del hc.books[0]
        hc.own_read = True                                    # Hardcover adds a read of its own: it's used, not doubled
        items = look(e)
        assert [i["kind"] for i in items] == ["book"]
        put(e, items)
        what, o = hc.writes[0]
        assert what == "book" and o == {
            "status_id": 3, "rating": 4.5, "review_markdown": "Loved it.\n\n**Twice.**", "review_has_spoilers": False,
            "reviewed_at": "2026-02-03", "private_notes": "Lent to Sam", "book_id": 10, "edition_id": 5,
            "privacy_setting_id": 1, "date_added": "2026-01-02"}, o
        new = hc.books[-1]
        assert [(r["started_at"], r["finished_at"]) for r in new["user_book_reads"]] == TWICE
        assert items[0]["result"] == "✓ Put back" and e.state.link(new["id"], "goodreads")["remote_id"] == "77"
        assert look(e) == []                                  # matched by book now, as its library entry is a new one


def test_a_shelf_goes_back_without_touching_its_reads():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        e, hc = start(tmp, [book(1, reads=TWICE)])
        hc.books[0]["status_id"], hc.own_read = 1, True
        items = look(e)
        put(e, items)
        assert hc.writes == [("set", 1, {"status_id": 3})]
        assert "added a read of its own (2026-12-16)" in items[0]["result"], items[0]["result"]


def test_failures_are_told():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        e, hc = start(tmp, [book(1), book(2)])
        for b in hc.books:
            b["rating"] = None
        items = look(e)
        hc.LIMITED = True
        job = put(e, items)
        assert "daily limit" in job["message"] and not hc.writes and not items[0]["result"]
        hc.LIMITED = False
        hc.update_book = lambda *a: (_ for _ in ()).throw(ValueError("no"))
        assert "0 put back" in put(e, items)["message"] and items[0]["result"] == "Failed: no"
        for bad in ([], ["x"]):
            try:
                restore.start(e, bad)
                raise AssertionError("nothing picked")
            except ValueError:
                pass
        e.dry = True
        try:
            restore.start(e, [items[0]["key"]])
            raise AssertionError("a dry run writes nothing")
        except ValueError:
            pass
        kept, hc.books = hc.books, []
        assert look(e) == [] and "empty library" in e.restore_job["message"]
        hc.books = kept
        e.restore_job = {"running": False, "items": [dict(items[0], was="x" * 900)]}
        assert len(json.loads(json.dumps(restore.view(e)))["items"][0]["was"]) == restore.SHOWN + 1


def test_the_current_read_survives_an_older_one_added_later():
    old = {"id": 9, "started_at": "2021-01-01", "finished_at": "2021-02-01", "progress_pages": 600}
    now = {"id": 5, "started_at": "2026-12-01", "finished_at": None, "progress_pages": 80}
    b = book_from_ub({"id": 1, "status_id": 2, "book": {}, "user_book_reads": [old], "open_read": [now],
                      "last_finished": [old]})
    assert b.pages == 80 and b.reading_since == "2026-12-01" and b.finished_on == "2021-02-01"
    last = {"id": 5, "started_at": "2026-01-01", "finished_at": "2026-02-01", "progress_pages": 600}
    b = book_from_ub({"id": 1, "status_id": 3, "book": {}, "user_book_reads": [old], "open_read": [],
                      "last_finished": [last, old]})
    assert b.finished_on == "2026-02-01" and b.started_on == "2026-01-01"
    b = book_from_ub({"id": 1, "status_id": 2, "book": {}, "user_book_reads": [now], "open_read": [now],
                      "last_finished": []})
    assert b.finished_on is None and b.started_on is None and b.pages == 80      # a read in progress isn't the last one


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("restore tests passed")
