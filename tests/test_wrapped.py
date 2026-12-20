import os
import sys
import tempfile
from datetime import date
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import wrapped, sharecard
from test_engine import make


def read(title, fin, start=None, rating=None, pages=300, author="A. Writer", audio=False, secs=None, year=2000,
         bid=None,
         genres=("Fantasy",), moods=("Adventurous",)):
    return {"started_at": start, "finished_at": fin,
            "edition": {"pages": None if audio else pages, "audio_seconds": secs,
                        "reading_format_id": 2 if audio else 1,
                        "cached_image": {"url": f"https://assets.hardcover.app/{title}.jpg"}},
            "user_book": {"rating": rating,
                          "book": {"id": bid or hash(title) % 10000, "title": title, "pages": pages,
                                   "release_year": year,
                          "cached_tags": {"Genre": [{"tag": g, "tagSlug": g.lower().replace(" ", "-")}
                                                    for g in genres],
                                          "Mood": [{"tag": m} for m in moods]},
                          "contributions": [{"contribution": None, "author": {"name": author, "slug": author.lower()}},
                                            {"contribution": "Narrator", "author": {"name": "Voice"}}]}}}


ROWS = [read("Dune", "2026-03-02", "2026-02-20", 5, 600, "Frank Herbert", year=1965,
             genres=("Science fiction", "Classics")),
        read("Emma", "2026-03-20", "2026-03-18", 4, 400, "Jane Austen", year=1815, genres=("Classics",),
             moods=("Funny",)),
        read("Dune Messiah", "2026-07-01", None, 4.5, 250, "Frank Herbert", year=1969, genres=("Science fiction",)),
        read("Audio", "2026-11-05", "2026-11-01", None, author="Someone", audio=True, secs=36000),
        read("Dune", "2026-12-01", "2026-11-28", 5, 600, "Frank Herbert", year=1965,
             genres=("Science fiction", "Classics")),
        read("Old", "2025-12-31", "2025-12-01", 3)]


def test_each_page_is_a_picture():
    from heliograph import storycard
    from PIL import Image
    import io
    s = wrapped.summarize(2026, [wrapped.entry(r) for r in ROWS])
    s.update(so_far=True, through="2026-12-19", last_year={"year": 2025, "books": 3, "pages": 900, "same_date": True})
    pages = storycard.pages(s)
    assert [k for k, _ in pages] == list(storycard.KINDS)                  # the story's pages, in its order
    author = dict(pages)["author"]
    assert ("sub", "3 books, out of 3 authors you read") in author
    for i, (k, blocks) in enumerate(pages):
        im = Image.open(io.BytesIO(storycard.render(blocks, i, {})))
        assert im.size == (1080, 1920), k
    assert [k for k, _ in storycard.pages(dict(s, books=0))] == ["intro"]  # nothing finished: nothing else to share


def test_summary_of_a_year():
    rows = ROWS[:]
    rows[4]["user_book"]["book"]["id"] = rows[0]["user_book"]["book"]["id"]
    s = wrapped.summarize(2026, [wrapped.entry(r) for r in rows])
    assert s["books"] == 5 and s["distinct"] == 4 and s["rereads"] == 1             # 2025's read left out
    assert s["pages"] == 600 + 400 + 250 + 600 and s["hours"] == 10 and s["audiobooks"] == 1
    assert (s["months"] == [0, 0, 2, 0, 0, 0, 1, 0, 0, 0, 1, 1]
            and s["busiest"] == {"month": "March", "books": 2, "tied": ["March"]})
    # narrators aren't authors
    assert s["top_author"]["name"] == "Frank Herbert" and s["top_author"]["books"] == 3 and s["authors"] == 3
    assert len(s["top_author"]["covers"]) == 2                  # a tile for each of their books: Dune read twice
    assert s["genres"][0] == {"name": "Science fiction", "books": 3} and s["genres"][1]["name"] == "Classics"
    assert s["moods"][0] == "Adventurous"
    mine = dict(ROWS[0],
                user_book=dict(ROWS[0]["user_book"],
                               edition={"cached_image": {"url": "https://assets.hardcover.app/mine.jpg"}}))
    # your edition's cover, as on the Books page
    assert wrapped.entry(mine)["cover"] == "https://assets.hardcover.app/mine.jpg"
    assert wrapped.entry(ROWS[1])["cover"] == "https://assets.hardcover.app/Emma.jpg"       # else the read's edition
    e = wrapped.entry(ROWS[1])
    assert e["author_slugs"] == {e["authors"][0]: e["authors"][0].lower()}      # the narrator isn't an author
    assert e["genre_slugs"] and all(v == k.lower().replace(" ", "-") for k, v in e["genre_slugs"].items())
    slugs = {}
    wrapped._tags({"cached_tags": {"Genre": [{"tag": "litrpg", "tagSlug": "litrpg"}]}}, "Genre", slugs=slugs)
    assert slugs == {"LitRPG": "litrpg"}                 # the tidied name keeps Hardcover's address
    assert wrapped._tags({"cached_tags": {"Genre": [{"tag": "litrpg"}, {"tag": "LitRPG"}, {"tag": "space opera"}]}},
                         "Genre") == ["LitRPG", "Space opera"]
    assert s["average"] == round((5 + 4 + 4.5 + 5) / 4, 2) and s["five_stars"] == 2
    assert [f["title"] for f in s["favorites"]] == ["Dune", "Dune Messiah", "Emma"]   # a book once, however often read
    assert s["favorites"][0]["finished"] == "2026-12-01"                                # its latest read
    # tied at five stars: a reread first, then one on your Hardcover Favorites, then the latest finished
    five = [read(t, d, None, 5) for t, d in (("Ash", "2026-02-01"), ("Bell", "2026-05-01"), ("Cold", "2026-09-01"))]
    for i, r in enumerate(five):
        r["user_book"]["book"]["id"] = 900 + i
    ranked = lambda rows, loved=(): [f["title"] for f in wrapped.summarize(  # noqa: E731
        2026, [wrapped.entry(r) for r in rows], loved=loved)["favorites"]]
    assert ranked(five) == ["Cold", "Bell", "Ash"]
    assert ranked(five, loved={900}) == ["Ash", "Cold", "Bell"]
    again = read("Bell", "2026-06-01", None, 5)
    again["user_book"]["book"]["id"] = 901
    assert ranked(five + [again], loved={900}) == ["Bell", "Ash", "Cold"]
    assert s["longest"]["title"] == "Dune" and s["fastest"]["title"] == "Emma" and s["fastest"]["days"] == 3
    assert s["oldest"]["title"] == "Emma" and s["first"]["title"] == "Dune" and s["last"]["title"] == "Dune"
    assert wrapped.summarize(2024, [wrapped.entry(r) for r in rows])["books"] == 0
    for n in (1, 5, 16, 27, 60, 150):                  # all the covers always fit their space
        cols, rows, cw, ch, gap = sharecard.cover_grid(n, 960, 930)
        assert (cols * rows >= n and rows * ch + (rows - 1) * gap <= 930
                and cols * cw + (cols - 1) * gap <= 960), (n, cols, rows, cw)
    assert sharecard.cover_grid(27, 960, 930)[0] == 7
    png = sharecard.render_year(s, [])
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 10000
    assert sharecard.render_year({"year": 2024, "books": 0}, [])[:4] == b"\x89PNG"


def test_offered_once_then_kept():
    assert wrapped.season_year(date(2026, 12, 9)) == 2026 and wrapped.season_year(date(2027, 1, 20)) == 2026
    assert wrapped.season_year(date(2026, 6, 1)) is None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        calls = []
        hc.user_id = 7
        def q(query, v):
            calls.append(v)
            if v.get("fail"):
                raise RuntimeError("down")
            return {"user_book_reads": [r for r in ROWS if v["a"] <= r["finished_at"][:10] <= v["b"]]}
        hc._q = q
        eng.hc = lambda: hc
        with mock.patch.object(wrapped, "season_year", return_value=2026):
            assert eng.wrapped_status() == {"offer": 2026, "saved": []}
            assert eng.wrapped_dismiss(2026) == {"saved": [2026]}
            assert eng.wrapped_status() == {"offer": None, "saved": [2026]}            # seen: not offered again
        with mock.patch.object(wrapped, "season_year", return_value=2023):
            # a year with no books isn't offered
            assert eng.wrapped_status()["offer"] is None
        hc._q = lambda query, v: (_ for _ in ()).throw(RuntimeError("Hardcover down"))
        assert eng.wrapped(2026)["books"] == 5                                         # the kept copy
        try:
            eng.wrapped(2019)
            assert False
        except RuntimeError:
            pass
        try:
            eng.wrapped(1990)
            assert False
        except ValueError:
            pass


def test_one_month():
    reads = [wrapped.entry(r) for r in ROWS]
    s = wrapped.summarize(2026, reads, 3)
    assert s["books"] == 2 and s["name"] == "March 2026" and s["month"] == 3 and s["pages"] == 1000
    assert wrapped.summarize(2026, reads, 4) == dict(wrapped.summarize(2026, reads, 4), books=0, name="April 2026")
    assert wrapped.days_of(2028, 2) == (date(2028, 2, 1), date(2028, 2, 29))
    assert wrapped.before(2026, 1) == (2025, 12) and wrapped.before(2026, 3) == (2026, 2)
    assert wrapped.so_far(2026, date(2026, 12, 1), 12)["so_far"]
    assert not wrapped.so_far(2026, date(2026, 12, 31), 12)["so_far"]
    assert not wrapped.so_far(2026, date(2026, 12, 1), 11)["so_far"]
    was = [{"finished": d, "pages": 100} for d in ("2026-01-05", "2026-01-31", "2026-02-20", "2026-02-28")]
    assert wrapped.compare(2026, was, date(2026, 6, 1), 2) == {"year": 2026, "name": "January", "books": 2,
                                                               "pages": 200, "same_date": False}
    c = wrapped.compare(2026, was, date(2026, 3, 22), 3)              # still going: only up to the same day
    assert c["books"] == 1 and c["same_date"] and c["name"] == "February"
    assert wrapped.compare(2026, was, date(2026, 3, 31), 3)["books"] == 2        # there's no February 31st
    assert wrapped.compare(2026, [{"finished": "2025-12-30", "pages": None}], date(2026, 6, 1), 1)["books"] == 1
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, eng = make(tmp)
        hc.user_id, asked = 7, []
        hc._q = lambda query, v: asked.append((v["a"], v["b"])) or {
            "user_book_reads": [r for r in ROWS if v["a"] <= r["finished_at"] <= v["b"]]}
        s = eng.wrapped("2026", "03")
        assert s["books"] == 2 and asked == [("2026-02-01", "2026-03-31")] and s["last_year"] is None
        assert eng.wrapped_seen() == []                                 # a month isn't one of the years kept
        hc._q = lambda *a: (_ for _ in ()).throw(RuntimeError("down"))
        assert eng.wrapped(2026, 3)["books"] == 2
        offline = mock.patch("heliograph.engine.requests.get", side_effect=OSError)
        with mock.patch.object(sharecard, "render_year", return_value=b"png"), offline:
            assert eng.wrapped_card(2026, 3) == (b"png", "march-2026-in-books.png")
        for bad in ((2026, 13), (date.today().year + 1, 1)):
            try:
                eng.wrapped(*bad)
                raise AssertionError("no such month")
            except ValueError:
                pass
    long = dict(wrapped.summarize(2026, reads, 3), name="September 2026", so_far=True)
    assert sharecard.render_year(long)[:4] == b"\x89PNG"


def test_this_year_so_far_and_last_year():
    def read(day, pages=300):
        return {"finished": day, "pages": pages}
    reads = [read("2025-02-01"), read("2025-06-30", 100), read("2025-11-20"), read("2026-03-01")]
    # a year still going on is measured against last year up to the same date
    assert wrapped.compare(2026, reads, date(2026, 7, 1)) == {"year": 2025, "name": "2025", "books": 2, "pages": 400,
                                                              "same_date": True}
    assert wrapped.so_far(2026, date(2026, 7, 1)) == {"so_far": True, "through": "2026-07-01"}
    # a finished year against the whole year before
    assert wrapped.compare(2026, reads, date(2027, 1, 3)) == {"year": 2025, "name": "2025", "books": 3, "pages": 700,
                                                              "same_date": False}
    assert wrapped.so_far(2026, date(2027, 1, 3)) == {"so_far": False}
    assert wrapped.so_far(2026, date(2026, 12, 31)) == {"so_far": False}      # the last day counts as the whole year
    assert wrapped.compare(2025, reads, date(2026, 7, 1)) is None              # nothing finished in 2024


def test_reading_goal_and_pace():
    g = {"goal": 40, "progress": 20, "metric": "book", "start_date": "2026-01-01", "end_date": "2026-12-31",
         "description": "2026 Reading Goal"}
    v = wrapped.goal_view(g, date(2026, 7, 2))                     # day 183 of 365: 20.05 expected
    assert v["pace"] == "Right on pace" and v["percent"] == 50 and v["days_left"] == 183 and not v["reached"]
    assert wrapped.goal_view(dict(g, progress=25), date(2026, 7, 2))["pace"] == "5 books ahead of pace"
    assert (wrapped.goal_view(dict(g, progress=10), date(2026, 7, 2))["pace"]
            == "10 books behind pace: about 5 a month to finish")
    assert (wrapped.goal_view(dict(g, progress=30), date(2026, 12, 10))["pace"]
            == "8 books behind pace: 10 books in 22 days to finish")
    assert wrapped.goal_view(dict(g, progress=30), date(2027, 1, 5))["pace"] == "Ended with 30 of 40 books"
    done = wrapped.goal_view(dict(g, goal=10, progress=16), date(2026, 12, 10))
    assert done["reached"] and done["percent"] == 160
    assert done["pace"] == "Goal reached: 16 of 10 books, 6 more than planned"
    pages = wrapped.goal_view(dict(g, goal=10000, progress=3000, metric="page"), date(2026, 9, 1))
    assert pages["pace"] == "3,685 pages behind pace: about 58 pages a day to finish", pages["pace"]
    # the goal running today, else the latest
    old = dict(g, start_date="2025-01-01", end_date="2025-12-31")
    assert wrapped.pick_goal([g, old], date(2026, 3, 1)) is g
    assert wrapped.pick_goal([g, old], date(2025, 3, 1)) is old
    assert wrapped.pick_goal([g, old], date(2028, 3, 1)) is g and wrapped.pick_goal([], date(2026, 1, 1)) is None


if __name__ == "__main__":
    for t in (test_each_page_is_a_picture,
              test_this_year_so_far_and_last_year, test_reading_goal_and_pace, test_summary_of_a_year, test_one_month,
              test_offered_once_then_kept):
        try:
            t()
        except Exception:
            print("FAILED", t.__name__)
            raise
    print("wrapped tests passed")
