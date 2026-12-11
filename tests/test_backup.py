"""The daily backup of the Hardcover library, and the library checkup that reads the same data."""
import csv
import io
import json
import os
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import alerts, backup, checkup
from test_engine import make


def ub(i, title="Dune", reads=(), status=3, author="Frank Herbert", **kw):
    return dict({"id": i, "book_id": i * 10, "status_id": status, "rating": 4.5, "date_added": "2026-01-02T00:00:00",
                 "review_raw": None, "book": {"id": i * 10, "slug": f"b{i}", "title": title, "pages": 600,
                                              "contributions": [{"contribution": None, "author": {"name": author}}]},
                 "edition": {"isbn_13": "9780441013593", "reading_format_id": 1, "pages": 610,
                             "publisher": {"name": "Ace"}},
                 "user_book_reads": [{"id": n, "started_at": s, "finished_at": f} for n, (s, f) in enumerate(reads)]},
                **kw)


class HC:
    user_id, username = 7, "reader"
    def __init__(self, books, lists=(), notes=()):
        self.books, self.lists, self.notes, self.calls = list(books), list(lists), list(notes), 0
    def _q(self, q, v=None):
        self.calls += 1
        if "user_books(" in q:
            return {"user_books": [b for b in self.books if b["id"] > v["after"]][:100]}
        if "lists(" in q:
            return {"me": [{"lists": self.lists}]}
        return {"reading_journals": [n for n in self.notes if n["id"] > v["after"]][:200]}


def engine(tmp, hc):
    e = make(tmp)[2]
    e._hc, e.import_dir = hc, Path(tmp) / "imports"
    e.config["common"]["backup"] = True
    return e


TWICE = [("2021-01-01", "2021-02-01"), ("2026-01-01", "2026-02-01")]


def test_everything_is_in_the_backup():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        lists = [{"id": 1, "slug": "owned", "name": "Owned", "list_books": [{"book_id": 10}]},
                 {"id": 2, "slug": "space", "name": "Space", "list_books": [{"book_id": 10}]}]
        hc = HC([ub(i, f"Book {i}", TWICE) for i in range(1, 251)], lists, [{"id": 3, "event": "note", "entry": "hm"}])
        e = engine(tmp, hc)
        e.config["hardcover"]["token"] = "SECRET"
        e.state.save_link(1, "goodreads", remote_id="77")
        s = backup.run(e)
        assert s["last"]["books"] == 250 and s["last"]["reads"] == 500 and len(s["days"]) == 1
        raw, name, _ = backup.download(e, "json")
        d = json.loads(raw)
        assert len(d["books"]) == 250 and d["books"][0]["user_book_reads"][1]["finished_at"] == "2026-02-01"
        assert d["links"]["1"]["goodreads"]["id"] == "77" and d["notes"][0]["entry"] == "hm" and b"SECRET" not in raw
        assert name.endswith(".json")
        data, name, _ = backup.download(e, "csv")
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        r = rows[0]
        assert len(rows) == 250 and name.endswith(".csv") and r["Date Read"] == "2026/02/01", r
        assert r["Read Count"] == "2" and r["My Rating"] == "5" and r["Exclusive Shelf"] == "read"
        assert r["Bookshelves"] == "space, read" and r["Owned Copies"] == "1" and r["Author l-f"] == "Herbert, Frank"
        for bad in ("../../config", "2020-01-01"):
            try:
                backup.download(e, "json", bad)
                raise AssertionError("only days that are listed")
            except KeyError:
                pass


def test_which_copies_stay():
    today = date(2026, 12, 11)
    have = {(today - timedelta(days=n)).isoformat() for n in range(500)}
    stay = backup.keep(have, today.isoformat())
    assert {(today - timedelta(days=n)).isoformat() for n in range(14)} <= stay
    assert "2026-11-01" in stay and "2026-01-01" in stay and "2025-12-01" not in stay and "2026-11-15" not in stay
    assert backup.keep({"2026-12-11"}, "2026-12-11") == {"2026-12-11"}


def test_a_bad_answer_keeps_the_last_copy():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc = HC([ub(1)])
        e = engine(tmp, hc)
        backup.run(e, "2026-12-10")
        hc.books = []
        backup.maybe_run(e)
        s = backup.status(e)
        assert s["days"] == ["2026-12-10"] and "empty library" in s["error"], s
        n = hc.calls
        backup.maybe_run(e)                                   # not again for an hour
        assert hc.calls == n and backup.late(e) is None and "backup" not in alerts.problems(e)[0]
        bad = json.loads(e.state.get("backup_failed"))
        e.state.set("backup_failed", json.dumps(dict(bad, at=0, since=time.time() - 4 * 86400)))
        assert "backup" in alerts.problems(e)[0]
        hc.books = [ub(1)]
        backup.maybe_run(e)
        assert backup.status(e)["error"] is None and len(backup.days(e)) == 2 and backup.late(e) is None
        n = hc.calls
        backup.maybe_run(e)                                   # once a day
        assert hc.calls == n


def test_checkup_finds_likely_mistakes():
    books = [ub(1, "Fine", TWICE), ub(2, "Backwards", [("2026-02-02", "2026-01-01")]),
             ub(3, "Later", [(None, "2027-01-01")]), ub(4, "Undated"),
             ub(5, "Same day", [(None, "2025-05-05"), ("2025-04-01", "2025-05-05")]),
             ub(6, "Across", [("2025-01-01", "2025-03-01"), ("2025-02-01", "2025-04-01")]),
             ub(7, "The Hobbit"), ub(8, "The Hobbit, or There and Back Again", author="J"),
             ub(9, "Hobbit: A Novel", [("2025-01-01", "2025-03-01")]),
             ub(10, "Saga, Volume 1", TWICE), ub(11, "Saga, Volume 2", TWICE),
             ub(12, "Mort: One", TWICE), ub(13, "Reading", [("2026-01-01", None)], status=2)]
    found = checkup.find(books, today="2026-12-11")
    got = {(x["kind"], x["id"]) for x in found}
    assert got == {("backwards", 2), ("future", 3), ("nodate", 4), ("twice", 5), ("overlap", 6), ("nodate", 7),
                   ("nodate", 8), ("duplicate", 7)}, got
    assert found[0]["kind"] == "backwards" and found[0]["slug"] == "b2"
    assert len(checkup.find(books, {found[0]["key"]}, "2026-12-11")) == len(found) - 1


def test_checkup_remembers_whats_fine():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        e = engine(tmp, HC([ub(4, "Undated")]))
        x = e.library_checkup()
        assert len(x["found"]) == 1 and x["books"] == 1
        e.checkup_hide(x["found"][0]["key"])
        x = e.library_checkup()
        assert not x["found"] and x["hidden"] == 1
        e.checkup_hide(None)
        assert len(e.library_checkup()["found"]) == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("backup and checkup tests passed")
