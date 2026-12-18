"""BookOrbit books that aren't on Hardcover -> Want to Read there: which ones, how many at a time, and only once."""
import json
import os
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from heliograph import wantlist as wl  # noqa: E402
from heliograph.hardcover import Book, HardcoverDailyLimit, HardcoverError  # noqa: E402
from test_bookorbit import owned_setup  # noqa: E402


def bo(n, title, author="Ann Author", slug=None, **k):
    return dict({"id": n, "title": title, "authors": [author], "hardcoverId": slug, "hardcoverEditionId": None}, **k)


class HC:
    """Hardcover's books, and your shelves."""
    user_id = 7

    def __init__(self, books, shelves=()):
        self.books, self.shelves = books, set(shelves)      # {slug: (id, title, author)}
        self.added, self.asked, self.fail, self.limit = [], 0, set(), False
        self.editions, self.isbns = {}, {}                  # {edition id: its title}, {ISBN: edition id}

    def _q(self, query, v=None):
        self.asked += 1
        if "books(where: {slug" in query:
            return {"books": [{"id": i, "slug": s, "title": t, "contributions": [
                {"contribution": None, "author": {"name": a}}]} for s, (i, t, a) in self.books.items() if s in v["s"]]}
        if "editions(" in query:
            return {"editions": [{"id": i, "book_id": i // 10, "title": self.editions.get(i), "isbn_13": n} for i, n in
                                 [(i, None) for i in v["i"]] + [(i, n) for n, i in self.isbns.items() if n in v["n"]]]}
        assert "user_books(" in query and "mutation" not in query, query
        return {"user_books": [{"book_id": b} for b in v["b"] if b in self.shelves]}

    def add_book(self, fields):
        if self.limit:
            raise HardcoverDailyLimit(3600, 5000)
        if fields["book_id"] in self.fail:
            raise HardcoverError("nope")
        assert fields["book_id"] not in self.shelves, "would move a book that's already on a shelf"
        self.shelves.add(fields["book_id"])
        self.added.append(fields)
        return 1000 + fields["book_id"]


def setup(tmp, books, hc, mine=()):
    eng, *_ = owned_setup(tmp, list(mine))
    client = type("Client", (), {"books": lambda self: books})()
    eng.bookorbit, eng.hc = (lambda: client), (lambda: hc)
    eng.config["bookorbit"]["want_to_read"] = True
    return eng


def due(eng):
    st = json.loads(eng.state.get("bo_want"))
    eng.state.set("bo_want", json.dumps(dict(st, at=0)))


def test_same_book():
    same = [("Dune", "Dune"), ("The Color of Magic", "The Colour Of Magic"), ("Julius Caesar", "Julius Cæsar"),
            ("Some Series Vol. 3", "Some Series, Volume 3"), ("Mary", "Mary: An Awakening of Terror"),
            ("The Last Hero: A Fable", "The Last Hero"), ("A Field Guide to Owls", "Big Books: A Field Guide to Owls"),
            ("Salt & Iron", "Salt and Iron"), ("Harbour: Volume 9―Last Boat", "Harbour, Volume 9 - Last Boat"),
            ("Ann Versus the Sea", "Ann vs. the Sea")]
    other = [("Some Series Vol. 3", "Some Series, Volume 4"), ("Some Series", "Some Series, Vol. 2"),
             ("Henry VI, Part 1", "The First Part of King Henry the Fourth"), ("Emma", "Emma's Garden"),
             ("Reborn: Vol. 2", "Other Series: Vol. 2")]
    for a, b in same:
        assert wl.same_book(a, ["Ann Author"], b, ["Ann Author"]), (a, b)
    for a, b in other:
        assert not wl.same_book(a, ["Ann Author"], b, ["Ann Author"]), (a, b)
    assert not wl.same_book("Endurance", ["Ann Author"], "Endurance", ["Sam Writer"])       # one word, another author
    assert wl.same_book("Odd Jobs for Hire", ["Various"], "Odd Jobs for Hire", ["Sam Writer"])
    assert not wl.same_book("Mary", ["Various"], "Mary: An Awakening of Terror", ["Sam Writer"])
    assert not wl.same_book("", ["Ann Author"], "", ["Ann Author"])
    assert wl.same_book("Endurance", ["Ann Beth Author"], "Endurance", ["Sam Writer", "Ann B. Author"])
    assert not wl.same_book("Endurance", ["A. Author"], "Endurance", ["Beth Author"])


def test_the_isbn_or_the_edition_can_settle_it():
    row = {"id": 20, "title": "Collected Stories of the Harbour",
           "contributions": [{"contribution": None, "author": {"name": "Ann Author"}}]}
    ed = {"id": 200, "book_id": 20, "title": "Arrivals", "isbn_13": "9780306406157", "isbn_10": None}
    book = bo(1, "Arrivals", hardcoverEditionId="200")
    assert wl.fits(book, row, [ed])                                       # the edition it picked has its title
    assert not wl.fits(dict(book, hardcoverEditionId="201"), row, [ed])   # another edition's title says nothing
    assert not wl.fits(dict(book, title="Departures"), row, [ed])
    assert wl.fits(dict(book, title="Departures", isbn13="9780306406157"), row, [ed])
    assert wl.fits(dict(book, title="Departures", isbn13="0306406152"), row, [ed])            # its 10-digit form
    assert not wl.fits(dict(book, title="Departures", isbn13="9780306406157"), row, [dict(ed, book_id=21)])
    assert not wl.fits(dict(book, title="Departures", isbn13=""), row, [dict(ed, isbn_13="")])


def test_which_books_go_on():
    lib = [Book(1, "In Library", book_id=10, slug="in-library", status="read")]
    books = [bo(1, "In Library", slug="in-library"), bo(2, "Night Garden", slug="night", hardcoverEditionId="200"),
             bo(3, "Night Garden", slug="night"), bo(4, "Paper Boats", slug="boats", hardcoverEditionId="999"),
             bo(5, "Halfway", slug="half", readingProgress=40), bo(6, "Finished", slug="fin", readStatus={"status":
                                                                                                          "read"}),
             bo(7, "Starred", slug="star", rating=3), bo(8, "Unread One", slug="un", readStatus={"status": "unread"}),
             bo(12, "Old Name", slug="renamed", isbn13="9780306406157"),
             bo(9, "Not Matched"), bo(10, "Gone Page", slug="gone"), bo(11, "Harbour", slug="wrong")]
    page = {"night": 20, "boats": 30, "half": 50, "fin": 60, "star": 70, "un": 80, "in-library": 10}
    titles = {"night": "Night Garden", "boats": "Paper Boats", "half": "Halfway", "fin": "Finished", "star": "Starred",
              "un": "Unread One", "in-library": "In Library"}
    hc = HC({**{s: (i, titles[s], "Ann Author") for s, i in page.items()}, "wrong": (90, "Desert", "Sam Writer"),
              "renamed": (95, "A New Name Entirely", "Ann Author")}, {10})
    hc.isbns = {"9780306406157": 951}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng = setup(tmp, books, hc, lib)
        eng.config["bookorbit"]["want_to_read"] = False
        st = wl.look(eng)
        # each book once; an edition only when it's one of that book's
        assert st["queue"] == [[20, 200, "Night Garden"], [30, None, "Paper Boats"], [80, None, "Unread One"],
                               [95, None, "Old Name"]], st
        why = {t: (w, i) for t, w, i, _bo in st["left"]}
        assert set(why) == {"Halfway", "Finished", "Starred", "Not Matched", "Gone Page", "Harbour"}, why
        assert why["Harbour"] == ("matched to “Desert” by Sam Writer on Hardcover", 90)
        assert all(i is None for t, (w, i) in why.items() if t != "Harbour")
        wl.maybe_run(eng)                                    # the option is off: looking wrote nothing, nor does a sync
        assert hc.added == [] and not wl.view(eng)["on"]
        # "Same book": it goes on too, and stays chosen at the next look
        v = wl.its_right(eng, "Harbour", 90)
        assert v["to_go"][-1] == "Harbour" and "Harbour" not in {x["title"] for x in v["left"]}
        assert [90, None, "Harbour"] in wl.look(eng)["queue"]
        for bad in (("Harbour", 90), ("Halfway", 50)):
            try:
                wl.its_right(eng, *bad)
                raise AssertionError("not a book you can include")
            except KeyError:
                pass
        # no library read yet: nothing can be told apart, so nothing is worked out
        for b in eng.state.books():
            eng.state.delete_book(b.ub_id)
        try:
            wl.look(eng)
            raise AssertionError("should wait for the first sync")
        except ValueError:
            pass


def test_a_few_at_a_time_and_only_once():
    lib = [Book(1, "In Library", book_id=10, slug="in-library", status="read")]
    books = [bo(0, "In Library", slug="in-library")] + [bo(i, f"Tale {i} of Harbour", slug=f"t{i}")
                                                       for i in range(1, 13)]
    hc = HC({**{f"t{i}": (100 + i, f"Tale {i} of Harbour", "Ann Author") for i in range(1, 13)},
             "in-library": (10, "In Library", "Ann Author")}, {10, 103})
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng = setup(tmp, books, hc, lib)
        hc.fail = {104}
        with mock.patch.object(wl, "PER_SYNC", 5):
            _a_few_at_a_time(eng, hc, books)


def test_left_out_books_are_issues_in_the_bookorbit_tool():
    books = [bo(1, "Harbour", slug="wrong"), bo(2, "Not Matched"), bo(3, "Starred", slug="star", rating=3),
             bo(4, "Fine", slug="fine")]
    hc = HC({"wrong": (90, "Desert", "Sam Writer"), "star": (70, "Starred", "Ann Author"),
             "fine": (40, "Fine", "Ann Author"), "right": (91, "The Harbour Book", "Ann Author")})
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng = setup(tmp, books, hc, [Book(1, "In Library", book_id=10, status="read")])
        wl.look(eng)

        def items():
            return {p["title"]: p for p in eng.bo_job["items"]}
        assert {t: p["fix"] for t, p in items().items()} == dict.fromkeys(("Harbour", "Not Matched"), "want")
        assert wl.view(eng)["past"] == ["Starred"]                       # already rated: nothing to fix
        assert items()["Harbour"]["same"] == 90 and "Desert" in items()["Harbour"]["problem"]
        # the last scan called it right: now it's an issue; one the scan has a fix for keeps that fix
        eng.bo_job["items"] = [dict(items()["Harbour"], fix="right", result="✓ already right", problem=None),
                               dict(items()["Not Matched"], fix="link", problem="scan says")]
        wl.look(eng)
        assert items()["Harbour"]["fix"] == "want" and items()["Harbour"]["result"] == ""
        assert items()["Not Matched"]["problem"] == "scan says"
        # Settings shows the tool's own list: each book once, under the tool's group, with the Want to Read note
        issues = {x["title"]: x for x in wl.view(eng)["issues"]}
        assert set(issues) == {"Harbour", "Not Matched"} and issues["Not Matched"]["label"] == "Not linked yet"
        assert issues["Not Matched"]["want_left"] and issues["Harbour"]["same"] == 90
        # set aside: gone from the left-out list too, and not put back
        eng.bookorbit_set_aside("2")
        assert "Not Matched" not in {x[0] for x in wl.look(eng)["left"]} and items()["Not Matched"]["fix"] == "aside"
        assert "Not Matched" not in {x["title"] for x in wl.view(eng)["issues"]}    # gone from both
        # you match it yourself: that's settled, whatever the title says, and it goes on
        client = mock.Mock()
        eng._bo_link(items()["Harbour"], {"id": 91, "slug": "right", "title": "The Harbour Book"}, {"id": 910},
                     "your choice", client)
        assert client.update.call_args[0] == (1, {"hardcoverId": "right", "hardcoverEditionId": "910"})
        books[0].update(hardcoverId="right")
        wl.maybe_run(eng)
        assert 91 in {a["book_id"] for a in hc.added} and items()["Harbour"]["result"] == "✓ updated"
        # "Same book" marks it here as well
        books.append(bo(5, "Orchard", slug="wrong"))
        wl.look(eng)
        wl.its_right(eng, "Orchard", 90)
        assert items()["Orchard"]["result"].startswith("✓")
        eng.config["bookorbit"]["want_to_read"] = False                  # option off: nothing is left out of it
        assert wl.left_out(eng) == {}


def test_waits_while_a_service_needs_a_break():
    books = [bo(i, f"Tale {i} of Harbour", slug=f"t{i}") for i in range(1, 9)]
    hc = HC({f"t{i}": (100 + i, f"Tale {i} of Harbour", "Ann Author") for i in range(1, 9)})
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng = setup(tmp, books, hc, [Book(1, "In Library", book_id=10, status="read")])
        wl.maybe_run(eng)
        assert len(hc.added) == wl.PER_SYNC == 2 and wl.view(eng)["waiting"] is None
        gr = eng.providers[0]
        gr.resting = lambda: True
        wl.maybe_run(eng)
        wl.maybe_run(eng)
        assert len(hc.added) == 2 and wl.view(eng)["waiting"] == "Goodreads" and len(wl.view(eng)["to_go"]) == 6
        gr.resting = lambda: False
        wl.maybe_run(eng)
        assert len(hc.added) == 4 and wl.view(eng)["waiting"] is None


def test_goodreads_rests_during_a_pause():
    from heliograph.providers.goodreads import Goodreads
    p = Goodreads.__new__(Goodreads)
    p._cooldown_until, p._blocked = 0.0, None
    assert not p.resting()
    p._cooldown_until, p._blocked = time.monotonic() + 60, ("/book/show/7.xml", 1)
    assert p.resting()
    for page in ("/review/list/7", "/search"):               # only that page is blocked: books still go through
        p._blocked = (page, 1)
        assert not p.resting()


def test_a_book_that_has_to_wait_holds_up_no_other():
    from heliograph.providers.base import TryLater
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        one, two = Book(5, "Night Garden", status="want", book_id=20), Book(6, "Paper Boats", status="want", book_id=30)
        eng, _hc, gr, *_ = owned_setup(tmp, [one, two])
        sent, failed = [], set()

        def find(book, *a):
            raise TryLater("the search page is blocked for now")
        gr.find, gr.set_status = find, lambda rid, status, book: sent.append(book.title)
        eng.state.save_link(6, "goodreads", remote_id="G6")
        for b in (one, two):
            eng._sync(b, gr, False, failed, wait=True)
        assert sent == ["Paper Boats"] and failed == set()
        link = eng.state.link(5, "goodreads")
        assert not link["error"] and not link["link_failed_at"] and eng._problems == 1      # asked again next sync


def _a_few_at_a_time(eng, hc, books):
    wl.maybe_run(eng)
    # five had their turn: one was put on a shelf a moment ago (left alone), one failed
    assert [a["book_id"] for a in hc.added] == [101, 102, 105] and all(a["status_id"] == 1 for a in hc.added)
    v = wl.view(eng)
    assert (v["added"], len(v["to_go"])) == (3, 7) and "nope" in v["left"][0]["why"], v
    asked = hc.asked
    wl.maybe_run(eng)
    assert hc.asked == asked + 1 and len(hc.added) == 8           # no new look within the hour
    hc.limit = True
    try:
        wl.maybe_run(eng)
        raise AssertionError("the daily limit stops the run")
    except HardcoverDailyLimit:
        pass
    assert len(wl.view(eng)["to_go"]) == 2 and wl.view(eng)["error"]
    hc.limit = False
    wl.maybe_run(eng)
    hc.fail = set()
    due(eng)
    wl.maybe_run(eng)                                    # the one that failed is tried again
    assert len(hc.added) == 11 and hc.added[-1]["book_id"] == 104 and wl.view(eng)["error"] is None
    # taken off on Hardcover, also one that was in your library from the start: not put back
    hc.shelves.clear()
    due(eng)
    eng.state.upsert_book(Book(2, "Other", book_id=999, status="want"), time.time())
    wl.maybe_run(eng)
    assert len(hc.added) == 11 and wl.view(eng)["to_go"] == [], wl.view(eng)
    # a book added to BookOrbit later goes on
    books.append(bo(50, "Late Arrival Here", slug="late"))
    hc.books["late"] = (500, "Late Arrival Here", "Ann Author")
    due(eng)
    wl.maybe_run(eng)
    assert hc.added[-1]["book_id"] == 500
    for k, off in (("want_to_read", False), ("url", "")):
        was, eng.config["bookorbit"][k] = eng.config["bookorbit"][k], off
        asked = hc.asked
        due(eng)
        wl.maybe_run(eng)
        assert hc.asked == asked
        eng.config["bookorbit"][k] = was
    eng.dry = True
    wl.maybe_run(eng)
    assert hc.asked == asked


def test_a_service_that_has_it_further_is_left_alone():
    """A first Want to Read never takes back a book the service already has as started or read."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        b = Book(5, "Night Garden", status="want", book_id=20)
        eng, _hc, gr, sg, _p = owned_setup(tmp, [b])
        sent, there = [], {"status": "read"}
        for p in (gr, sg):
            p.set_status = lambda rid, status, book, k=p.key: sent.append((k, status))
            p.twin_on_shelves = lambda *a, **k: None
        gr.read_state = lambda rid: dict(there)
        sg.read_state = lambda rid: {"status": None}
        for p in (gr, sg):
            eng.state.save_link(5, p.key, remote_id="X")
            eng._sync(b, p, False, set(), wait=True)
        assert sent == [("storygraph", "want")], sent
        assert eng.state.link(5, "goodreads")["status"] == "want"      # settled: not asked again at each sync
        eng._sync(b, gr, False, set(), wait=True)
        assert len(sent) == 1
        b.status = "reading"                                           # what Hardcover says next goes as usual
        eng._sync(b, gr, False, set(), wait=True)
        assert sent[-1] == ("goodreads", "reading")
        b.status = "want"                                              # and so does a later Want to Read
        eng._sync(b, gr, False, set(), wait=True)
        assert sent[-1] == ("goodreads", "want")
        eng.state.save_link(5, "goodreads", status=None)               # Push now: you asked for it
        eng._sync(b, gr, False, set())
        assert len(sent) == 4


if __name__ == "__main__":
    for t in (test_left_out_books_are_issues_in_the_bookorbit_tool, test_same_book,
              test_the_isbn_or_the_edition_can_settle_it, test_which_books_go_on,
              test_a_few_at_a_time_and_only_once,
              test_waits_while_a_service_needs_a_break, test_goodreads_rests_during_a_pause,
              test_a_book_that_has_to_wait_holds_up_no_other,
              test_a_service_that_has_it_further_is_left_alone):
        t()
    print("wantlist tests passed")
