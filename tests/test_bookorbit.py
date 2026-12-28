import json
import logging
import os
import sys
import tempfile
import time
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph import bookorbit as bo, smartmatch


def ed(i, fmt, lang="English", isbn=None, users=0, label=None):
    return {"id": i, "title": "x", "isbn13": isbn, "isbn10": None, "reading_format_id": fmt, "format": bo.FORMAT[fmt],
            "edition_format": label, "users": users, "pages": None, "language": lang}


class NoLib:
    """A Hardcover account with an empty library."""
    def __init__(self, books=()):
        self.lib = list(books)
    def fetch_library(self):
        return list(self.lib)


class Look:
    """Hardcover, faked."""
    def __init__(self):
        self.books = {"dune": {"id": 1, "slug": "dune", "title": "Dune", "authors": ["Frank Herbert"]},
                      "the-hobbit": {"id": 2, "slug": "the-hobbit", "title": "The Hobbit",
                                     "authors": ["J.R.R. Tolkien"]}}
        self.eds = {1: [ed(11, 1, users=900), ed(12, 4, users=500), ed(13, 2, users=700, label="Audio Cassette"),
                        ed(14, 2, users=400, label="Audible Audio"), ed(15, 4, "German", users=999)],
                    2: [ed(21, 1, users=50), ed(22, 1, "Spanish", users=999)]}
    def book(self, ref):
        return self.books.get(str(ref)) or next((b for b in self.books.values() if str(b["id"]) == str(ref)), None)
    def editions(self, bid):
        return self.eds.get(bid, [])
    def by_isbn(self, isbn):
        return self.books["dune"] if isbn == "9780441013593" else None
    def search(self, title, authors):
        return [dict(b, users=1) for b in self.books.values() if title.lower() in b["title"].lower()]
    def edition(self, eid):
        for bid, eds in self.eds.items():
            for e in eds:
                if str(e["id"]) == str(eid):
                    return e, next(b for b in self.books.values() if b["id"] == bid)
        return None, None


def book(i, title, authors, files, **kw):
    b = {"id": i, "title": title, "authors": authors, "files": [{"format": f, "role": "primary"} for f in files],
         "hardcoverId": None, "hardcoverEditionId": None, "language": "eng", "isbn13": None, "lockedFields": []}
    b.update(kw)
    return b


def test_kind_and_edition_rules():
    assert bo.kind(book(1, "x", [], ["epub", "m4b"])) == "ebook"          # an ebook wins over audio
    assert bo.kind(book(1, "x", [], ["m4b"])) == "audio" and bo.kind(book(1, "x", [], [])) == "print"
    eds = Look().eds[1]
    assert bo.pick_edition(eds, "ebook")["id"] == 12                    # English ebook, not the German one
    assert bo.pick_edition(eds, "audio")["id"] == 14                    # digital audiobook before a cassette
    assert bo.pick_edition(eds, "print")["id"] == 11
    assert bo.pick_edition(Look().eds[2], "ebook")["id"] == 21          # no ebook: print, never Spanish
    assert bo.pick_edition([ed(9, 4, "Spanish")], "ebook") is None
    assert bo.pick_edition([ed(9, 4, None)], "ebook")["id"] == 9        # no language recorded: allowed after English
    assert bo.pick_edition(eds, "ebook", isbns=["777"])["id"] == 12
    assert bo._format_id({"edition_format": "Kindle Edition", "reading_format_id": 1}) == 4
    assert bo._format_id({"edition_format": "Audible Audio", "reading_format_id": 1}) == 2


def test_plan_book():
    look = Look()
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], language="English"), look)    # not linked yet
    assert p["fix"] == "link" and p["changes"] == {"hardcoverId": "dune", "hardcoverEditionId": "12", "language": "eng"}
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["m4b"], hardcoverId="dune", hardcoverEditionId="12"), look)
    assert p["fix"] == "edition" and p["changes"] == {"hardcoverEditionId": "14"}                # audio only: audiobook
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="the-hobbit", hardcoverEditionId="21"),
                     look)
    assert p["fix"] == "relink" and p["changes"]["hardcoverId"] == "dune" and "isn't this book" in p["why"][0]
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", hardcoverEditionId="12"), look)
    assert p["fix"] == "ok" and not p["changes"] and not p["problem"]
    p = bo.plan_book(book(1, "Some Unknown Book", ["Nobody"], ["epub"]), look)
    assert p["problem"] == "not found on Hardcover" and not p["changes"]
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], language="fre"), look)
    assert "not English" in p["problem"] and "language" not in p["changes"]
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], lockedFields=["hardcoverEditionId"]), look)
    assert "hardcoverEditionId" not in p["changes"]                     # a field you locked in BookOrbit is left alone


def test_engine_scan_apply_and_ebook_switch():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.state import State

    class Client:
        def __init__(self, books):
            self.lib, self.updates = books, []
        def books(self):
            return self.lib
        def update(self, i, fields):
            self.updates.append((i, dict(fields)))
            b = next(b for b in self.lib if b["id"] == i)
            b.update(fields)
        def me(self):
            return {"username": "me"}

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["bookorbit"].update(url="http://bo", api_key="k", auto_ebook=True)
        eng = Engine(cfg, [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"), hardcover=NoLib())
        client = Client([book(1, "Dune", ["Frank Herbert"], ["m4b"]),
                         book(2, "The Hobbit", ["J.R.R. Tolkien"], ["epub"],
                                                                      hardcoverId="the-hobbit",
                              hardcoverEditionId="21")])
        eng.bookorbit = lambda: client
        orig = bo.HardcoverLookup
        bo.HardcoverLookup = lambda hc: Look()
        try:
            eng.start_bookorbit_scan()
            for _ in range(100):
                if not eng.bo_job["running"]:
                    break
                time.sleep(0.05)
            j = eng.bo_job
            assert ([(i["title"], i["fix"]) for i in j["items"]]
                    == [("Dune", "link"), ("The Hobbit", "right")]), j["message"]
            # the Hobbit is listed as done
            assert j["items"][0]["pick"] and j["items"][1]["result"] == "✓ already right"
            eng.apply_bookorbit([j["items"][0]["key"]])
            for _ in range(100):
                if not eng.bo_job["running"]:
                    break
                time.sleep(0.05)
            assert client.updates == [(1, {"hardcoverId": "dune", "hardcoverEditionId": "14"})]
            # a second scan skips both: nothing changed
            eng.start_bookorbit_scan()
            while eng.bo_job["running"]:
                time.sleep(0.05)
            assert (eng.bo_job["skipped"] == 2
                    and {i["fix"] for i in eng.bo_job["items"]} == {"right"}), (
                eng.bo_job["skipped"], eng.bo_job["items"], eng.bo_job["message"])
            assert eng.bo_job["message"].startswith("All 2 books have the right")
            # you add an ebook to Dune: the next check moves it to the ebook edition on its own
            client.lib[0]["files"].append({"format": "epub", "role": "primary"})
            assert eng.bookorbit_ebooks(force=True) == 1
            assert client.updates[-1] == (1, {"hardcoverEditionId": "12"})
            assert eng.bookorbit_ebooks(force=True) == 0                  # once is enough
            cfg["bookorbit"]["auto_ebook"] = False
            client.lib[1]["files"] = [{"format": "m4b", "role": "primary"}]
            assert eng.bookorbit_ebooks(force=True) == 0
        finally:
            bo.HardcoverLookup = orig


def test_scan_pauses_at_hardcovers_daily_limit():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import HardcoverDailyLimit
    from heliograph.state import State

    class Tired(Look):
        def editions(self, bid):
            if bid == 2:
                raise HardcoverDailyLimit(3 * 3600 + 120, "5000")
            return super().editions(bid)

    class Client:
        def books(self):
            return [book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", hardcoverEditionId="12"),
                    book(2, "The Hobbit", ["J.R.R. Tolkien"], ["epub"], hardcoverId="the-hobbit")]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        eng = Engine(cfg, [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"), hardcover=NoLib())
        eng.bookorbit = lambda: Client()
        orig = bo.HardcoverLookup
        bo.HardcoverLookup = lambda hc: Tired()
        try:
            eng.start_bookorbit_scan()
            while eng.bo_job["running"]:
                time.sleep(0.05)
            j = eng.bo_job
            assert (j["message"].startswith("Paused after 1 of 2 books")
                    and "resets in 3h 2m" in j["message"]), j["message"]
            # Dune is done; the Hobbit wasn't marked as an error
            assert [i["fix"] for i in j["items"]] == ["right"]
            assert "1" in eng._bo_seen() and "2" not in eng._bo_seen()       # Dune is kept: the next scan skips it
        finally:
            bo.HardcoverLookup = orig


def test_parse_ref():
    assert bo.parse_ref("https://hardcover.app/books/dune") == ("book", "dune")
    assert bo.parse_ref("https://hardcover.app/books/dune/editions/30530618?x=1") == ("edition", "30530618")
    assert bo.parse_ref("edition:12") == ("edition", "12") and bo.parse_ref("Edition 12") == ("edition", "12")
    assert bo.parse_ref(" The-Hobbit ") == ("book", "the-hobbit") and bo.parse_ref("427") == ("book", "427")
    try:
        bo.parse_ref("not a link!")
        assert False
    except ValueError:
        pass


def test_find_on_hardcover_and_paste():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.state import State

    class Client:
        def __init__(self):
            self.updates = []
        def books(self):
            return [book(1, "Dune", ["Frank Herbert"], ["m4b"], language="English"),
                    book(2, "Some Unknown Book", ["Nobody"], ["epub"])]
        def update(self, i, fields):
            self.updates.append((i, dict(fields)))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, db = Config(os.path.join(tmp, "c.json")), os.path.join(tmp, "s.db")
        eng = Engine(cfg, [], State(db), logging.getLogger("t"), hardcover=NoLib())
        client = Client()
        eng.bookorbit = lambda: client
        orig = bo.HardcoverLookup
        bo.HardcoverLookup = lambda hc: Look()
        try:
            eng.start_bookorbit_scan()
            while eng.bo_job["running"]:
                time.sleep(0.05)
            assert [i["title"] for i in eng.bo_job["items"]] == ["Dune", "Some Unknown Book"]
            # searching with your own words; the verdict says the Hobbit isn't this book
            r = eng.bookorbit_search("2", "hobbit")["results"]
            assert [c["title"] for c in r] == ["The Hobbit"] and r[0]["url"].endswith("/the-hobbit")
            p = eng.bookorbit_link("2", "the-hobbit")                     # you link it anyway: your call
            assert (client.updates[-1] == (2, {"hardcoverId": "the-hobbit", "hardcoverEditionId": "21"})
                    and p["result"] == "✓ updated")
            # a pasted edition URL is used exactly, even an audiobook, and the language fix goes with it
            eng.bookorbit_link("1", "https://hardcover.app/books/dune/editions/13")
            assert client.updates[-1] == (1, {"hardcoverId": "dune", "hardcoverEditionId": "13", "language": "eng"})
            # not on Hardcover: added from its Goodreads page, then linked (Hardcover's new book and its edition)
            added = []
            eng.hc = lambda: type("HC", (), {"add_to_catalog": lambda self, gid: added.append(gid) or (2, 21)})()
            eng.bookorbit_link("2", "https://www.goodreads.com/en/book/show/4321.Some_Unknown_Book")
            assert added == ["4321"] and client.updates[-1] == (2, {"hardcoverId": "the-hobbit",
                                                                    "hardcoverEditionId": "21"})
            try:
                eng.bookorbit_add_to_hardcover("2", "not a link")
                assert False
            except ValueError:
                pass
            for bad in ("nope-not-a-book", "edition:999"):
                try:
                    eng.bookorbit_link("1", bad)
                    assert False
                except ValueError:
                    pass
            # the list survives a restart, and both books are skipped by the next scan
            eng2 = Engine(cfg, [], State(db), logging.getLogger("t"), hardcover=NoLib())
            assert ([i["result"] for i in eng2.bo_job["items"]] == ["✓ updated", "✓ updated"]
                    and not eng2.bo_job["running"])
            assert set(eng2._bo_seen()) == {"1", "2"}
        finally:
            bo.HardcoverLookup = orig


def test_apply_uses_a_ticked_suggestion_and_hardcover_url():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.state import State

    class Client:
        def __init__(self):
            self.updates = []
        def books(self):
            return [book(2, "Some Unknown Book", ["Nobody"], ["epub"])]
        def update(self, i, fields):
            self.updates.append((i, dict(fields)))

    class HC:
        calls = 0
        def fetch_library(self):
            return []
        def _q(self, q, v):
            HC.calls += 1
            return {"books": [{"slug": "dune"}] if v["b"] == 1 else []}

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        st = State(os.path.join(tmp, "s.db"))
        eng = Engine(Config(os.path.join(tmp, "c.json")), [], st, logging.getLogger("t"), hardcover=HC())
        client = Client()
        eng.bookorbit = lambda: client
        orig = bo.HardcoverLookup
        bo.HardcoverLookup = lambda hc: Look()
        try:
            eng.start_bookorbit_scan()
            while eng.bo_job["running"]:
                time.sleep(0.05)
            item = eng.bo_job["items"][0]
            item["suggestion"] = {"id": 2, "slug": "the-hobbit", "title": "The Hobbit", "authors": ["J.R.R. Tolkien"],
                                  "confidence": 0.6, "reasons": []}
            eng.apply_bookorbit(["2"])                                   # ticked with only a suggestion: it's used
            while eng.bo_job["running"]:
                time.sleep(0.05)
            assert client.updates == [(2, {"hardcoverId": "the-hobbit", "hardcoverEditionId": "21"})], client.updates
            assert item["result"] == "✓ updated" and eng.bo_job["message"].startswith("Done: 1 book(s)")
            assert eng._bo_seen().get("2")                               # and remembered, so the next scan skips it
        finally:
            bo.HardcoverLookup = orig
        # the Books tab's Hardcover link: the edition you have, looked up once
        st.upsert_book(Book(ub_id=7, title="Dune", authors=["Frank Herbert"], book_id=1, edition_id=12), time.time())
        assert eng.hardcover_url(7) == "https://hardcover.app/books/dune/editions/12"
        assert eng.hardcover_url(7) and HC.calls == 1
        st.upsert_book(Book(ub_id=8, title="Lost Book", authors=[], book_id=99), time.time())
        assert eng.hardcover_url(8) == "https://hardcover.app/search?q=Lost%20Book"


def test_set_aside_a_book_hardcover_doesnt_have():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.state import State

    class Client:
        def books(self):
            return [book(2, "Some Unknown Book", ["Nobody"], ["epub"])]

    class Counting(Look):
        searches = 0
        def search(self, title, authors):
            Counting.searches += 1
            return super().search(title, authors)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng = Engine(Config(os.path.join(tmp, "c.json")), [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"),
                     hardcover=NoLib())
        eng.bookorbit = lambda: Client()
        orig = bo.HardcoverLookup
        bo.HardcoverLookup = lambda hc: Counting()
        def scan(full=False):
            return (eng.start_bookorbit_scan(full),
                    [time.sleep(0.05) for _ in iter(lambda: eng.bo_job["running"], False)])
        try:
            scan()
            assert eng.bo_job["items"][0]["problem"] == "not found on Hardcover" and Counting.searches == 1
            p = eng.bookorbit_set_aside("2")
            assert p["fix"] == "aside" and not p["problem"]
            scan(full=True)                                              # even a full recheck leaves it alone
            assert Counting.searches == 1 and eng.bo_job["items"][0]["fix"] == "aside"
            assert "1 set aside" in eng.bo_job["message"], eng.bo_job["message"]
            eng.bookorbit_set_aside("2", False)                          # back in: the next scan looks again
            scan()
            assert Counting.searches == 2 and eng.bo_job["items"][0]["fix"] != "aside"
        finally:
            bo.HardcoverLookup = orig


class OwnedHC(NoLib):
    """A Hardcover account with an Owned list."""
    def __init__(self, books=(), owned=()):
        super().__init__(books)
        self.owned, self.adds = set(owned), []
    favorites = ()
    def owned_list(self):
        return 1, {i: 100 + i for i in self.owned}
    def list_books(self, slug):
        if slug == "owned":
            return self.owned_list()
        return (2, {i: 200 + i for i in self.favorites}) if slug == "favorites" else (None, {})
    def add_owned(self, book_id, edition_id=None):
        if book_id in self.owned:
            return False
        self.owned.add(book_id)
        self.adds.append(book_id)
        return True


def owned_setup(tmp, books, owned=()):
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.providers.base import Provider
    from heliograph.state import State

    class Owns(Provider):
        supports_owned = True
        def __init__(self, cfg, log, key, label):
            self.key, self.label = key, label
            super().__init__(cfg, log)
            self.calls, self.owned, self.fail = [], set(), None
        def set_owned(self, rid, b, owned=True):
            self.calls.append(rid if owned else "-" + rid)
            if self.fail:
                raise self.fail
            if (rid in self.owned) == owned:
                return False
            (self.owned.add if owned else self.owned.discard)(rid)
            return True
        supports_favorites = True
        favs, fav_calls = None, None
        def set_favorite(self, rid, b, on=True):
            if self.favs is None:
                self.favs, self.fav_calls = set(), []
            self.fav_calls.append(rid if on else "-" + rid)
            if (rid in self.favs) == on:
                return False
            (self.favs.add if on else self.favs.discard)(rid)
            return True

    cfg = Config(os.path.join(tmp, "c.json"))
    cfg["bookorbit"].update(url="http://bo", api_key="k")
    for k in ("goodreads", "storygraph", "fable"):
        cfg[k]["enabled"] = True
    log = logging.getLogger("t")
    gr, sg = Owns(cfg, log, "goodreads", "Goodreads"), Owns(cfg, log, "storygraph", "StoryGraph")
    plain = Owns(cfg, log, "fable", "Fable")
    plain.supports_owned = False
    hc = OwnedHC(books, owned)
    eng = Engine(cfg, [gr, sg, plain], State(os.path.join(tmp, "s.db")), log, hardcover=hc)
    for x in books:
        eng.state.upsert_book(x, time.time())
    return eng, hc, gr, sg, plain


def wait(eng, attr):
    for _ in range(200):
        t = getattr(eng, attr, None)
        if not (t.get("running") if isinstance(t, dict) else (t and t.is_alive())):
            return
        time.sleep(0.02)


def test_mark_bookorbit_books_as_owned():
    from heliograph.hardcover import Book
    from heliograph.providers.base import AuthError

    class Client:
        def books(self):
            return [book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune"),
                    book(2, "Emma", ["Jane Austen"], ["m4b"], hardcoverId="42"),
                    book(3, "Not on Hardcover", ["X"], ["epub"])]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        dune = Book(10, "Dune", status="read", slug="dune", book_id=7, edition_id=70)
        emma = Book(12, "Emma", status="want", book_id=42)
        eng, hc, gr, sg, plain = owned_setup(tmp, [dune, emma], owned=[42])        # Emma's already on the Owned list
        eng.bookorbit = lambda: Client()
        eng.state.save_link(10, "goodreads", remote_id="G10")
        eng.state.save_link(10, "storygraph", remote_id="S10")
        eng.state.save_link(10, "fable", remote_id="F10")
        eng.state.save_link(12, "goodreads", remote_id="G12")      # Emma: not linked on StoryGraph yet
        sg.owned.add("S10")                                       # already owned there
        eng.start_bookorbit_owned()
        wait(eng, "own_job")
        j = eng.own_job
        assert hc.adds == [7], hc.adds                            # Hardcover's Owned list first
        assert sorted(gr.calls) == ["G10", "G12"] and sg.calls == ["S10"] and plain.calls == [], (gr.calls, sg.calls)
        assert (j["marked"], j["already"], j["not_linked"], j["not_in_hardcover"], j["failed"]) == (3, 2, 1, 1, 0), j
        # a second run asks nobody again
        gr.calls.clear()
        sg.calls.clear()
        eng.start_bookorbit_owned()
        wait(eng, "own_job")
        assert gr.calls == [] and sg.calls == [] and eng.own_job["already"] == 5
        # a dead session stops that service, the others carry on
        eng.state.set("owned_marked", "[]")
        gr.owned.clear()
        gr.fail = AuthError("cookies expired")
        eng.start_bookorbit_owned()
        wait(eng, "own_job")
        assert len(gr.calls) == 1 and eng.own_job["failed"] == 1 and sg.calls == ["S10"], (gr.calls, eng.own_job)
        # the setting: off -> nothing starts on its own
        eng.state.set("owned_checked_at", "0")
        eng.bookorbit_owned_auto()
        assert not eng.own_job["running"]


def test_a_failed_owned_run_is_tried_again_soon_and_becomes_an_alert():
    from heliograph import alerts, bookorbit_jobs
    from heliograph.hardcover import Book

    class Client:
        def books(self):
            return [book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune")]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, hc, gr, sg, plain = owned_setup(tmp, [Book(10, "Dune", status="want", slug="dune", book_id=7)])
        eng.bookorbit = lambda: Client()
        eng.config["bookorbit"].update(url="http://bo", api_key="k", mark_owned=True)

        def run():
            eng.state.set("owned_checked_at", "0")
            eng.bookorbit_owned_auto()
            wait(eng, "own_job")
        up = hc.fetch_library
        hc.fetch_library = lambda: (_ for _ in ()).throw(ConnectionError("SSL: UNEXPECTED EOF"))
        run()
        # the next try is JOB_RETRY away, not OWNED_EVERY
        due = float(eng.state.get("owned_checked_at")) + bookorbit_jobs.OWNED_EVERY - time.time()
        assert alerts.JOB_RETRY - 5 < due <= alerts.JOB_RETRY, due
        assert "jobs:bookorbit" not in alerts.problems(eng)[0]                 # once may be a blip
        run()
        title, message = alerts.problems(eng)[0]["jobs:bookorbit"]
        assert "marking your BookOrbit books as owned: SSL: UNEXPECTED EOF" in message, (title, message)
        hc.fetch_library = up
        with mock.patch.object(alerts, "JOB_RETRY", 0):
            run()
        assert hc.adds == [7] and "jobs:bookorbit" not in alerts.problems(eng)[0]


def test_hardcover_owned_list_syncs_to_services():
    from heliograph.hardcover import Book
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        dune = Book(10, "Dune", status="read", book_id=7)
        emma = Book(12, "Emma", status="want", book_id=42)
        eng, hc, gr, sg, plain = owned_setup(tmp, [dune, emma], owned=[7])
        for ub, k, rid in ((10, "goodreads", "G10"), (10, "storygraph", "S10"), (10, "fable", "F10"),
                           (12, "goodreads", "G12"), (12, "storygraph", "S12")):
            eng.state.save_link(ub, k, remote_id=rid)
        gr.owned.add("G12")                                       # you marked Emma owned on Goodreads yourself
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == ["G10"] and sg.calls == ["S10"] and plain.calls == []
        gr.calls.clear()
        sg.calls.clear()
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == [] and sg.calls == []                   # remembered: nothing asked again
        hc.owned = {42}                                           # Dune off the list, Emma on
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert sorted(gr.calls) == ["-G10", "G12"] and sorted(sg.calls) == ["-S10", "S12"], (gr.calls, sg.calls)
        assert "G12" in gr.owned and "G10" not in gr.owned
        hc.owned = set()
        gr.calls.clear()
        sg.calls.clear()
        eng.sync_owned()
        wait(eng, "_owned_thread")
        # Emma comes off too: unmarked where Heliograph marked it (StoryGraph); on Goodreads you'd marked it
        # yourself before it was ever on the list, so it's left as you set it
        assert sorted(sg.calls) == ["-S12"] and gr.calls == [] and "G12" in gr.owned, (gr.calls, sg.calls)
        eng.config["common"]["sync_owned"] = False
        hc.owned = {7}
        gr.calls.clear()
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == []                                     # the setting off: nothing
        # favorites: the same, from your Favorites list, kept apart from owned
        hc.favorites = {7}
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.fav_calls == ["G10"] and sg.fav_calls == ["S10"] and gr.calls == [], (gr.fav_calls, gr.calls)
        hc.favorites = set()
        gr.fav_calls.clear()
        sg.fav_calls.clear()
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.fav_calls == ["-G10"] and sg.fav_calls == ["-S10"] and not gr.favs
        eng.config["common"]["sync_favorites"] = False
        hc.favorites = {7}
        gr.fav_calls.clear()
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.fav_calls == []


def test_owned_list_leaves_a_book_it_could_not_mark_for_a_while():
    """A book a service won't mark (Goodreads: not on your shelves) isn't asked again every cycle; relinking it is."""
    from heliograph.hardcover import Book
    from heliograph.providers.base import ProviderError
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, hc, gr, sg, plain = owned_setup(tmp, [Book(10, "Dune", status="read", book_id=7)], owned=[7])
        eng.state.save_link(10, "goodreads", remote_id="G10")
        gr.fail = ProviderError("it isn't on your Goodreads shelves")
        eng.sync_owned()
        wait(eng, "_owned_thread")
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == ["G10"]                                  # tried once, then left for LIST_RETRY_AFTER
        gr.fail = None
        eng.state.save_link(10, "goodreads", remote_id="G11")      # linked to the edition on your shelves
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == ["G10", "G11"] and "G11" in gr.owned
        eng.state.set("owned_marked", "[]")
        gr.fail = ProviderError("it isn't on your Goodreads shelves")
        eng.sync_owned()
        wait(eng, "_owned_thread")
        gr.fail = None
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == ["G10", "G11", "G11"]                    # left alone again
        eng.state.save_link(10, "goodreads", pushed_at=time.time() + 1)     # its status went out: it's on a shelf now
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == ["G10", "G11", "G11", "G11"]


def test_ratings_and_reviews_from_hardcover():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.state import State

    class Client:
        def __init__(self):
            self.lib = [book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", rating=None,
                             readStatus={"status": "read"}),
                        book(2, "The Hobbit", ["J.R.R. Tolkien"], ["epub"], hardcoverId="the-hobbit", rating=3,
                             readStatus={"status": "reading"}),
                        book(3, "Emma", ["Jane Austen"], ["epub"], hardcoverId="42", rating=None, readStatus=None),
                        book(4, "Locked", ["X"], ["epub"], hardcoverId="locked", rating=2, lockedFields=["rating"])]
            self.notes, self.calls = {3: "my own private thoughts"}, []
        def books(self):
            return [dict(b) for b in self.lib]
        def book(self, i):
            return {"id": i, "personalNote": self.notes.get(i)}
        def update(self, i, f):
            self.calls.append(("rating", i, f["rating"]))
            next(b for b in self.lib if b["id"] == i).update(f)
        def set_note(self, i, t):
            self.calls.append(("note", i, t))
            self.notes[i] = t

    class HC:
        def __init__(self, books):
            self.lib = books
        def fetch_library(self):
            return list(self.lib)

    dune = Book(10, "Dune", status="read", rating=4.0, slug="dune", review="Spice.")
    hobbit = Book(11, "The Hobbit", status="read", rating=5.0, slug="the-hobbit")
    emma = Book(12, "Emma", status="read", rating=3.5, book_id=42, review="Witty.")
    locked = Book(13, "Locked", status="read", rating=4.0, slug="locked")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["bookorbit"].update(url="http://bo", api_key="k")
        eng = Engine(cfg, [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"),
                     hardcover=HC([dune, hobbit, emma, locked]))
        client = Client()
        eng.bookorbit = lambda: client
        eng.bookorbit_from_hardcover([])                      # the first run goes through the whole library
        assert client.calls == [("rating", 1, 4), ("note", 1, "Spice.")], client.calls
        # the Hobbit: BookOrbit says reading, Hardcover read -> not touched (BookOrbit would sync its status back)
        # Emma: 3.5 stars -> BookOrbit's (blank) rating stays blank; its own note isn't replaced
        # Locked: you locked the rating in BookOrbit
        assert client.notes[3] == "my own private thoughts"
        client.calls.clear()
        eng.bookorbit_from_hardcover([dune, hobbit, emma, locked])
        assert client.calls == []                             # nothing changed: nothing written
        client.lib[1]["readStatus"] = {"status": "read"}      # you fix the Hobbit's status in BookOrbit
        dune.rating, dune.review = 5.0, "Spice! Edited."
        eng.bookorbit_from_hardcover([dune, hobbit])
        assert client.calls == [("rating", 1, 5), ("note", 1, "Spice! Edited."), ("rating", 2, 5)], client.calls
        client.calls.clear()
        client.lib[0]["readStatus"] = {"status": "read", "finishedAt": "2024-04-18T00:00:00.000Z"}
        dune.rating, dune.finished_on = 3.0, "2024-04-17"     # BookOrbit's finish date differs: not touched
        eng.bookorbit_from_hardcover([dune])
        assert client.calls == []
        dune.finished_on = "2024-04-18"                       # dates agree: copied
        eng.bookorbit_from_hardcover([dune])
        assert client.calls == [("rating", 1, 3)]
        client.calls.clear()
        dune.rating = 4.5                                     # a half star: cleared, never rounded
        eng.bookorbit_from_hardcover([dune])
        assert client.calls == [("rating", 1, None)]
        client.calls.clear()
        client.calls.clear()
        dune.rating, dune.finished_on = 2.0, "2020-01-01"     # dates differ again: held back...
        eng.bookorbit_from_hardcover([dune])
        assert client.calls == []
        client.hardcover_settings = lambda: {"enabled": True, "autoSyncOnRatingChange": False}
        eng.bookorbit_from_hardcover([dune])                  # ...until BookOrbit no longer syncs on a rating change
        assert client.calls == [("rating", 1, 2)], client.calls
        client.calls.clear()
        cfg["bookorbit"]["from_hardcover"] = False
        dune.rating = 1.0
        assert eng.bookorbit_from_hardcover([dune]) == 0 and client.calls == []


def test_half_stars_go_to_bookorbit_3_12_and_newer():
    """bookorbit#2451: from 3.12.0 BookOrbit's Hardcover sync sends the exact rating, so a half star is safe to copy."""
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.state import State

    class Client:
        def __init__(self, version):
            self.v, self.calls = version, []
            self.lib = [book(1, "Emma", ["Jane Austen"], ["epub"], hardcoverId="emma", rating=None, ratingExact=None,
                             readStatus={"status": "read"}),
                        book(2, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", rating=None, ratingExact=None,
                             readStatus={"status": "read"})]
        def version(self):
            return self.v
        def books(self):
            return [dict(b) for b in self.lib]
        def book(self, i):
            return {"id": i}
        def hardcover_settings(self):
            return {"enabled": True, "autoSyncOnRatingChange": True}
        def set_rating(self, i, r):                          # BookOrbit keeps the exact value, and rounds `rating`
            self.calls.append(("personal", i, r))
            next(b for b in self.lib if b["id"] == i).update(ratingExact=r,
                                                             rating=None if r is None else round(r + 0.01))
        def update(self, i, f):
            self.calls.append(("metadata", i, f["rating"]))

    class HC:
        def __init__(self, books):
            self.lib = books
        def fetch_library(self):
            return list(self.lib)

    emma = Book(10, "Emma", status="read", rating=3.5, slug="emma")
    dune = Book(11, "Dune", status="read", rating=3.75, slug="dune")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["bookorbit"].update(url="http://bo", api_key="k")
        eng = Engine(cfg, [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"), hardcover=HC([emma, dune]))
        old = Client((3, 11, 0))
        eng.bookorbit = lambda: old
        eng.bookorbit_from_hardcover([])
        assert old.calls == []                               # 3.11: half stars still left blank
        new = Client((3, 12, 0))
        eng.bookorbit = lambda: new
        eng.bookorbit_from_hardcover([emma, dune])
        assert new.calls == [("personal", 1, 3.5)], new.calls   # Emma's 3.5 copied; Dune's 3.75 isn't a half step
        assert new.lib[0]["rating"] == 4 and new.lib[0]["ratingExact"] == 3.5
        new.calls.clear()
        eng.bookorbit_from_hardcover([emma, dune])
        assert new.calls == []                               # the exact value is compared, not the rounded one
        emma.rating = 4.0
        eng.bookorbit_from_hardcover([emma])
        assert new.calls == [("personal", 1, 4)], new.calls  # whole stars go the same way
        new.calls.clear()
        emma.rating = None                                   # removed on Hardcover: cleared (Heliograph set it)
        eng.bookorbit_from_hardcover([emma])
        assert new.calls == [("personal", 1, None)], new.calls


def test_personal_reviews_go_from_bookorbit_to_hardcover():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.state import State

    class Client:
        def __init__(self):
            self.lib = [book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune"),
                        book(2, "Emma", ["Jane Austen"], ["epub"], hardcoverId="42"),
                        book(3, "Loose", ["X"], ["epub"]),                       # not linked to Hardcover
                        book(4, "Gone", ["Y"], ["epub"], hardcoverId="gone")]    # not in your Hardcover library
            self.notes = {1: "Spice.", 2: "Witty.", 3: "ignored", 4: "nowhere to go"}
        def books(self):
            return [dict(b) for b in self.lib]
        def book(self, i):
            return {"id": i, "personalNote": self.notes.get(i)}
        def update(self, i, f):
            raise AssertionError("ratings aren't touched here")
        def set_note(self, i, t):
            raise AssertionError("BookOrbit leads: its notes aren't overwritten")

    class HC:
        def __init__(self, books):
            self.lib, self.calls = books, []
        def fetch_library(self):
            return list(self.lib)
        def set_review(self, ub, t):
            self.calls.append((ub, t))
            next(b for b in self.lib if b.ub_id == ub).review = t

    dune = Book(10, "Dune", status="read", rating=4.0, slug="dune")
    emma = Book(12, "Emma", status="read", book_id=42, review="An older review I wrote on Hardcover")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["bookorbit"].update(url="http://bo", api_key="k", from_hardcover=True, reviews_to_hardcover=True)
        hc = HC([dune, emma])
        eng = Engine(cfg, [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"), hardcover=hc)
        client = Client()
        eng.bookorbit = lambda: client
        eng.hc = lambda: hc
        assert eng.bookorbit_reviews_to_hardcover() == 1
        assert hc.calls == [(10, "Spice.")]              # Emma's different Hardcover review is kept (overwrite off)
        assert eng.bookorbit_reviews_to_hardcover() == 0  # checked hourly
        hc.calls.clear()
        assert eng.bookorbit_reviews_to_hardcover(force=True) == 0 and hc.calls == []   # nothing new
        client.notes[1] = "Spice! Edited in BookOrbit."
        eng.bookorbit_reviews_to_hardcover(force=True)
        assert hc.calls == [(10, "Spice! Edited in BookOrbit.")]   # its own earlier copy is replaced
        hc.calls.clear()
        eng.common["overwrite_reviews"] = True
        client.notes[2] = "Witty, edited."                # a new edit asks again; overwrite on -> replaced
        eng.bookorbit_reviews_to_hardcover(force=True)
        assert hc.calls == [(12, "Witty, edited.")], hc.calls
        hc.calls.clear()
        client.notes[1] = ""                              # cleared in BookOrbit: the Hardcover review stays
        eng.bookorbit_reviews_to_hardcover(force=True)
        assert hc.calls == [] and dune.review == "Spice! Edited in BookOrbit."
        dune.rating = 5.0                                 # Hardcover -> BookOrbit still copies ratings, never reviews
        client.update = lambda i, f: hc.calls.append(("rating", i, f["rating"]))
        client.lib[0]["readStatus"] = {"status": "read"}
        eng.bookorbit_from_hardcover([dune, emma])
        assert hc.calls == [("rating", 1, 5)], hc.calls
        cfg["bookorbit"]["reviews_to_hardcover"] = False
        assert eng.bookorbit_reviews_to_hardcover(force=True) == 0


def test_cawpile_scores_go_with_the_review():
    from heliograph.bookorbit import CAWPILE, cawpile_line, without_cawpile
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.state import State

    def scored(*s, variant="fiction"):
        return {"variant": variant, "scores": dict(zip("cawpile", s)), "score": 0}
    line = "CAWPILE 8.4/10: Characters 9, Atmosphere 8, Writing 9, Plot 8, Intrigue 8, Logic 8, Enjoyment 9"
    assert cawpile_line(scored(9, 8, 9, 8, 8, 8, 9)) == line
    assert cawpile_line(scored(*[10] * 7)).startswith("CAWPILE 10/10: ")
    assert cawpile_line(scored(*[7] * 7, variant="nonfiction")).startswith("CAWPILE 7.0/10: Credibility 7, Authen")
    for bad in (None, {}, "x", scored(9, 8), scored(0, *[5] * 6), scored(*[5] * 7, variant="poetry")):
        assert cawpile_line(bad) is None, bad
    for v in CAWPILE:                                     # every mean rounds as BookOrbit's, and the line is recognised
        for total in range(7, 71):
            s = [total // 7 + (i < total % 7) for i in range(7)]
            got = cawpile_line(scored(*s, variant=v))
            assert float(got.split()[1].split("/")[0]) == int(total * 10 / 7 + 0.5) / 10
            assert without_cawpile(got) == "" and without_cawpile("Good.\n\n" + got) == "Good."
    assert without_cawpile("CAWPILE is a fun system") == "CAWPILE is a fun system"

    notes = {1: "Spice.", 2: "", 3: "", 4: "Plain."}
    scores = {1: scored(9, 8, 9, 8, 8, 8, 9), 2: scored(*[7] * 7), 3: scored(*[6] * 7)}

    class Client:
        def books(self):
            return [book(i, f"B{i}", ["A"], ["epub"], hardcoverId=str(i)) for i in (1, 2, 3, 4)]
        def book(self, i):
            return {"id": i, "personalNote": notes[i], "cawpile": scores.get(i)}

    class HC:
        def __init__(self):
            self.lib = [Book(i * 10, f"B{i}", status="read", book_id=i) for i in (1, 2, 3, 4)]
            self.lib[2].review, self.calls = "Written on Hardcover", []
        def fetch_library(self):
            return list(self.lib)
        def set_review(self, ub, t):
            self.calls.append((ub, t))
            next(b for b in self.lib if b.ub_id == ub).review = t

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg = Config(os.path.join(tmp, "c.json"))
        cfg["bookorbit"].update(url="http://bo", api_key="k", reviews_to_hardcover=True)
        hc = HC()
        eng = Engine(cfg, [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"), hardcover=hc)
        eng.bookorbit, eng.hc = Client, lambda: hc

        def run():
            hc.calls.clear()
            eng.bookorbit_reviews_to_hardcover(force=True)
            return list(hc.calls)
        assert run() == [(10, "Spice."), (40, "Plain.")]  # off: reviews only, as before
        cfg["bookorbit"]["cawpile_in_reviews"] = True
        eng.common["overwrite_reviews"] = True            # even so, a review is never replaced by scores alone
        sevens = cawpile_line(scores[2])
        assert run() == [(10, "Spice.\n\n" + line), (20, sevens)]
        assert hc.lib[2].review == "Written on Hardcover"
        assert run() == []                                # nothing new
        scores[2] = scored(*[8] * 7)                      # rescored: its own line is replaced
        assert run() == [(20, cawpile_line(scores[2]))]
        notes[1] = "Spice.\n\n" + line                    # a line that came back into the note isn't doubled
        assert run() == []
        notes[1] = ""                                     # clearing the Personal Review keeps the Hardcover one
        assert run() == [] and hc.lib[0].review.startswith("Spice.")
        eng.common["overwrite_reviews"] = False
        notes[1] = "Spice, again."                        # still known as Heliograph's own, so it can be replaced
        assert run() == [(10, "Spice, again.\n\n" + line)]
        cfg["bookorbit"]["cawpile_in_reviews"] = False    # turned off: the line goes where there's a review under it
        assert run() == [(10, "Spice, again.")]


def test_a_review_keeps_its_paragraphs():
    from heliograph.hardcover import review_text

    def slate(*ps):
        return {"document": {"children": [{"type": "paragraph", "children": [{"text": p}]} for p in ps]}}
    assert review_text({"review_raw": "Loved it.Sad end.", "review_slate": slate("Loved it.", "Sad end.")}
                       ) == "Loved it.\n\nSad end."
    assert review_text({"review_raw": "One.\nTwo.", "review_slate": slate("One.", "Two.")}) == "One.\nTwo."
    assert review_text({"review_raw": " Just one. ", "review_slate": None}) == "Just one."
    assert review_text({"review_raw": None}) is None and review_text({"review_raw": "x", "review_slate": "odd"}) == "x"


def test_your_library_record_of_a_book_wins():
    look = Look()
    mine = {"id": 3, "slug": "dune-1965", "title": "Dune", "authors": ["Frank Herbert"]}
    look.books["dune-1965"] = mine
    lib = bo.Library({"dune-1965": 31, "3": 31}, owned=[mine])
    # linked to another record of Dune: your library's record wins, with its edition
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", hardcoverEditionId="12"), look,
                     library=lib)
    assert p["changes"] == {"hardcoverId": "dune-1965", "hardcoverEditionId": "31"}, p
    assert "your Hardcover library has this book" in p["why"][0]
    # not linked yet: found in your library, no search needed
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"]), look, library=lib)
    assert p["changes"]["hardcoverId"] == "dune-1965" and "in your Hardcover library" in p["why"][0]
    # already on your library's record: nothing to do
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune-1965", hardcoverEditionId="31"),
                     look, library=lib)
    assert p["fix"] == "ok" and not p["changes"]
    # two records of it in your library: ambiguous, so the usual rules decide
    two = bo.Library({"dune-1965": 31}, owned=[mine, dict(mine, id=4, slug="dune-again")])
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", hardcoverEditionId="12"), look,
                     library=two)
    assert p["fix"] == "ok"
    # your library has it only a subtitle apart: not linked either way, it's yours to confirm
    sub = {"id": 5, "slug": "dune-sub", "title": "Dune: The Novel", "authors": ["Frank Herbert"]}
    look.books["dune-sub"] = sub
    near = bo.Library({"dune-sub": 51}, owned=[sub])
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", hardcoverEditionId="12"), look,
                     library=near)
    assert not p["changes"].get("hardcoverId") and p["suggestion"]["slug"] == "dune-sub", p
    assert "similar" in p["problem"] and "in your Hardcover library" in p["suggestion"]["reasons"]
    # ... and a book already on that record of yours stays on it
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune-sub", hardcoverEditionId="51"),
                     look, library=near)
    assert p["fix"] == "ok" and not p["changes"], p
    # a volume of a graphic adaptation isn't the book
    gn = bo.Library({}, owned=[{"id": 9, "slug": "dune-vol-1", "title": "Dune, Vol. 1", "authors": ["Frank Herbert"]}])
    assert bo.owned_match(gn, "Dune", ["Frank Herbert"], smartmatch.Matcher()) is None
    # nor is another book that shares words with it
    for other in ("The Way of Kings", "Ender's Game", "Earth Unaware"):
        lb = bo.Library({}, owned=[{"id": 8, "slug": "x", "title": other, "authors": ["A B"]}])
        title = {"The Way of Kings": "The Way of Kings Prime", "Ender's Game": "Ender's Shadow",
                 "Earth Unaware": "Earth Afire"}[other]
        assert bo.owned_match(lb, title, ["A B"], smartmatch.Matcher(), near=True) == (None, False), other


def test_books_you_have_read_keep_your_hardcover_edition():
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.state import State
    look = Look()
    # planner: Dune is in your Hardcover library with the print edition 11; you own the ebook in BookOrbit
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"]), look, library={"dune": 11, "1": 11})
    assert p["changes"] == {"hardcoverId": "dune", "hardcoverEditionId": "11"} and "you read" in p["why"][0]
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune", hardcoverEditionId="11"), look,
                     library={"dune": 11})
    assert p["fix"] == "ok" and not p["changes"]
    # not read: ebook
    assert bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"]), look)["changes"]["hardcoverEditionId"] == "12"

    class Client:
        def __init__(self):
            self.lib, self.updates = [book(1, "Dune", ["Frank Herbert"], ["epub"], hardcoverId="dune",
                                           hardcoverEditionId="12")], []
        def books(self):
            return [dict(b) for b in self.lib]
        def update(self, i, f):
            self.updates.append((i, dict(f)))
            self.lib[0].update(f)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc = NoLib()
        eng = Engine(Config(os.path.join(tmp, "c.json")), [], State(os.path.join(tmp, "s.db")), logging.getLogger("t"),
                     hardcover=hc)
        client = Client()
        eng.bookorbit = lambda: client
        orig = bo.HardcoverLookup
        bo.HardcoverLookup = lambda h: Look()
        try:
            eng.start_bookorbit_scan()
            while eng.bo_job["running"]:
                time.sleep(0.05)
            assert eng.bo_job["items"][0]["fix"] == "right"                 # not in your library: the ebook is right
            # ...then you read it in print
            hc.lib = [Book(9, "Dune", status="read", book_id=1, edition_id=11, slug="dune")]
            # checked before, but the edition differs now
            eng.start_bookorbit_scan()
            while eng.bo_job["running"]:
                time.sleep(0.05)
            item = eng.bo_job["items"][0]
            assert item["fix"] == "edition" and item["changes"] == {"hardcoverEditionId": "11"}, item
        finally:
            bo.HardcoverLookup = orig


def test_add_owned_waits_for_hardcover_to_show_it():
    from heliograph.hardcover import HardcoverClient, HardcoverError

    class HC(HardcoverClient):
        LIST_SETTLE = (0, 0, 0)
        def __init__(self, stale=0):
            self.stale, self.on, self.inserts = stale, set(), 0
        def _q(self, q, v):
            if q.startswith("mutation"):
                self.inserts += 1
                self.on.add(v["o"]["book_id"])
                return {"insert_list_book": None}                # Hardcover doesn't always hand back the id
            shown = self.on
            if self.inserts and self.stale:                     # reads straight after the insert lag behind
                self.stale -= 1
                shown = set()
            return {"me": [{"lists": [{"id": 5, "list_books": [{"id": 9, "book_id": x} for x in shown]}]}]}

    hc = HC()
    assert hc.add_owned(42) is True and hc.inserts == 1
    assert hc.add_owned(42) is False and hc.inserts == 1         # already there: nothing sent
    hc = HC(stale=3)
    assert hc.add_owned(7) is True and hc.inserts == 1           # shows up on the fourth read: fine, no re-insert
    hc = HC(stale=99)
    try:
        hc.add_owned(8)
        assert False, "should have raised"
    except HardcoverError as x:
        assert "Owned list" in str(x) and hc.inserts == 1


def test_bookorbit_shelves_become_hardcover_lists():
    from heliograph import bookorbit_jobs as bj
    from heliograph.hardcover import HardcoverDailyLimit, HardcoverError

    class Client:
        def __init__(self):
            self.shelves_ = [{"key": "1", "id": 1, "name": "Cosmere", "bookCount": 2, "smart": False},
                             {"key": "2", "id": 2, "name": "Horror", "bookCount": 1, "smart": False},
                             {"key": "3", "id": 3, "name": "Kobo", "bookCount": 1, "smart": False},
                             {"key": "s:1", "id": 1, "name": "Sci-Fi", "bookCount": 1, "smart": True}]
            self.on = {"1": ["the-way-of-kings", "mistborn", ""], "2": ["dracula"], "3": ["dune"], "s:1": ["dune"]}
        def shelves(self):
            return self.shelves_
        def shelf_books(self, key):
            return [{"id": i, "hardcoverId": s} for i, s in enumerate(self.on[key])]

    class HC:
        def __init__(self):
            self.lists = [{"id": 50, "slug": "horror", "name": "horror", "books": {99: 900}}]
            self.calls, self.fail, self.limit_at, self.n = [], set(), None, 5000
        def my_lists(self):
            return [dict(x, books=dict(x["books"])) for x in self.lists]
        def book_ids(self, slugs):
            self.calls.append(("ids", sorted(slugs)))
            known = {"the-way-of-kings": 1, "mistborn": 2, "dracula": 3, "dune": 4, "elantris": 5}
            known.update({f"b{i}": 100 + i for i in range(20)})
            return {s: i for s, i in known.items() if s in slugs}
        def create_list(self, name):
            self.lists.append({"id": 60 + len(self.lists), "slug": name.lower(), "name": name, "books": {}})
            self.calls.append(("make", name))
            return self.lists[-1]["id"]
        def lst(self, lid):
            return next(x for x in self.lists if x["id"] == lid)
        def add_to_list(self, lid, bid):
            if bid == self.limit_at:
                raise HardcoverDailyLimit(3600, 5000)
            if bid in self.fail:
                raise HardcoverError("nope")
            self.n += 1                                       # entry ids are unique across lists
            self.lst(lid)["books"][bid] = self.n
            self.calls.append(("add", lid, bid))
            return self.n
        def take_off_list(self, lbid):
            for x in self.lists:
                for b, i in list(x["books"].items()):
                    if i == lbid:
                        del x["books"][b]
                        self.calls.append(("off", x["id"], b))
                        return
            raise HardcoverError("no such entry")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, _hc, *_ = owned_setup(tmp, [])
        client, hc = Client(), HC()
        eng.bookorbit, eng.hc = (lambda: client), (lambda: hc)
        eng.config["bookorbit"].update(url="http://bo", api_key="k")
        r = eng.pick_shelves(["1", "2", "77"])
        assert eng.config["bookorbit"]["shelves"] == "1,2"
        assert [x["on"] for x in r["shelves"]] == [True, True, False, False]
        eng.copy_shelves()
        cosmere = next(x for x in hc.lists if x["name"] == "Cosmere")
        assert ("make", "Cosmere") in hc.calls and set(cosmere["books"]) == {1, 2}
        assert set(hc.lst(50)["books"]) == {99, 3}           # the existing list (any case) is used, yours stays
        last = json.loads(eng.state.get("bo_shelves_last"))
        assert last["added"] == 3 and last["skipped"] == 1 and last["made"] == ["Cosmere"], last
        # nothing changed: nothing sent, and slugs aren't looked up again
        n = len(hc.calls)
        eng.copy_shelves()
        assert len(hc.calls) == n
        # one leaves the shelf, one comes on; a book you took off the list yourself isn't put back
        del hc.lst(50)["books"][3]
        client.on["1"] = ["the-way-of-kings", "elantris"]
        hc.fail = {5}
        eng.copy_shelves()
        assert set(cosmere["books"]) == {1} and ("off", cosmere["id"], 2) in hc.calls
        assert set(hc.lst(50)["books"]) == {99}
        hc.fail = set()
        eng.copy_shelves()                                     # the failed one is tried again
        assert set(cosmere["books"]) == {1, 5}
        # a book you put on the list yourself doesn't come off when it leaves the shelf
        client.on["2"] = ["dracula", "dune"]
        hc.lst(50)["books"][4] = 777
        eng.copy_shelves()
        client.on["2"] = ["dracula"]
        eng.copy_shelves()
        assert 4 in hc.lst(50)["books"]
        # all shelves, including later ones; a shelf with nothing on Hardcover (say, only books of a library you
        # don't sync) makes no empty list there
        client.shelves_.append({"key": "9", "id": 9, "name": "Games", "bookCount": 2, "smart": False})
        client.on["9"] = ["", ""]
        r = eng.pick_shelves([], every=True)
        assert r["all"] and all(x["on"] for x in r["shelves"])
        eng.copy_shelves()
        assert any(x["name"] == "Kobo" for x in hc.lists)
        assert not any(x["name"] == "Games" for x in hc.lists)
        scifi = next(x for x in hc.lists if x["name"] == "Sci-Fi")
        assert set(scifi["books"]) == {4}
        # a smart shelf: a book that stops matching its rules comes off
        client.on["s:1"] = ["elantris"]
        eng.copy_shelves()
        assert set(scifi["books"]) == {5}
        # a big shelf goes SHELF_ADDS books a run; the rest follow next time
        eng.pick_shelves(["3"])
        client.on["3"] = ["dune"] + [f"b{i}" for i in range(20)]
        old, bj.SHELF_ADDS = bj.SHELF_ADDS, 8
        try:
            eng.copy_shelves()
            kobo = next(x for x in hc.lists if x["name"] == "Kobo")
            assert len(kobo["books"]) == 9 and json.loads(eng.state.get("bo_shelves_last"))["later"] == 12
            eng.copy_shelves()
            eng.copy_shelves()
            assert len(kobo["books"]) == 21
        finally:
            bj.SHELF_ADDS = old
        # Hardcover's daily limit midway: what was added is remembered, the rest comes later
        client.on["3"] = ["dune"]
        eng.copy_shelves()
        assert set(kobo["books"]) == {4}
        client.on["3"] = ["dune"] + [f"b{i}" for i in range(6)]
        hc.limit_at = 103
        eng.copy_shelves()
        assert set(kobo["books"]) == {4, 100, 101, 102}
        hc.limit_at = None
        eng.copy_shelves()
        assert set(kobo["books"]) == {4} | {100 + i for i in range(6)}
        client.on["3"] = ["dune"]
        eng.copy_shelves()
        assert set(kobo["books"]) == {4}                     # all of them were remembered as Heliograph's


def test_shelves_go_when_they_change_not_every_sync():
    shelves = [{"key": "1", "id": 1, "name": "Horror", "bookCount": 3, "updatedAt": "a", "smart": False},
               {"key": "2", "id": 2, "name": "Kobo", "bookCount": 1, "updatedAt": "a", "smart": False}]

    class Client:
        reads = 0
        def shelves(self):
            Client.reads += 1
            return [dict(x) for x in shelves]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, *_ = owned_setup(tmp, [])
        eng.bookorbit = lambda: Client()
        runs = []
        eng.copy_shelves = lambda: runs.append(1)
        eng.config["bookorbit"].update(url="http://bo", api_key="k", shelves="1")

        def sync():
            eng.bookorbit_shelves_auto()
            t = getattr(eng, "_shelves_thread", None)
            if t:
                t.join()
            return len(runs)

        assert sync() == 1                                   # the first time
        assert sync() == 1 and Client.reads == 2             # nothing changed: BookOrbit asked, Hardcover not
        shelves[1]["bookCount"] = 2
        assert sync() == 1                                   # a shelf you didn't pick changed
        shelves[0]["bookCount"] = 4
        assert sync() == 2                                   # yours did: sent at this sync
        eng.state.set("bo_shelves_last", json.dumps({"later": 40}))
        assert sync() == 3                                   # a big shelf with books left: the next sync goes on
        eng.state.set("bo_shelves_last", json.dumps({"later": 0}))
        assert sync() == 3
        eng.state.set("bo_shelves_at", str(time.time() - 3700))
        assert sync() == 4                                   # the hourly full copy
        eng.config["bookorbit"]["shelves"] = ""
        assert sync() == 4 and Client.reads == 7             # nothing picked: BookOrbit isn't asked either


def test_bookorbit_client_reads_shelves_and_smart_shelves():
    calls = []

    class C(bo.BookOrbitClient):
        def _req(self, method, path, **kw):
            calls.append((method, path, kw.get("json")))
            if path == "/api/v1/collections":
                return [{"id": 4, "name": "Horror"}]
            if path == "/api/v1/smart-scopes":
                return [{"id": 2, "name": "Fantasy"}]
            page = kw["json"]["pagination"]["page"]
            return {"items": [{"hardcoverId": f"x{page}-{i}"} for i in range(100 if page == 0 else 5)], "total": 105}

    c = C("http://bo", "k")
    assert [(s["key"], s["smart"]) for s in c.shelves()] == [("4", False), ("s:2", True)]
    assert len(c.shelf_books("s:2")) == 105
    assert calls[-1][:2] == ("POST", "/api/v1/smart-scopes/2/books/query")
    c.shelf_books("4")
    assert calls[-1][:2] == ("POST", "/api/v1/collections/4/books/query")


def test_bookorbit_client_asks_only_for_the_synced_libraries():
    """A big library that isn't synced isn't read at all; whenever the filter can't be trusted, everything is asked for
    and sorted out here."""
    asked, libs = [], [{"id": 2, "name": "Novels"}, {"id": 5, "name": "Games"}]
    books = [{"id": i, "libraryId": 2} for i in range(120)] + [{"id": 1000 + i, "libraryId": 5} for i in range(900)]
    mode = {"filter": "works", "libraries": "work"}

    class C(bo.BookOrbitClient):
        def _req(self, method, path, **kw):
            if path == "/api/v1/libraries":
                if mode["libraries"] != "work":
                    raise bo.BookOrbitError("no access")
                return libs
            ask, rows = kw["json"], books
            asked.append(ask)
            if ask.get("filter"):
                if mode["filter"] == "refused":
                    raise bo.BookOrbitError("HTTP 400")
                if mode["filter"] == "works":
                    rule = ask["filter"]["rules"][0]
                    assert (rule["field"], rule["operator"]) == ("library", "includesAny")
                    ids = {x["id"] for x in libs if x["name"] in rule["value"]}
                    rows = [b for b in books if b["libraryId"] in ids]
                if mode["filter"] == "nothing":
                    rows = []
            at = ask["pagination"]["page"] * 100
            return {"items": rows[at:at + 100], "total": len(rows)}

    def read(only, **m):
        mode.update({"filter": "works", "libraries": "work"}, **m)
        asked.clear()
        c = C("http://bo", "k", only=only)
        return len(c.books()), len(asked), any(a.get("filter") for a in asked)

    assert read({2}) == (120, 2, True)                       # 2 pages, not 11
    assert read(None) == (1020, 11, False)                   # every library
    assert read({2, 5}) == (1020, 11, False)
    assert read(set()) == (0, 0, False)
    assert read({2}, filter="refused") == (120, 12, True)    # an older BookOrbit: as before
    assert read({2}, filter="ignored") == (120, 11, True)
    assert read({2}, filter="nothing") == (120, 12, True)    # nothing found is never believed
    assert read({2}, libraries="refused") == (120, 11, False)
    assert read({2, 9}) == (120, 11, False)                  # one of them is unknown
    libs[0]["name"] = "Fiction"
    assert read({2}) == (120, 2, True)                       # renamed


def test_bookorbit_client_leaves_out_libraries_not_synced():
    class C(bo.BookOrbitClient):
        def _req(self, method, path, **kw):
            if path == "/api/v1/libraries":
                return [{"id": 2, "name": "Books"}, {"id": 5, "name": "Games"}]
            return {"items": [{"id": 1, "libraryId": 2}, {"id": 2, "libraryId": 5}, {"id": 3}], "total": 3}

    c = C("http://bo", "k")
    assert [b["id"] for b in c.books()] == [1, 2, 3]                       # no choice made: every library
    c.only = {2}
    assert [b["id"] for b in c.books()] == [1, 3]                          # a book without a library id stays
    assert [b["id"] for b in c.shelf_books("4")] == [1, 3]
    assert [x["name"] for x in c.libraries()] == ["Books", "Games"]


def test_a_library_made_later_is_not_synced_until_ticked():
    from heliograph import bookorbit_jobs as bj

    libs = [{"id": 2, "name": "Books", "bookCount": 900}]

    class C(bo.BookOrbitClient):
        def _req(self, method, path, **kw):
            if path == "/api/v1/libraries":
                return [dict(x) for x in libs]
            return {"items": [{"id": 1, "libraryId": 2}, {"id": 2, "libraryId": 5}], "total": 2}

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, *_ = owned_setup(tmp, [])
        eng.config["bookorbit"].update(url="http://bo", api_key="k")
        real = bo.BookOrbitClient
        bo.BookOrbitClient = C
        try:
            assert [b["id"] for b in eng.bookorbit().books()] == [1]        # the first look: what's there syncs
            libs.append({"id": 5, "name": "Games", "bookCount": 30000})
            eng._bo_libs = None
            r = eng.bookorbit_libraries()
            assert [(x["id"], x["on"], x["new"]) for x in r["libraries"]] == [(2, True, False), (5, False, True)]
            assert [b["id"] for b in eng.bookorbit().books()] == [1]        # a new library stays out
            r = eng.pick_libraries([2, 5])
            assert [(x["on"], x["new"]) for x in r["libraries"]] == [(True, False), (True, False)]
            assert [b["id"] for b in eng.bookorbit().books()] == [1, 2]
            r = eng.pick_libraries([2])
            assert eng.config["bookorbit"]["libraries_off"] == "5"
            assert [b["id"] for b in eng.bookorbit().books()] == [1]
            eng._bo_libs = None                                              # BookOrbit away: the last list holds
            C._req, ok = (lambda self, m, p, **kw: (_ for _ in ()).throw(bo.BookOrbitError("down"))
                          if p == "/api/v1/libraries" else ok(self, m, p, **kw)), C._req
            assert eng.bookorbit().only == {2}
        finally:
            bo.BookOrbitClient = real


def test_a_right_match_with_another_title_is_kept():
    look = Look()
    look.books["the-first-part"] = {"id": 3, "slug": "the-first-part", "title": "The First Part of King Oswin",
                                    "authors": ["Ann Author"]}
    look.eds[3] = [dict(ed(31, 4), title="King Oswin", isbn13="9780306406157"), dict(ed(32, 1), title="Other")]
    k = {"hardcoverId": "the-first-part", "hardcoverEditionId": "31"}
    p = bo.plan_book(book(1, "King Oswin", ["Ann Author"], ["epub"], **k), look)           # the edition has your title
    assert p["fix"] == "ok" and not p["changes"] and not p["problem"], p
    look.eds[3].append(dict(ed(33, 4, users=900), title="Oswin, Annotated"))               # more popular: not taken
    p = bo.plan_book(book(1, "King Oswin", ["Ann Author"], ["epub"], **k), look)
    assert p["fix"] == "ok" and not p["changes"], p
    p = bo.plan_book(book(1, "Oswin: A Play", ["Ann Author"], ["epub"], isbn13="9780306406157", **k), look)
    assert p["fix"] == "ok" and not p["changes"] and not p["problem"], p
    p = bo.plan_book(book(1, "Oswin: A Play", ["Ann Author"], ["epub"], **k), look)        # nothing says it's this one
    assert p["problem"] == "not found on Hardcover"
    p = bo.plan_book(book(1, "Oswin: A Play", ["Ann Author"], ["epub"], **k), look, chosen=[["Oswin: A Play", 3]])
    assert p["fix"] == "ok" and not p["problem"], p                                        # you picked it yourself
    # a suggestion that came from the search isn't called a book in your library
    look.search = lambda title, authors: [{"id": 1, "slug": "dune", "title": "Dune: The Graphic Novel, Book One",
                                           "authors": ["Frank Herbert"], "users": 1, "pages": None, "isbns": []}]
    p = bo.plan_book(book(1, "Dune", ["Frank Herbert"], ["epub"]), look)
    assert "library" not in " ".join(p["why"] + [p["problem"] or ""]), p


ALL = [test_a_failed_owned_run_is_tried_again_soon_and_becomes_an_alert, test_a_right_match_with_another_title_is_kept,
       test_cawpile_scores_go_with_the_review, test_a_review_keeps_its_paragraphs,
       test_bookorbit_shelves_become_hardcover_lists, test_shelves_go_when_they_change_not_every_sync,
       test_bookorbit_client_reads_shelves_and_smart_shelves,
       test_bookorbit_client_asks_only_for_the_synced_libraries,
       test_bookorbit_client_leaves_out_libraries_not_synced, test_a_library_made_later_is_not_synced_until_ticked,
       test_add_owned_waits_for_hardcover_to_show_it,
       test_hardcover_owned_list_syncs_to_services,
       test_owned_list_leaves_a_book_it_could_not_mark_for_a_while, test_mark_bookorbit_books_as_owned,
       test_your_library_record_of_a_book_wins, test_books_you_have_read_keep_your_hardcover_edition,
       test_ratings_and_reviews_from_hardcover, test_half_stars_go_to_bookorbit_3_12_and_newer,
       test_personal_reviews_go_from_bookorbit_to_hardcover, test_set_aside_a_book_hardcover_doesnt_have,
       test_kind_and_edition_rules, test_plan_book, test_engine_scan_apply_and_ebook_switch,
       test_scan_pauses_at_hardcovers_daily_limit, test_parse_ref, test_find_on_hardcover_and_paste,
       test_apply_uses_a_ticked_suggestion_and_hardcover_url]

if __name__ == "__main__":
    for t in ALL:
        try:
            t()
        except Exception:
            print("FAILED:", t.__name__)
            raise
    print("bookorbit tests passed")
