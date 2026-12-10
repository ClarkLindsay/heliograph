import os
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import similar
from heliograph.hardcover import Book
from test_engine import make


def row(i, title, series=None, pos=None):
    return {"id": i, "title": title, "slug": title.lower(), "release_year": 2020, "users_count": 5,
            "cached_image": {"url": f"https://img.example/{i}.jpg"},
            "contributions": [{"contribution": None, "author": {"name": "A. Writer"}},
                              {"contribution": "Narrator", "author": {"name": "N. Voice"}}],
            "book_series": [{"series_id": series, "position": pos, "series": {"name": f"S{series}"}}] if series else []}


BOOK = {"id": 1, "cached_similar_book_ids": [5, {"id": 4}, 3, 2, 1, "x", 9],    # 9: Hardcover has no such book
        "book_series": [{"series_id": 70}]}
ROWS = [row(2, "Two"), row(3, "Same Series", series=70, pos=4), row(4, "Four", series=80, pos=2.5), row(5, "Five")]


def test_pick():
    got = similar.pick(BOOK, ROWS, own_books={2})
    # Hardcover's order; yours (2), this one (1), this series (3) and unknown ids left out
    assert [x["book_id"] for x in got] == [5, 4]
    assert got[1]["series"] == "S80 #2.5" and got[0]["series"] is None
    assert got[0]["authors"] == ["A. Writer"] and got[0]["cover"] == "https://img.example/5.jpg"
    many = {"id": 1, "cached_similar_book_ids": list(range(100, 130)), "book_series": []}
    assert len(similar.pick(many, [row(i, str(i)) for i in range(100, 130)], set())) == similar.SHOWN
    assert similar.pick({"id": 1, "cached_similar_book_ids": None}, [], set()) == []


def test_engine_kept_and_added():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.user_id = 7
        eng.state.upsert_book(Book(10, "Mine", book_id=1, status="read"), time.time())
        eng.state.upsert_book(Book(11, "No Hardcover book"), time.time())
        calls = []
        shelf = [{"book_id": 1}, {"book_id": 2}]

        def q(query, v):
            calls.append(query.split("(")[1].split(":")[0].strip() if "(" in query else query)
            if "books_by_pk" in query:
                return {"books_by_pk": BOOK}
            if "user_books" in query:
                return {"user_books": list(shelf)}
            return {"books": ROWS}
        hc._q = q
        hc.add_want_to_read = mock.Mock(return_value=99)
        eng.hc = lambda: hc
        assert [x["title"] for x in eng.similar_books(10)["books"]] == ["Five", "Four"]
        n = len(calls)
        eng.similar_books(10)
        assert len(calls) == n                                       # kept for a day, and your shelves for 10 min
        r = eng.similar_want(10, 5)
        hc.add_want_to_read.assert_called_once_with(5)
        assert [x["title"] for x in r["books"]] == ["Four"] and eng.wake.is_set()
        try:
            eng.similar_want(10, 3)                                  # never shown: refused
            raise AssertionError("expected a refusal")
        except ValueError:
            pass
        try:
            eng.similar_books(11)
            raise AssertionError("expected a refusal")
        except ValueError as e:
            assert "isn't linked" in str(e)
        eng.similar_books(10, force=True)
        assert len(calls) > n


if __name__ == "__main__":
    for t in (test_pick, test_engine_kept_and_added):
        t()
    print("similar tests passed")
