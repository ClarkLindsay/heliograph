import os
import sys
import tempfile
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import series
from test_engine import make


def ub(book_id, status, *memberships, last=""):
    return {"status_id": status, "last_read_date": last,
            "book": {"id": book_id, "book_series": [{"position": p, "series": {"id": s}} for s, p in memberships]}}


def sbook(pos, book_id, title, users=10, released="2020-01-01", year=None):
    return {"position": pos, "book": {"id": book_id, "title": title, "slug": title.lower().replace(" ", "-"),
                                      "release_date": released, "release_year": year, "users_count": users,
                                      "cached_image": {"url": f"https://img.example/{book_id}.jpg"},
                                      "contributions": [{"contribution": None, "author": {"name": "A. Writer"}},
                                                        {"contribution": "Narrator", "author": {"name": "N. Voice"}}]}}


MINE = [ub(11, 3, (1, 1), last="2026-01-05"), ub(12, 3, (1, 2), last="2026-02-01"),   # Carl: read 1 and 2,
        ub(13, 2, (1, 3)),                                                             # reading 3
        ub(21, 3, (2, 1), (5, 4), last="2026-06-01"),                                  # a book in two series
        ub(31, 3, (3, 1), last="2025-01-01"), ub(32, 5, (3, 2)),                       # Did Not Finish: dropped
        ub(41, 3, (4, 1), last="2026-03-01"),
        ub(51, 1, (6, 1))]                                                             # only Want to Read
ROWS = [
    {"id": 1, "name": "Carl", "slug": "carl", "book_series": [
        sbook(1, 11, "Carl One"), sbook(2, 12, "Carl Two"), sbook(3, 13, "Carl Three"),
        sbook(3.5, 99, "Carl Novella"),                                     # novellas are skipped
        sbook(4, 140, "Carl Vier", users=2), sbook(4, 14, "Carl Four", users=900)]},  # the most read stands for #4
    {"id": 2, "name": "Saga", "slug": "saga", "book_series": [
        sbook(1, 21, "Saga One"), sbook(2, 22, "Saga Two", released="2030-05-01")]},  # not out yet
    {"id": 3, "name": "Dropped", "slug": "d", "book_series": [sbook(3, 33, "Dropped Three")]},
    {"id": 4, "name": "Untitled", "slug": "u", "book_series": [sbook(2, 42, "Untitled Vol 2", released=None)]},
    {"id": 5, "name": "Universe", "slug": "x", "book_series": [sbook(5, 22, "Saga Two", released="2030-05-01")]},
]


def test_suggestions():
    r = series.suggestions(MINE, ROWS, today=date(2026, 12, 10))
    assert [(x["series"], x["position"], x["title"]) for x in r["next"]] == [("Carl", 4, "Carl Four")]
    carl = r["next"][0]
    assert carl["after"] == 2 and carl["authors"] == ["A. Writer"] and carl["cover"] == "https://img.example/14.jpg"
    assert sorted([{"release_date": None, "release_year": None}, {"release_date": None, "release_year": 2027},
                   {"release_date": "2028-01-05", "release_year": 2028},
                   {"release_date": "2027-06-01", "release_year": 2027}], key=series._due) == [
        {"release_date": "2027-06-01", "release_year": 2027}, {"release_date": None, "release_year": 2027},
        {"release_date": "2028-01-05", "release_year": 2028}, {"release_date": None, "release_year": None}]
    # not out yet (or no date at all): coming, soonest first; the same book in two series once
    assert [(x["series"], x["title"]) for x in r["coming"]] == [("Saga", "Saga Two"), ("Untitled", "Untitled Vol 2")]
    assert series.shelves(MINE).keys() == {1, 2, 4, 5}                 # 3: a DNF; 6: nothing finished
    # hidden series aren't looked at, and the order is the series you read in most recently
    r = series.suggestions(MINE + [ub(61, 3, (7, 1), last="2026-11-30")],
                           ROWS + [{"id": 7, "name": "New", "slug": "n", "book_series": [sbook(2, 72, "New Two")]}],
                           hidden={1}, today=date(2026, 12, 10))
    assert [x["series"] for x in r["next"]] == ["New"]
    # released this year with no exact date: out only once the year is over
    rows = [{"id": 4, "name": "Untitled", "slug": "u", "book_series": [sbook(2, 42, "V2", released=None, year=2026)]}]
    assert series.suggestions(MINE, rows, today=date(2026, 12, 10))["coming"][0]["title"] == "V2"
    assert series.suggestions(MINE, rows, today=date(2027, 1, 2))["next"][0]["title"] == "V2"


def test_kept_added_and_hidden():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.user_id = 7
        calls = []

        def q(query, v):
            calls.append(query)
            return {"user_books": MINE} if "user_books" in query else {"series": ROWS}
        hc._q = q
        hc.add_want_to_read = mock.Mock(return_value=555)
        eng.hc = lambda: hc
        r = eng.series_next()
        assert [x["title"] for x in r["next"]] == ["Carl Four"] and len(calls) == 2
        eng.series_next()
        assert len(calls) == 2                                           # kept for 6 hours
        eng.series_next(force=True)
        assert len(calls) == 4
        r = eng.series_want(14)
        hc.add_want_to_read.assert_called_once_with(14)
        assert r["next"] == [] and eng.wake.is_set()                     # gone from the list; the sync wakes up
        try:
            eng.series_want(14)                                          # not a suggestion (any more): refused
            raise AssertionError("expected a refusal")
        except ValueError:
            pass
        r = eng.series_hide(2)
        assert r["hidden"] == 1 and [x["series"] for x in r["coming"]] == ["Untitled"]
        assert eng.series_unhide_all()["hidden"] == 0


def test_want_to_read_on_hardcover():
    from heliograph.hardcover import HardcoverClient, HardcoverError
    hc = HardcoverClient("TOKEN")
    ok = mock.Mock(status_code=200, json=lambda: {"data": {"insert_user_book": {"id": 98, "error": None}}})
    with mock.patch("requests.post", return_value=ok) as post:
        assert hc.add_want_to_read("14") == 98
    sent = post.call_args[1]["json"]
    assert "insert_user_book" in sent["query"] and sent["variables"] == {"o": {"book_id": 14, "status_id": 1}}
    bad = mock.Mock(status_code=200, json=lambda: {"data": {"insert_user_book": {"id": None, "error": "exists"}}})
    with mock.patch("requests.post", return_value=bad):
        try:
            hc.add_want_to_read(14)
            raise AssertionError("expected an error")
        except HardcoverError as e:
            assert "exists" in str(e)


if __name__ == "__main__":
    for t in (test_suggestions, test_kept_added_and_hidden, test_want_to_read_on_hardcover):
        t()
    print("series tests passed")
