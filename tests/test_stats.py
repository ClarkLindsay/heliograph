import os
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import stats
from test_engine import make


def read(title, finished, pages=300, rating=None, audio=False, seconds=None, days=None, author="A. Writer",
         book_id=None, genres=()):
    return {"title": title, "authors": [author], "finished": finished, "pages": None if audio else pages,
            "seconds": seconds, "audio": audio, "rating": rating, "days": days, "book_id": book_id or hash(title),
            "genres": list(genres), "cover": None}


READS = [read("Old", "2024-03-02", rating=3),
         read("Dune", "2026-01-10", pages=600, rating=4.5, days=20, genres=["Sci-Fi"]),
         read("Dune", "2026-02-01", pages=600, rating=4.5, days=9, book_id=hash("Dune"), genres=["Sci-Fi"]),
         read("Carl", "2026-02-20", audio=True, seconds=7200 * 9, rating=5, days=4, author="M. Dinniman",
              genres=["LitRPG", "Sci-Fi"]),
         read("Emma", "2026-12-09", pages=400, author="J. Austen", days=30)]


def test_ranges():
    today = date(2026, 12, 10)
    assert stats.span("30d", today)[:2] == (date(2026, 11, 11), today)
    assert stats.span("12m", today)[0] == date(2026, 1, 1)
    assert stats.span("12m", date(2026, 3, 4))[0] == date(2025, 4, 1)
    assert stats.span("year", today) == (date(2026, 1, 1), today, "2026 so far")
    assert stats.span("last-year", today)[:2] == (date(2025, 1, 1), date(2025, 12, 31))
    try:
        stats.span("forever")
        raise AssertionError("expected a refusal")
    except ValueError:
        pass


def test_numbers():
    s = stats.stats(READS, date(2026, 1, 1), date(2026, 12, 10), "2026 so far")
    assert (s["books"], s["distinct"], s["rereads"]) == (4, 3, 1)
    assert s["pages"] == 1600 and s["pages_a_day"] == round(1600 / 344, 1)
    assert s["hours"] == 18 and s["audiobooks"] == 1
    assert s["average"] == round((4.5 + 4.5 + 5) / 3, 2) and s["rated"] == 3
    assert {r["stars"]: r["books"] for r in s["ratings"]}[4.5] == 2
    assert s["median_days"] == 20                       # of 4, 9, 20, 30
    assert s["authors"][0] == {"name": "A. Writer", "books": 2, "slug": None}
    assert s["genres"][0] == {"name": "Sci-Fi", "books": 3, "slug": None}
    # with Hardcover's address for the author, the page links the name to it
    linked = [dict(r, author_slugs={"A. Writer": "a-writer"}, genre_slugs={"Sci-Fi": "science-fiction"}) for r in READS]
    ls = stats.stats(linked, date(2026, 1, 1), date(2026, 12, 10))
    assert ls["authors"][0]["slug"] == "a-writer" and ls["genres"][0]["slug"] == "science-fiction"
    assert s["by"] == "month" and len(s["periods"]) == 12
    assert [p["books"] for p in s["periods"]][:3] == [1, 2, 0] and s["periods"][1]["pages"] == 600
    assert s["periods"][0]["label"] == "Jan" and s["last"]["title"] == "Emma"
    # all time: from your first finished read, by year past two years
    s = stats.stats(READS, stats.EARLIEST, date(2026, 12, 10), "All time")
    assert s["start"] is None and s["by"] == "year"
    assert [(p["label"], p["books"]) for p in s["periods"]] == [("2024", 1), ("2025", 0), ("2026", 4)]
    # across a new year, months carry the year
    s = stats.stats(READS, date(2025, 12, 1), date(2026, 1, 31))
    assert [p["label"] for p in s["periods"]] == ["Dec 25", "Jan 26"]
    assert stats.stats(READS, date(2025, 5, 1), date(2025, 6, 1))["books"] == 0


def test_engine():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.user_id = 7
        asked = []

        def q(query, v):
            asked.append((v["a"], v["b"]))
            return {"user_book_reads": [
                {"started_at": "2026-01-01", "finished_at": "2026-01-10", "edition": {"pages": 600},
                 "user_book": {"rating": 4, "book": {"id": 1, "title": "Dune", "contributions": []}}}]}
        hc._q = q
        eng.hc = lambda: hc
        s = eng.reading_stats(start="2026-01-01", end="2026-01-31")
        assert s["books"] == 1 and s["pages"] == 600 and asked == [("2026-01-01", "2026-01-31")]
        eng.reading_stats(start="2026-01-01", end="2026-01-31")
        assert len(asked) == 1                          # kept ten minutes
        for bad in ({"start": "2026-02-01", "end": "2026-01-01"}, {"start": "Jan 1"}):
            try:
                eng.reading_stats(**bad)
                raise AssertionError("expected a refusal")
            except ValueError:
                pass


if __name__ == "__main__":
    for t in (test_ranges, test_numbers, test_engine):
        t()
    print("stats tests passed")
