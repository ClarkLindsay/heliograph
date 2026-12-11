import os
import sys
import tempfile
import time
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import about
from heliograph.hardcover import Book
from test_engine import make

AUTHOR = {"id": 1, "name": "A. Writer", "slug": "a-writer", "bio": "Born  in\n\nOhio.", "born_year": 1950,
          "cached_image": {"url": "https://img.example/a.png"}}
BOOK = {"id": 2, "contributions": [{"contribution": "Author", "author": AUTHOR},
                                   {"contribution": None, "author": AUTHOR},
                                   {"contribution": "Narrator", "author": {"id": 2, "name": "N. Voice"}}],
        "book_series": [{"position": 9, "featured": False, "compilation": False,
                         "series": {"id": 8, "name": "Publisher Line", "slug": "line"}},
                        {"position": 2, "featured": True, "compilation": False,
                         "series": {"id": 7, "name": "Saga", "slug": "saga"}},
                        {"position": 1, "featured": False, "compilation": True,
                         "series": {"id": 6, "name": "Box", "slug": "box"}}]}


def spot(pos, i, title, users=1, released="2001-01-01"):
    return {"position": pos, "book": {"id": i, "title": title, "slug": title.lower(), "users_count": users,
                                      "release_date": released, "release_year": None, "cached_image": None}}


ROWS = [{"id": 7, "name": "Saga", "slug": "saga", "book_series": [
    spot(0, 90, "Side Book"),
    spot(1, 1, "One", 50), spot(1, 11, "Eins", 2), spot(1.5, 15, "Between"), spot(2, 2, "Two", 40),
    spot(2.5, 25, "Mine Between"), spot(3, 3, "Three", 30), spot(4, 4, "Four", 5, "2030-05-01")]}]
SHELF = [Book(100, "Eins", authors=["a. writer"], book_id=11, status="read", cover="https://img.example/eins.jpg"),
         Book(101, "Two", authors=["A. Writer"], book_id=2, status="reading"),
         Book(102, "Mine Between", authors=["Someone Else"], book_id=25, status="want")]


def test_view():
    r = about.view(about.keep(BOOK, ROWS), SHELF[1], SHELF, today=date(2026, 12, 11))
    s = r["series"]
    # every numbered book, #0 and #1.5 left out, #2.5 kept because it's yours; your own record of a book stands for it
    assert [(x["position"], x["title"], x["status"], x["this"]) for x in s["books"]] == [
        (1, "Eins", "read", False), (2, "Two", "reading", True), (2.5, "Mine Between", "want", False),
        (3, "Three", None, False), (4, "Four", None, False)]
    assert s["books"][0]["cover"] == "https://img.example/eins.jpg" and "ids" not in s["books"][0]
    assert (s["name"], s["position"], s["read"], s["out"], s["total"]) == ("Saga", 2, 1, 3, 4)
    assert r["also"] == [{"name": "Publisher Line", "slug": "line", "position": 9}]       # box sets aren't series
    assert len(r["authors"]) == 1
    a = r["authors"][0]
    assert (a["name"], a["slug"], a["bio"], a["shelved"], a["read"]) == ("A. Writer", "a-writer", "Born in Ohio.", 2, 1)


def test_no_series_and_long_bio():
    book = {"id": 2, "contributions": [{"contribution": "", "author": dict(AUTHOR, bio="word " * 900)}]}
    r = about.view(about.keep(book, []), SHELF[1], SHELF)
    assert r["series"] is None and r["also"] == [] and r["authors"][0]["bio"].endswith("word…")
    assert len(r["authors"][0]["bio"]) <= about.BIO + 1
    assert about.view(about.keep({}, []), SHELF[1], []) == {"also": [], "authors": [], "series": None}


def test_engine_keeps_it():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        for b in SHELF + [Book(103, "No Hardcover book")]:
            eng.state.upsert_book(b, time.time())
        hc._q = mock.Mock(side_effect=lambda q, v: {"books_by_pk": BOOK} if "books_by_pk" in q else {"series": ROWS})
        eng.hc = lambda: hc
        assert eng.book_about(101)["series"]["read"] == 1 and hc._q.call_count == 2
        eng.state.upsert_book(Book(104, "Three", book_id=3, status="read"), time.time())
        assert eng.book_about(101)["series"]["read"] == 2 and hc._q.call_count == 2   # kept, with your shelves as now
        try:
            eng.book_about(103)
            raise AssertionError("expected a refusal")
        except ValueError as e:
            assert "isn't linked" in str(e)


if __name__ == "__main__":
    for t in (test_view, test_no_series_and_long_bio, test_engine_keeps_it):
        t()
    print("about tests passed")
