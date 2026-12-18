"""Fixes from the December 2026 code audit."""
import logging
import os
import sys
import tempfile
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import smartmatch
from heliograph.matching import isbn_forms
from heliograph.hardcover import Book, HardcoverClient

LOG = logging.getLogger("t")


def test_isbn_forms_ignores_malformed_isbns():
    assert isbn_forms("12X4567890") == set() and isbn_forms("978X123456789") == set()      # used to raise
    assert isbn_forms("0-306-40615-2") == {"0306406152", "9780306406157"}
    assert isbn_forms("9780306406157") == {"9780306406157", "0306406152"}


def test_volume_words_inside_other_words_are_not_volumes():
    assert smartmatch.volume_numbers("Casino 3") == set()            # "no 3"
    assert smartmatch.volume_numbers("The Notebook 2") == set()      # "book 2"
    assert smartmatch.volume_numbers("Counterpart 2") == set()       # "part 2"
    assert smartmatch.volume_numbers("Book 2") == {2} and smartmatch.volume_numbers("Saga #4") == {4}
    assert smartmatch.volume_numbers("Fullmetal Alchemist, Vol. 2") == {2}


def test_same_isbn_in_its_other_form_counts():
    r = smartmatch.assess("Dune", ["Frank Herbert"],
                          {"title": "Dune", "authors": ["Frank Herbert"], "isbn": "0306406152"},
                          ["9780306406157"])
    assert r["features"]["isbn"] == 1.0 and "same ISBN" in r["reasons"]


def test_hydrate_many_fetches_editions_in_batches():
    hc = HardcoverClient.__new__(HardcoverClient)
    hc._ed_cache, queries = {}, []
    def q(query, variables=None):
        queries.append(variables)
        return {"editions": [{"id": i, "pages": 100 + i, "isbn_13": f"978{i:010d}", "isbn_10": None}
                             for i in variables["ids"] if i != 5]}
    hc._q = q
    books = [Book(n, f"B{n}", edition_id=n) for n in range(1, 151)]
    hc.hydrate_many(books)
    assert [len(v["ids"]) for v in queries] == [100, 50]                   # 2 queries, not 150
    assert books[0].isbn13 == "9780000000001" and books[0].total_pages == 101 and books[0].hydrated
    assert books[4].isbn13 is None and books[4].hydrated                    # edition 5: Hardcover has none
    hc.hydrate_many(books)
    assert len(queries) == 2                                                # already known


def test_a_busy_service_is_not_backed_off_for_hours():
    from test_bookorbit import owned_setup, wait
    from heliograph.engine import Busy
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, hc, gr, sg, plain = owned_setup(tmp, [Book(10, "Dune", status="read", book_id=7)], owned=[7])
        eng.state.save_link(10, "goodreads", remote_id="G10")
        gr.fail = Busy("Goodreads is busy")
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert eng.state.get("owned_failed") in (None, "{}")
        gr.fail = None
        eng.sync_owned()
        wait(eng, "_owned_thread")
        assert gr.calls == ["G10", "G10"] and "G10" in gr.owned             # tried again on the next cycle


def test_fable_isbn_lookup_needs_that_isbn():
    from heliograph.config import Config
    from heliograph.providers.fable import Fable
    from heliograph.providers.base import Match
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        p = Fable(Config(os.path.join(tmp, "c.json")), LOG)
        other = {"id": "a", "title": "Some Other Book", "isbn": "9781111111111", "authors": [{"name": "X"}]}
        mine = {"id": "b", "title": "Dune", "isbn": "0306406152", "authors": [{"name": "Frank Herbert"}]}
        p.finalize = lambda c: Match(c["id"])
        p.by_isbn = lambda isbn: None                                   # Fable's own lookup: not there either
        with mock.patch.object(p, "_books", return_value=[other]):
            assert p.lookup_isbn("9780306406157") is None                   # used to link the first result
        with mock.patch.object(p, "_books", return_value=[other, mine]):
            assert p.lookup_isbn("9780306406157").id == "b"                 # its ISBN-10 is the same book


def test_goodreads_isbn_search_fallback_checks_the_isbn():
    from heliograph.config import Config
    from heliograph.providers import goodreads as gr
    from heliograph.providers.base import Match
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        p = gr.Goodreads(Config(os.path.join(tmp, "c.json")), LOG)
        p.finalize = lambda c: Match(c["id"])
        p._autocomplete = lambda q: []
        shows = {"1": False, "2": True}
        p._shows_isbn = lambda bid, isbn: shows[bid]
        p.search = lambda q: [{"id": "1"}, {"id": "2"}]
        assert p.lookup_isbn("9780306406157") is None                       # a results list: the first must show it
        p.search = lambda q: [{"id": "1"}]
        assert p.lookup_isbn("9780306406157").id == "1"                     # sent straight to the edition


def test_web_rejects_bad_input_with_400():
    from test_web import setup, call
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cfg, hc, p, eng, srv = setup(tmp)
        try:
            assert call(srv, "GET", "/api/books?limit=abc")[0] == 400
            assert call(srv, "GET", "/api/log?n=x")[0] == 400
            assert call(srv, "GET", "/api/books?limit=-5")[0] == 200        # kept in range
            assert call(srv, "POST", "/api/sync", body=[1, 2])[0] == 400     # not a JSON object
        finally:
            srv.stop()


def test_about_only_says_newer_when_it_is():
    import requests
    from heliograph import web, __version__
    from test_web import setup, call
    class R:
        def __init__(self, code, d):
            self.status_code, self._d = code, d
        def json(self):
            return self._d
    for latest, newer in (("0.0.1", False), (__version__, False), ("999.0.0", True)):
        real = requests.get
        requests.get = lambda url, **kw: R(200, {"tag_name": "v" + latest})
        web._latest.clear()
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                cfg, hc, p, eng, srv = setup(tmp)
                try:
                    assert call(srv, "GET", "/api/about")[1]["heliograph"]["newer"] is newer, latest
                finally:
                    srv.stop()
        finally:
            requests.get = real


def test_save_link_keeps_both_of_two_threads_changes():
    import threading
    from heliograph.state import State
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        st = State(os.path.join(tmp, "s.db"))
        st.save_link(1, "fable", remote_id="R")
        go = threading.Barrier(2)
        def a():
            go.wait()
            for _ in range(200):
                st.save_link(1, "fable", error="x")
        def b():
            go.wait()
            for _ in range(200):
                st.save_link(1, "fable", remote_pages=300)
        ts = [threading.Thread(target=a), threading.Thread(target=b)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        link = st.link(1, "fable")
        assert link["remote_id"] == "R" and link["error"] == "x" and link["remote_pages"] == 300


def test_fable_reads_every_page_of_your_lists():
    from heliograph.config import Config
    from heliograph.providers.fable import Fable
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        p = Fable(Config(os.path.join(tmp, "c.json")), LOG)
        p._uid = lambda: "U"
        lists = [{"id": f"L{i}", "name": f"List {i}", "type": "user"} for i in range(120)]
        lists[70] = {"id": "FAV", "name": "Favorites", "type": "user"}
        lists[110] = {"id": "S", "type": "system", "system_type": "finished"}
        def req(path, *a, **kw):
            off = int(path.split("offset=")[1].split("&")[0])
            return 200, {"results": lists[off:off + 50], "next": "more" if off + 50 < len(lists) else None}
        p._req = req
        assert p._favorites_list() == "FAV" and p._list_ids() == {"finished": "S"}


def test_librarything_doesnt_add_a_finish_date_it_already_has():
    from heliograph.config import Config
    from heliograph.providers.librarything import LibraryThing
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        p = LibraryThing(Config(os.path.join(tmp, "c.json")), LOG)
        saved = []
        rows = [{"started": "2024-01-01", "finished": "2024-02-01"}, {"started": "", "finished": "2025-05-05"}]
        p._reading_date_rows = lambda w, c, u: [dict(r) for r in rows]
        p._save_reading_date_rows = lambda w, c, u, r: saved.append(r)
        st = {"book_id": "1", "id": "2", "usernum": "9"}
        p._finish_read(st, "2024-02-01")                    # an earlier read, not the last row
        assert saved == []
        p._finish_read(st, "2026-12-01")
        assert saved[-1][-1] == {"started": "", "finished": "2026-12-01"} and len(saved[-1]) == 3


def test_bookorbit_progress_that_never_reaches_hardcover_is_flagged():
    """BookOrbit bug #2362: it logs progress as synced while writing to a deleted Hardcover read."""
    from test_bookorbit import owned_setup
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        books = [Book(10, "Stuck", status="reading", book_id=1, slug="stuck"),
                 Book(11, "Fine", status="reading", book_id=2, slug="fine"),
                 Book(12, "Read on", status="reading", book_id=3, slug="read-on"),
                 Book(13, "Audio", status="reading", book_id=4, slug="audio")]
        eng, hc, gr, sg, plain = owned_setup(tmp, books)
        hc.lib = books
        hc.read_progress = lambda ids: {10: 19.4, 11: 31.1, 12: 10.0, 13: 5.0}
        synced = "2026-12-04T23:59:11.091Z"
        def bo(i, slug, fmt="epub"):
            return {"id": i, "title": slug.title(), "hardcoverId": slug, "readStatus": {"status": "reading"},
                    "files": [{"role": "primary", "format": fmt}]}
        class Client:
            def hardcover_settings(self):
                return {"effectiveEnabled": True, "autoSyncOnProgressUpdate": True}
            def books(self):
                return [bo(1, "stuck"), bo(2, "fine"), bo(3, "read-on"), bo(4, "audio", "m4b")]
            def sync_state(self, i):
                return {"lastSyncedAt": synced, "syncError": None}
            def progress(self, i):
                at = "2026-12-05T01:00:00.000Z" if i == 3 else "2026-12-04T23:59:02.000Z"   # 3: read on since its sync
                return [{"fileId": 1, "percentage": 31.16 if i != 4 else 50, "updatedAt": at},
                        {"fileId": 2, "percentage": 0, "updatedAt": None}]
        eng.bookorbit = lambda: Client()
        hc.fetch_library = lambda: list(books)
        assert eng.bookorbit_check_progress(force=True) == [{"title": "Stuck", "bookorbit": 31, "hardcover": 19}]
        assert eng.bo_stuck and eng.bookorbit_check_progress() is eng.bo_stuck              # hourly, not every cycle


ALL = [test_isbn_forms_ignores_malformed_isbns, test_volume_words_inside_other_words_are_not_volumes,
       test_same_isbn_in_its_other_form_counts, test_hydrate_many_fetches_editions_in_batches,
       test_a_busy_service_is_not_backed_off_for_hours, test_fable_isbn_lookup_needs_that_isbn,
       test_goodreads_isbn_search_fallback_checks_the_isbn, test_web_rejects_bad_input_with_400,
       test_about_only_says_newer_when_it_is, test_save_link_keeps_both_of_two_threads_changes,
       test_fable_reads_every_page_of_your_lists, test_librarything_doesnt_add_a_finish_date_it_already_has,
       test_bookorbit_progress_that_never_reaches_hardcover_is_flagged]

if __name__ == "__main__":
    for t in ALL:
        t()
    print(f"{len(ALL)} passed")
