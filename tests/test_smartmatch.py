import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph import smartmatch as sm


def verdict(title, authors, cand_title, cand_authors=None, our_pages=None, **kw):
    cand = {"id": "x", "title": cand_title, "authors": cand_authors if cand_authors is not None else authors}
    cand.update(kw)
    r = sm.Matcher().evaluate(title, authors, [cand], pages=our_pages)[0]
    return r


def ok(*a, **kw):
    return verdict(*a, **kw)["ok"]


def blocked(*a, **kw):
    return verdict(*a, **kw)["blocked"]


def test_real_cases_from_a_library_cleanup():
    dekker, sanderson = ["Ted Dekker"], ["Brandon Sanderson"]
    # the service adds a subtitle Hardcover doesn't have: linked when something else agrees (pages), else suggested
    assert ok("Green", dekker, "Green: The Beginning and the End (The Circle, #0)", our_pages=390, pages=392)
    g = verdict("Black", dekker, "Black: The Birth of Evil")
    assert not g["ok"] and not g["blocked"] and g["confidence"] >= sm.SUGGEST
    assert ok("Red", dekker, "Red (Circle Book 2)")                 # only a series tag added: plain match
    # ...but never a collection of them
    assert blocked("Green", dekker, "The Complete Circle Series: Black/Red/White/Green") == "a box set / collection"
    assert not ok("Green", dekker, "Black/Red/White/Green")
    # Vol. / Volume / Book / # / roman numerals are the same thing; a different number never is
    assert ok("White Sand, Vol. 1", sanderson, "White Sand, Volume 1 (White Sand, #1)")
    assert ok("White Sand, Vol. 2", sanderson, "White Sand Volume II")
    assert "volume 2" in blocked("White Sand, Vol. 1", sanderson, "White Sand, Volume 2")
    assert blocked("Fullmetal Alchemist, Vol. 2", ["Hiromu Arakawa"],
                   "Fullmetal Alchemist, Vol. 20 (Fullmetal Alchemist, #20)")
    assert blocked("Fullmetal Alchemist, Vol. 2", ["Hiromu Arakawa"], "Fullmetal Alchemist (3-in-1 Edition), Vol. 2")
    # series tags aren't volume numbers; a volume of something you have as a single book isn't it
    assert ok("Red Rising", ["Pierce Brown"], "Red Rising (Red Rising Saga, #1)")
    assert not ok("Dune", ["Frank Herbert"], "Dune: The Graphic Novel, Book 1")
    assert not ok("Dune", ["Frank Herbert"], "Dune Messiah")
    # the old rules' traps stay closed
    assert blocked("The Hobbit, or There and Back Again", ["J.R.R. Tolkien"], "The Hobbit (Part 1 and 2) Slipcase")
    assert ok("The Hobbit, or There and Back Again", ["J.R.R. Tolkien"], "The Hobbit")
    # noise, spelling and author problems
    assert ok("Project Hail Mary", ["Andy Weir"], "Project Hail Mary: A Novel")
    assert ok("Harry Potter and the Philosopher's Stone", ["J.K. Rowling"], "Harry Potter and the Sorcerer's Stone")
    assert blocked("The Lion, the Witch and the Wardrobe", ["C.S. Lewis"], "The Lion, the Witch and the Wardrobe",
                   ["frank herbert"]) == "a different author"
    assert blocked("Mere Christianity", ["C.S. Lewis"], "Mere Christianity: Study Guide") == "a study guide or summary"
    assert (blocked("White Sand, Vol. 2", sanderson, "White Sand: Volume 2 [Dramatized Adaptation]")
            == "a dramatised adaptation")
    # one-book "collections" you actually have, and the ones whose title says several books
    assert ok("A Knight of the Seven Kingdoms", ["George R.R. Martin"],
              "A Knight of the Seven Kingdoms (The Tales of Dunk and Egg, #1-3)")
    assert ok("Vinland Saga Omnibus, Vol. 1", ["Makoto Yukimura"], "Vinland Saga (2-in-1 Omnibus), Vol. 1")
    # no author on the other side: the title has to be (nearly) exact
    assert ok("The Holy Bible: King James Version", ["Anonymous"], "The Holy Bible: King James Version",
              ["Unknown Author"])
    assert not ok("The Holy Bible", ["Anonymous"], "The Holy Bible: King James Version", ["Unknown Author"])


def test_ranking_suggestions_and_reasons():
    m = sm.Matcher()
    cands = [{"id": "box", "title": "Skyward 4-Book Boxed Set", "authors": ["Brandon Sanderson"]},
             {"id": "sub", "title": "Skyward: Book One", "authors": ["Brandon Sanderson"]},
             {"id": "exact", "title": "Skyward (Skyward, #1)", "authors": ["Brandon Sanderson"], "isbn": "111"}]
    assert [c["id"] for c in m.ranked("Skyward", ["Brandon Sanderson"], cands, isbns=["111"])] == ["exact"]
    best = m.evaluate("Skyward", ["Brandon Sanderson"], cands, isbns=["111"])[0]
    assert best["cand"]["id"] == "exact" and "same ISBN" in best["reasons"] and best["confidence"] > 0.95
    # a near miss is suggested (never a blocked one)
    near = m.suggestion("The Way of Kings", ["Brandon Sanderson"],
                        [{"id": "b", "title": "The Way of Kings Boxed Set", "authors": ["Brandon Sanderson"]},
                         {"id": "n", "title": "Way of Kings: Prime", "authors": ["Brandon Sanderson"]}])
    assert near and near["cand"]["id"] == "n" and not near["ok"]
    assert m.suggestion("Dune", ["Frank Herbert"], [{"id": "z", "title": "Zebra", "authors": ["Someone Else"]}]) is None


def test_learning_from_your_choices_is_bounded():
    m = sm.Matcher()
    cands = [{"id": "a", "title": "Elantris", "authors": ["Brandon Sanderson"], "pages": 200},
             {"id": "b", "title": "Elantris", "authors": ["Brandon Sanderson"], "pages": 640}]
    before = dict(m.weights)
    for _ in range(200):                                    # you keep picking the one whose page count fits
        m.learn("Elantris", ["Brandon Sanderson"], cands, 1, pages=630)
    assert m.weights["pages"] > before["pages"]
    assert all(abs(m.weights[k] - sm.DEFAULT_WEIGHTS[k]) <= sm.MAX_DRIFT + 1e-9 for k in m.weights)
    assert m.ranked("Elantris", ["Brandon Sanderson"], cands, pages=630)[0]["id"] == "b"
    # a choice the rules forbid teaches nothing
    assert not sm.Matcher().learn("Skyward", ["Brandon Sanderson"],
                                  [{"id": "x", "title": "Skyward 4-Book Boxed Set", "authors": ["Brandon Sanderson"]}],
                                  0)
    assert (sm.Matcher({"pages": 9, "nonsense": 1}).weights["pages"] == 9
            and "nonsense" not in sm.Matcher({"nonsense": 1}).weights)


def test_helpers():
    assert sm.volume_numbers("Fullmetal Alchemist, Vol. 27") == {27}
    assert sm.volume_numbers("Critical Role: Vox Machina Origins Volume II") == {2}
    assert sm.volume_numbers("The Fellowship of the Ring, Book One") == {1}
    assert sm.volume_numbers("Batman: Year One") == set() and sm.volume_numbers("Fahrenheit 451") == set()
    assert sm.clean_title("The Well of Ascension (Mistborn, #2)") == "The Well of Ascension"
    assert sm.clean_title("Embers [Hardcover]") == "Embers"
    q = sm.query_variants("Green: The Beginning and the End", ["Ted Dekker"])
    assert q[0] == "Green: The Beginning and the End Ted Dekker" and "Green Dekker" in q and len(q) == len(set(q))


def _engine(tmp, results):
    import logging
    from heliograph.config import Config
    from heliograph.engine import Engine
    from heliograph.hardcover import Book
    from heliograph.providers.base import Provider, Match
    from heliograph.state import State

    class Svc(Provider):
        key, label = "storygraph", "Svc"
        def __init__(self, cfg, log):
            super().__init__(cfg, log)
            self.queries = []
            self.calls = []
        def search(self, q):
            self.queries.append(q)
            return results.get(q, [])
        def set_status(self, r, s, b):
            self.calls.append(("status", r, s))
        def set_progress(self, *a):
            pass
        def set_rating(self, *a):
            pass

    cfg = Config(os.path.join(tmp, "c.json"))
    cfg["storygraph"]["enabled"] = True
    cfg["common"]["initial_sync"] = "import_all"
    log = logging.getLogger("t")
    p = Svc(cfg, log)
    class HC:
        lib = {}
        def fetch_library(self):
            return list(self.lib.values())
        def fetch_updated_since(self, ts):
            return list(self.lib.values())
        def fetch_reading(self):
            return []
        def fetch_one(self, ub):
            return self.lib.get(ub)
    hc = HC()
    return Engine(cfg, [p], State(os.path.join(tmp, "s.db")), log, hardcover=hc), p, hc, Book


def test_engine_searches_again_suggests_and_learns():
    import tempfile
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        results = {"Green: The Beginning and the End Ted Dekker": [],              # the first search finds nothing
                   "Green Dekker": [{"id": "G1", "title": "Green", "authors": ["Ted Dekker"]}],
                   "Black Ted Dekker": [{"id": "B9", "title": "Black: The Birth of Evil", "authors": ["Ted Dekker"]},
                                        {"id": "BX", "title": "The Circle Series Boxed Set",
                                         "authors": ["Ted Dekker"]}]}
        eng, p, hc, Book = _engine(tmp, results)
        hc.lib[1] = Book(1, "Green: The Beginning and the End", authors=["Ted Dekker"], status="read")
        hc.lib[2] = Book(2, "Black", authors=["Ted Dekker"], status="read")
        eng.run_once()
        assert p.queries[:2] == ["Green: The Beginning and the End Ted Dekker", "Green Dekker"]
        assert eng.state.link(1, "storygraph")["remote_id"] == "G1"                 # found by the second search
        # "Black: The Birth of Evil": suggested
        st = eng.state.link(2, "storygraph")
        assert not st["remote_id"] and st["link_failed_at"]
        import json
        sug = json.loads(st["suggest"])
        assert sug["id"] == "B9" and sug["confidence"] >= 0.5 and "same title apart from a subtitle" in sug["reasons"]
        from heliograph.web import link_view
        assert link_view(st, p)["suggest"]["id"] == "B9"
        # you use "Find edition…" and pick it: linked, suggestion cleared, and the matcher learns
        res = eng.search_candidates(2, "storygraph")
        assert [r["id"] for r in res][0] == "B9" and res[1]["match"]["blocked"] == "a box set / collection"
        eng.link_candidate(2, "storygraph", cand=res[0]["raw"])
        st = eng.state.link(2, "storygraph")
        assert st["remote_id"] == "B9" and st["suggest"] is None
        assert eng.matching_status()["learned_from"] == 1
        assert eng.reset_matching()["learned_from"] == 0 and eng.matcher.weights == sm.DEFAULT_WEIGHTS
        assert p.matcher is eng.matcher


def test_unlinked_books_are_linked_to_the_entries_on_your_shelves():
    import tempfile
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, p, hc, Book = _engine(tmp, {})
        p.library = lambda: [{"id": "S1", "title": "The Way of Kings (The Stormlight Archive, #1)",
                              "authors": ["Brandon Sanderson"]},
                             {"id": "S2", "title": "Skyward 4-Book Boxed Set", "authors": ["Brandon Sanderson"]},
                             {"id": "S3", "title": "Something", "authors": ["X"], "isbn": "978111"},
                             {"id": "S4", "title": "Already Linked", "authors": ["Y"]}]
        for ub, t, a in ((1, "The Way of Kings", "Brandon Sanderson"), (2, "Skyward", "Brandon Sanderson"),
                         (3, "Another Title Entirely", "Z"), (4, "Not There", "Q")):
            b = Book(ub, t, authors=[a], status="read", isbn13="978111" if ub == 3 else None)
            eng.state.upsert_book(b, 0)
            eng.state.save_link(ub, "storygraph", status="read")              # recorded at the first run, no link
        eng.state.upsert_book(Book(5, "Mine", authors=["Y"]), 0)
        eng.state.save_link(5, "storygraph", remote_id="S4")
        assert eng.link_from_libraries([p]) == {"Svc": 2}
        got = {ub: eng.state.link(ub, "storygraph")["remote_id"] for ub in (1, 2, 3, 4)}
        assert got == {1: "S1", 2: None, 3: "S3", 4: None}            # not the box set for Skyward; ISBN wins; S4 taken
        assert eng.state.link(1, "storygraph")["status"] == "read"   # what was recorded stays


def test_your_shelves_accept_a_subtitle_or_series_tag_when_only_one_entry_fits():
    """Real cases: Goodreads shelved "The Sunlit Man (Cosmere)" and "Planet Funny: How Comedy Ruined Everything", and
    lists "T.J. Klune" for Hardcover's "TJ Klune". Never a second volume, and never when two entries (or two books)
    fit."""
    import tempfile
    from heliograph.matching import author_similarity
    assert (author_similarity(["TJ Klune"], ["T.J. Klune"]) == 1.0
            == author_similarity(["JRR Tolkien"], ["J. R. R. Tolkien"]))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, p, hc, Book = _engine(tmp, {})
        p.library = lambda: [{"id": "G1", "title": "The Sunlit Man (Cosmere)", "authors": ["Brandon Sanderson"]},
                             {"id": "G2", "title": "Planet Funny: How Comedy Ruined Everything",
                              "authors": ["Ken Jennings"]},
                             {"id": "G3", "title": "The House in the Cerulean Sea (Cerulean Chronicles, #1)",
                              "authors": ["T.J. Klune"]},
                             {"id": "G4", "title": "Mistborn: Secret History", "authors": ["Brandon Sanderson"]},
                             {"id": "G5", "title": "Mistborn: The Final Empire", "authors": ["Brandon Sanderson"]},
                             {"id": "G6", "title": "Fullmetal Alchemist, Vol. 3", "authors": ["Hiromu Arakawa"]},
                             {"id": "G7", "title": "Elantris: Tenth Anniversary Edition",
                              "authors": ["Brandon Sanderson"]}]
        books = ((1, "The Sunlit Man", "Brandon Sanderson"), (2, "Planet funny", "Ken Jennings"),
                 (3, "The House in the Cerulean Sea", "TJ Klune"), (4, "Mistborn", "Brandon Sanderson"),
                 (5, "Fullmetal Alchemist, Vol. 2", "Hiromu Arakawa"), (6, "Elantris", "Brandon Sanderson"),
                 (7, "Elantris", "Brandon Sanderson"))
        for ub, title, a in books:
            eng.state.upsert_book(Book(ub, title, authors=[a], status="read"), 0)
            eng.state.save_link(ub, "storygraph", status="read")
        eng.link_from_libraries([p])
        got = {ub: eng.state.link(ub, "storygraph")["remote_id"] for ub, _, _ in books}
        assert got == {1: "G1", 2: "G2", 3: "G3", 4: None, 5: None, 6: None, 7: None}   # two Mistborns fit; another
                                                                                        # volume; two books want G7


def test_a_book_linked_to_an_edition_not_on_your_shelves_moves_to_the_one_that_is():
    """Real case: Link everything searched up "Storm Front" on StoryGraph while "Stormfront" sat on your shelves."""
    import tempfile
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, p, hc, Book = _engine(tmp, {})
        p.library = lambda: [{"id": "S1", "title": "Planet Funny: How Comedy Ruined Everything",
                              "authors": ["Ken Jennings"]},
                             {"id": "S2", "title": "The Deerslayer (Dover Thrift Editions)",
                              "authors": ["James Fenimore Cooper"]},
                             {"id": "S3", "title": "Mine (Series, #1)", "authors": ["Y"]}]
        for ub, title, a, rid, manual in ((1, "Planet funny", "Ken Jennings", "OTHER1", 0),
                                          (2, "The Deerslayer", "James Fenimore Cooper", "PICKED", 1),
                                          (3, "Elsewhere", "Z", "OTHER3", 0), (4, "Mine", "Y", "S3", 0)):
            eng.state.upsert_book(Book(ub, title, authors=[a], status="read"), 0)
            eng.state.save_link(ub, "storygraph", remote_id=rid, manual=manual, remote_pages=99)
        assert eng.link_from_libraries([p]) == {"Svc": 1}
        got = {ub: eng.state.link(ub, "storygraph")["remote_id"] for ub in (1, 2, 3, 4)}
        assert got == {1: "S1", 2: "PICKED", 3: "OTHER3", 4: "S3"}   # yours by hand stays; nothing fits Elsewhere
        assert (eng.state.link(1, "storygraph")["remote_pages"] is None
                and eng.state.link(4, "storygraph")["remote_pages"] == 99)


def test_shelf_linking_borrows_isbns_and_untangles_books_sharing_an_entry():
    """Real cases: Hardcover had no ISBN for "Batman: Dark Victory" (linked on StoryGraph to "Batman: The Long
    Halloween", which that book was linked to as well) or "Tales of the North" (StoryGraph shelves it as "Stories of the
    North"); Goodreads' entries carry the ISBNs."""
    import tempfile
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        eng, p, hc, Book = _engine(tmp, {})
        gr = type(p)(eng.config, p.log)
        gr.key, gr.label = "goodreads", "GR"
        eng.config["goodreads"]["enabled"] = True
        gr.library = lambda: [{"id": "G1", "title": "Batman: The Long Halloween", "authors": ["Jeph Loeb"],
                               "isbn": "9781563894695"},
                              {"id": "G2", "title": "Batman: The Long Halloween - The Sequel: Dark Victory",
                               "authors": ["Jeph Loeb"],
                               "isbn": "1779514832"},
                              {"id": "G3", "title": "Tales of the North", "authors": ["Jack London"],
                               "isbn": "9780785813316"},
                              {"id": "G4", "title": "Mine", "authors": ["Y"]}]
        p.library = lambda: [{"id": "S1", "title": "Batman: The Long Halloween", "authors": ["Jeph Loeb", "Tim Sale"]},
                             {"id": "S2", "title": "Batman The Long Halloween Deluxe Edition The Sequel: Dark Victory",
                              "authors": ["Jeph Loeb", "Tim Sale"], "isbn": "9781779514837"},
                             {"id": "S3", "title": "Stories of the North", "authors": ["Jack London"],
                              "isbn": "9780785813316"},
                             {"id": "S4", "title": "Mine", "authors": ["Y"]}]
        rows = ((1, "Batman: The Long Halloween", "Jeph Loeb", "G1", "S1", 0),
                (2, "Batman: Dark Victory", "Jeph Loeb", "G2", "S1", 0),
                (3, "Tales of the North", "Jack London", "G3", "ELSEWHERE", 0), (4, "Mine", "Y", "G4", "S4", 1),
                (5, "Mine too", "Y", "G4", "S4", 0))
        for ub, title, a, g, sg, manual in rows:
            eng.state.upsert_book(Book(ub, title, authors=[a], status="read"), 0)
            eng.state.save_link(ub, "goodreads", remote_id=g)
            eng.state.save_link(ub, "storygraph", remote_id=sg, manual=manual)
        eng.link_from_libraries([gr, p])
        got = {ub: eng.state.link(ub, "storygraph")["remote_id"] for ub in range(1, 6)}
        assert got == {1: "S1", 2: "S2", 3: "S3", 4: "S4", 5: "S4"}, got     # 4 picked by hand keeps S4; 5 fits nothing
        # Goodreads: 4 and 5 share G4, nothing fits 5
        assert eng.state.link(1, "goodreads")["remote_id"] == "G1"


def test_the_same_title_written_another_way():
    who = ["Ann Author"]
    for ours, theirs in (("Edmund IV, Part II", "Edmund IV Part 2 (Harbour Library)"), ("Cæsura", "Caesura"),
                         ("Nightslayers", "Night Slayers"), ("The Lost Fleet", "The Lost Fleet (Nightboy)")):
        assert ok(ours, who, theirs, who), (ours, theirs)
    for ours, theirs in (("King Edmund II", "King Edmund III"), ("Edmund V", "Edmund VI Part 2"),
                         ("Edmund V", "Edmund IX")):
        assert blocked(ours, who, theirs, who), (ours, theirs)
    for theirs in ("Harbour (No Fear Classics)", "Harbour (Graphic Novel)", "Harbour (Part 1)"):
        assert not ok("Harbour", who, theirs, who), theirs


def test_your_editions_title_and_the_editor_find_it_too():
    from heliograph.hardcover import Book, HardcoverClient
    from heliograph.providers.base import Match, Provider

    class Shop(Provider):
        def __init__(self, shelf):
            self.shelf, self.asked = shelf, []

        def search_book(self, title, authors):
            self.asked.append(title)
            return [dict(id=t, title=t, authors=[a], pages=None) for t, a in self.shelf]

        def search(self, query):
            return []

        def finalize(self, cand):
            return Match(cand["id"], None)
    formal = Book(1, "The Life of King Edmund the Fifth", authors=["Ann Author"], edition_title="Edmund V")
    shop = Shop([("Edmund VI", "Ann Author"), ("Edmund V", "Ann Author")])
    m = shop.find(formal, matcher=sm.Matcher())
    assert m.id == "Edmund V" and "your edition" in m.note
    assert Shop([("Edmund VI", "Ann Author")]).find(formal, matcher=sm.Matcher()) is None
    stories = Book(2, "Odd Stories", authors=["A Writer", "B Writer"], editors=["Ed Itor"])
    assert Shop([("Odd Stories", "Ed Itor")]).find(stories, matcher=sm.Matcher()).id == "Odd Stories"
    assert Shop([("Odd Stories Again", "Ed Itor")]).find(stories, matcher=sm.Matcher()) is None
    assert Shop([("Odd Stories", "Someone Else")]).find(stories, matcher=sm.Matcher()) is None
    king = Book(3, "King Edmund II", authors=["Ann Author"])
    assert Shop([("King Edmund III", "Ann Author"), ("Edmund II", "Ann Author")]).find(king).id == "Edmund II"
    # where they come from: your edition on Hardcover
    hc = HardcoverClient("t")
    hc._q = lambda q, v=None: {"editions": [{
        "id": 9, "title": "Edmund V", "contributions": [{"contribution": "Editor", "author": {"name": "Ed Itor"}}],
        "book": {"contributions": [{"contribution": None, "author": {"name": "Ann Author"}}]}}]}
    b = Book(4, "The Life of King Edmund the Fifth", edition_id=9)
    hc.hydrate(b)
    assert (b.edition_title, b.editors) == ("Edmund V", ["Ed Itor"])


ALL = [test_the_same_title_written_another_way, test_your_editions_title_and_the_editor_find_it_too,
       test_real_cases_from_a_library_cleanup, test_ranking_suggestions_and_reasons,
       test_learning_from_your_choices_is_bounded,
       test_helpers, test_engine_searches_again_suggests_and_learns,
       test_unlinked_books_are_linked_to_the_entries_on_your_shelves,
       test_your_shelves_accept_a_subtitle_or_series_tag_when_only_one_entry_fits,
       test_a_book_linked_to_an_edition_not_on_your_shelves_moves_to_the_one_that_is,
       test_shelf_linking_borrows_isbns_and_untangles_books_sharing_an_entry]

if __name__ == "__main__":
    for t in ALL:
        try:
            t()
        except Exception:
            print("FAILED:", t.__name__)
            raise
    print("smartmatch tests passed")
