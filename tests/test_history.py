import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph.hardcover import Book
from heliograph.state import State
from test_engine import make


def entries(eng, ub):
    return [(h["service"], h["kind"], h["detail"], h["n"]) for h in reversed(eng.state.history(ub))]


def test_what_was_sent_and_what_failed():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.lib[1] = Book(1, "Old", status="reading", pages=10, total_pages=100)
        eng.run_once()                                                  # baseline: nothing sent, nothing noted
        assert eng.state.history(1) == []
        hc.lib[2] = Book(2, "New", status="reading", pages=20, total_pages=200)
        eng.run_once()
        assert entries(eng, 2) == [("goodreads", "link", "linked to R2", 1),
                                   ("goodreads", "status", "Reading", 1),
                                   ("goodreads", "progress", "page 20 of 200", 1)]
        hc.lib[2].pages = 60
        p.fail = RuntimeError("Goodreads answered 503")
        eng.run_once()
        eng.run_once()
        eng.run_once()                                                  # retried every cycle: one entry, counted
        assert entries(eng, 2)[-1] == ("goodreads", "error", "failed: Goodreads answered 503", 3)
        p.fail = None
        hc.lib[2].status, hc.lib[2].rating = "read", 4.5
        eng.run_once()
        assert entries(eng, 2)[-2:] == [("goodreads", "status", "Read", 1), ("goodreads", "rating", "4.5 stars", 1)]
        eng.unlink(2, "goodreads")
        eng.set_skip(2, "goodreads", True)
        assert [e[2] for e in entries(eng, 2)[-2:]] == ["unlinked by you", "set to never sync"]
        # a book gone from Hardcover takes its history with it
        eng.state.delete_book(2)
        assert eng.state.history(2) == []


def test_no_match_and_dry_run():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.run_once()
        p.find = lambda b, i=True, t=True: None
        hc.lib[3] = Book(3, "Obscure", status="want")
        eng.run_once()
        assert entries(eng, 3) == [("goodreads", "nomatch", "no confident match found", 1)]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp, initial="import_all", dry=True)
        hc.lib[1] = Book(1, "Dune", status="reading", pages=5, total_pages=100)
        eng.run_once()
        assert eng.state.history(1) == []


def test_only_the_latest_100_are_kept():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        st = State(os.path.join(tmp, "s.db"))
        for i in range(130):
            st.add_history(7, "goodreads", "progress", f"page {i}", 1000 + i)
        st.add_history(8, "goodreads", "status", "Read", 5000)
        h = st.history(7)
        assert len(h) == 100 and h[0]["detail"] == "page 129" and h[-1]["detail"] == "page 30"
        assert len(st.history(8)) == 1                                  # each book keeps its own 100


if __name__ == "__main__":
    for t in (test_what_was_sent_and_what_failed, test_no_match_and_dry_run, test_only_the_latest_100_are_kept):
        t()
    print("history tests passed")
