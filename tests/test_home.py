"""Home: what to read next from your Want to Read list, and stars for a book you've just finished."""
import os
import sys
import tempfile
from datetime import date, timedelta
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import nextread
from heliograph.hardcover import Book
from test_engine import make

TODAY = date(2026, 12, 16)


def want(i, title, pages=400, added="2026-12-10", series=(), edition=None, **book):
    return {"id": i, "status_id": 1, "last_read_date": None, "date_added": added, "edition": edition,
            "book": dict({"id": i * 10, "slug": f"b{i}", "title": title, "pages": pages, "release_date": "2020-01-01",
                          "contributions": [{"contribution": None, "author": {"name": "A. Writer"}}],
                          "book_series": [{"position": p, "series": {"id": s, "name": f"Series {s}"}}
                                          for s, p in series]}, **book)}


def been(status, last, *memberships):
    return {"status_id": status, "last_read_date": last,
            "book": {"id": 1, "book_series": [{"position": p, "series": {"id": s}} for s, p in memberships]}}


def titles(rounds):
    return [[(b["why"], b["title"]) for b in r] for r in rounds]


def test_three_to_choose_from():
    mine = [been(3, "2026-02-01", (1, 2)), been(3, "2026-09-01", (2, 1)), been(3, "2026-10-01", (3, 1)),
            been(5, "2026-10-02", (3, 2))]
    books = [want(1, "Old Series Next", series=[(1, 3)]), want(2, "New Series Next", series=[(2, 2)]),
             want(3, "Dropped Series", series=[(3, 3)]), want(4, "Too Far Ahead", series=[(1, 5)]),
             want(5, "Tiny", 90, "2026-12-01"), want(6, "Small", 200), want(7, "Oldest", 900, "2019-05-01"),
             want(8, "Old", 500, "2024-01-01"),
             want(9, "Not Out", 50, "2018-01-01", release_date="2027-03-01"),
             want(10, "No Date", 300, "2026-12-15", release_date=None)]
    r = nextread.rounds(books, mine, TODAY)
    assert titles(r) == [[("series", "New Series Next"), ("short", "Tiny"), ("waiting", "Oldest")],
                         [("series", "Old Series Next"), ("short", "Small"), ("waiting", "Old")],
                         [("short", "No Date")]], titles(r)
    assert r[0][0]["series"] == "Series 2" and r[0][0]["position"] == 2 and r[0][1]["pages"] == 90
    assert r[0][2]["added"] == "2019-05-01" and r[0][0]["authors"] == ["A. Writer"]
    # the audiobook you picked shows its length in hours; a long book is never "short"
    ed = {"reading_format_id": 2, "audio_seconds": 18100, "pages": None}
    r = nextread.rounds([want(1, "Audio", 180, edition=ed), want(2, "Long", 800)], [], TODAY)
    assert titles(r) == [[("short", "Audio")]] and r[0][0]["hours"] == 5
    assert nextread.rounds([], mine, TODAY) == []


def test_only_while_youre_not_reading():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.user_id, calls = 7, []
        rows = [want(1, "Tiny", 90), want(2, "Small", 200), want(3, "Unknown Here", 100)]
        hc._q = lambda q, v: calls.append(q) or {"want": rows, "been": []}
        eng.hc = lambda: hc
        for i, t in ((1, "Tiny"), (2, "Small")):
            eng.state.upsert_book(Book(i, t, status="want"), 0)
        eng.state.upsert_book(Book(9, "Reading", status="reading"), 0)
        assert eng.next_read() == {"rounds": []} and not calls                  # busy with a book
        eng.state.upsert_book(Book(9, "Reading", status="read"), 0)
        assert titles(eng.next_read()["rounds"]) == [[("short", "Tiny")], [("short", "Small")]]
        eng.next_read()
        assert len(calls) == 1                                                  # kept until the list changes
        eng.state.upsert_book(Book(1, "Tiny", status="read"), 0)
        assert titles(eng.next_read()["rounds"]) == [[("short", "Small")]] and len(calls) == 2
        eng.state.upsert_book(Book(2, "Small", status="read"), 0)
        assert eng.next_read() == {"rounds": []} and len(calls) == 2


def day(n):
    return (date.today() - timedelta(days=n)).isoformat()


def test_stars_for_what_you_finished():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        eng.hc = lambda: hc
        hc.update_book = mock.Mock()
        for b in (Book(1, "Today", status="read", finished_on=day(0), cover=""),
                  Book(2, "Last week", status="read", finished_on=day(7), cover="https://img.example/2.jpg"),
                  Book(3, "Long ago", status="read", finished_on=day(60)),
                  Book(4, "Rated", status="read", finished_on=day(1), rating=3),
                  Book(5, "No date", status="read"), Book(6, "Still going", status="reading", finished_on=day(1))):
            hc.lib[b.ub_id] = b
            eng.state.upsert_book(b, 0)
        r = eng.unrated()
        assert [b["title"] for b in r["books"]] == ["Today", "Last week"] and not r["not_bookorbit"]
        eng.wake.clear()
        assert eng.rate_book(1, 4.5) == {"id": 1, "rating": 4.5}
        hc.update_book.assert_called_once_with(1, {"rating": 4.5}, "the rating")
        assert eng.wake.is_set() and eng.state.get_book(1).rating == 4.5
        assert [b["title"] for b in eng.unrated()["books"]] == ["Last week"]
        eng.rate_book(1, 4, was=4.5)                                            # a slip put right
        assert hc.update_book.call_args[0][1] == {"rating": 4.0}
        for bad in (0, 5.5, 3.3, float("nan")):
            try:
                eng.rate_book(1, bad, was=4)
                raise AssertionError(f"{bad} isn't a rating")
            except ValueError:
                pass
        hc.lib[2].rating = 2                                                    # rated on Hardcover in the meantime
        n = hc.update_book.call_count
        try:
            eng.rate_book(2, 5)
            raise AssertionError("a rating that's there is never replaced")
        except ValueError as e:
            assert "already has 2 stars" in str(e) and hc.update_book.call_count == n
        assert eng.unrated()["books"] == []


def test_not_asked_again():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        b = Book(1, "Dune", status="read", finished_on=day(5))
        eng.state.upsert_book(b, 0)
        assert len(eng.unrated()["books"]) == 1
        assert eng.unrated_hide(1)["books"] == [] and eng.unrated()["books"] == []
        b.finished_on = day(1)                                                  # finished again: asked again
        eng.state.upsert_book(b, 0)
        assert len(eng.unrated()["books"]) == 1
        eng.config["bookorbit"].update(url="http://bo", api_key="k", from_hardcover=False)
        assert eng.unrated()["not_bookorbit"]
        eng.config["common"]["ask_rating"] = False
        assert eng.unrated() == {"books": []}
        eng.config["common"]["ask_rating"], eng.dry = True, True
        try:
            eng.rate_book(1, 4)
            raise AssertionError("a dry run writes nothing")
        except ValueError:
            pass


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("home tests passed")
