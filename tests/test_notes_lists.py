"""Notes and quotes, your other Hardcover lists as shelves and tags, and when you'll finish a book."""
import logging
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph import notes, pace
from heliograph.hardcover import Book
from heliograph.providers import fable, goodreads, pagebound
from heliograph.providers.base import ProviderError
from heliograph.providers.storygraph import StoryGraph
from test_engine import make

LOG = logging.getLogger("t")


# ---- StoryGraph, as its own pages work
class SG:
    """Enough of StoryGraph to hold tags and a journal."""
    def __init__(self):
        self.options, self.on, self.journal, self.posts = [["cosy", "t1"], ["owned twice", "t2"]], ["t1"], [], []
        self.form = True
    def req(self, method, path, data=None, params=None, headers=None):
        body, js = "", None
        if path == "/user_tag_options":
            js = self.options
        elif path == "/book_user_tags":
            js = self.on
        elif path == "/update-book-user-tags":
            self.posts.append(data)
            self.on = []
            for k, v in data:
                if k == "user_tags[]" and v:
                    if v not in [o[1] for o in self.options]:
                        self.options.append([v, f"new{len(self.options)}"])
                        v = self.options[-1][1]
                    self.on.append(v)
        elif path == "/journal":
            body = "<main>" + "".join(f"<div>{n}</div>" for n in self.journal) + "</main>"
        elif path == "/progress-update":
            body = """<form action="/update-progress-with-note"><input name="authenticity_token" value="c">
              <select name="progress_update_date[day]"><option value="1">1</option><option selected value="9">9</option>
              </select><select name="progress_update_date[month]"><option selected value="9">9</option></select>
              <select name="progress_update_date[year]"><option selected value="2020">2020</option></select>
              <input name="progress_number" value="53"><select name="progress_type"><option value="pages" selected>p
              </option><option value="percentage">%</option></select><input name="note" type="hidden">
              <input name="book_id" value="B"></form>""" if self.form else "<p>nothing</p>"
        elif path == "/update-progress-with-note":
            self.posts.append(data)
            self.journal.insert(0, data["note"])
        return NS(status_code=204 if js == [] else 200, text=body, json=lambda: js, sign_in_redirect=False)
    def provider(self):
        p = StoryGraph.__new__(StoryGraph)
        p.log, p._req = LOG, self.req
        p._page = lambda rid: {"csrf": "c"}
        return p


def test_storygraph_tags_keep_the_others():
    s = SG()
    p = s.provider()
    assert p.set_on_list("B", None, True, "Space Opera") is True
    assert s.on == ["t1", "new2"] and ["Space Opera", "new2"] in s.options
    assert p.set_on_list("B", None, True, "space opera") is False and len(s.posts) == 1       # there already
    assert p.set_on_list("B", None, False, "Space Opera") is True and s.on == ["t1"]
    assert p.set_on_list("B", None, False, "Cosy") is True and s.on == []
    s.on = ["unknown"]                                       # a tag it can't name: never risk losing it
    try:
        p.set_on_list("B", None, True, "Space Opera")
        raise AssertionError("should leave the tags alone")
    except ProviderError:
        assert s.on == ["unknown"]


def test_storygraph_notes():
    s = SG()
    p = s.provider()
    assert p.add_note("B", "Loved <this>\nso much", False, "2026-12-05", None) is True
    d = s.posts[0]
    assert d["note"] == "<div>Loved &lt;this&gt;<br>so much</div>" and d["progress_number"] == "53"
    assert d["progress_type"] == "pages" and d["progress_update_date[day]"] == "5"
    assert d["progress_update_date[year]"] == "2026" and d["book_id"] == "B"
    assert p.add_note("B", "Loved <this>\nso much", False, "2026-12-05", None) is False and len(s.posts) == 1
    p.add_note("B", "To be.", True, "2026-12-05", None)
    assert s.posts[1]["note"] == "<blockquote>To be.</blockquote>"
    try:
        p.add_note("B", "Afterthought", False, "2026-12-05", Book(1, "Dune", status="read"))
        raise AssertionError("a finished book might be opened again")
    except ProviderError:
        assert len(s.posts) == 2
    s.form = False
    try:
        p.add_note("B", "Another", False, "2026-12-05", None)
        raise AssertionError("no form, no note")
    except ProviderError:
        pass


def test_goodreads_shelves():
    p = goodreads.Goodreads.__new__(goodreads.Goodreads)
    p._page_cache, shelves, posts = {}, {}, []
    p._on_shelf = lambda shelf, rid: rid in shelves.get(shelf, set())
    def post(url, data, headers):
        posts.append(data)
        (shelves.setdefault(data["name"], set()).discard if data["a"] else shelves.setdefault(
            data["name"], set()).add)(data["book_id"])
    p._post = post
    assert p.set_on_list("7", None, True, "Space Opera & More") is True and shelves == {"space-opera-more": {"7"}}
    assert p.set_on_list("7", None, True, "Space Opera & More") is False and len(posts) == 1
    p.set_on_list("7", None, True, "To Read")                # never the shelf that says where you are with a book
    assert posts[-1]["name"] == "to-read-list"


# ---- the engine's side
def entry(i, text="Hm", event="note", privacy=1, book=10):
    return {"id": i, "event": event, "entry": text, "action_at": "2026-12-05T18:00:00+00:00", "book_id": book,
            "privacy_setting_id": privacy}


def world(tmp):
    hc, p, e = make(tmp)
    hc.user_id, hc.entries, hc.lists = 7, [entry(5, "from before")], []
    def q(query, v=None):
        if query == notes.LATEST:
            return {"reading_journals": [{"id": max(x["id"] for x in hc.entries)}]}
        return {"reading_journals": [x for x in hc.entries if x["id"] > v["after"]]}
    hc._q, hc.lists_with_books = q, lambda: hc.lists
    hc.list_books = lambda slug: (None, {})
    b = Book(1, "Dune", status="reading", book_id=10, pages=10, total_pages=100)
    hc.lib[1] = b
    e.run_once()
    e.state.save_link(1, "goodreads", remote_id="R1")
    p.supports_notes = p.supports_lists = True
    p.got, p.listed, p.broken = [], [], None
    def add_note(rid, text, quote, day, book):
        if p.broken:
            raise p.broken
        p.got.append((rid, text, quote, day))
        return True
    def set_on_list(rid, book, on, name):
        p.listed.append((rid, on, name))
        return True
    p.add_note, p.set_on_list = add_note, set_on_list
    return hc, p, e


def again(e):
    e._notes_at = 0
    notes.sync(e)


def test_notes_only_new_public_and_once():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = world(tmp)
        again(e)
        assert e.state.get("notes_after") is None            # off: nothing is even looked at
        e.config["common"]["sync_notes"] = True
        again(e)
        hc.entries += [entry(6, "Loved it"), entry(7, "secret", privacy=3), entry(8, "friends", privacy=2),
                       entry(9, "To be", event="quote"), entry(10, "  ")]
        again(e)
        again(e)
        assert [(g[1], g[2]) for g in p.got] == [("Loved it", False), ("To be", True)], p.got
        assert e.state.history(1)[0]["kind"] == "note"
        p.broken = ProviderError("site down")
        hc.entries.append(entry(11, "Later"))
        again(e)
        p.broken = None
        again(e)
        again(e)
        assert [g[1] for g in p.got] == ["Loved it", "To be", "Later"]
        # off and on again: what was written in between stays here
        e.config["common"]["sync_notes"] = False
        again(e)
        hc.entries.append(entry(12, "meanwhile"))
        e.config["common"]["sync_notes"] = True
        again(e)
        again(e)
        assert len(p.got) == 3


def test_a_note_that_never_works_is_given_up_on():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = world(tmp)
        e.config["common"]["sync_notes"] = True
        again(e)
        p.broken = ProviderError("no form")
        hc.entries.append(entry(6, "Doomed"))
        again(e)
        with mock.patch.object(notes, "TRY_FOR", -1):
            again(e)
        p.broken = None
        again(e)
        assert not p.got and "not sent" in e.state.history(1)[0]["detail"]


def test_lists_go_out_and_only_ours_come_off():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = world(tmp)
        def run():
            e.sync_owned()
            t = getattr(e, "_owned_thread", None)
            if t:
                t.join(5)
        hc.lists = [{"slug": s, "name": s.title(), "books": {10}} for s in ("owned", "space", "other")]
        run()
        assert not p.listed
        assert [x["slug"] for x in e.other_lists()["lists"]] == ["space", "other"]
        assert [x["on"] for x in e.pick_lists(["space", "nonsense", "owned"])["lists"]] == [True, False]
        run()
        run()
        assert p.listed == [("R1", True, "Space")], p.listed
        hc.lists[1]["books"] = set()
        run()
        assert p.listed[-1] == ("R1", False, "Space") and len(p.listed) == 2


def test_all_lists_and_status_names():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = world(tmp)
        def run():
            e.sync_owned()
            t = getattr(e, "_owned_thread", None)
            if t:
                t.join(5)
        hc.lists = [{"slug": s, "name": n, "books": {10}} for s, n in
                    (("owned", "Owned"), ("space", "Space"), ("paused", "Paused"), ("dnf-2", "Did not finish"))]
        got = e.other_lists()["lists"]
        assert [(x["slug"], x["builtin"]) for x in got] == [("space", None), ("paused", "Paused"),
                                                             ("dnf-2", "Did Not Finish")], got
        # a list named like a status can't be picked, nor sent if it was picked before
        assert [x["on"] for x in e.pick_lists(["space", "paused"])["lists"]] == [True, False, False]
        e.common["lists"] = "space,paused"
        run()
        run()
        assert p.listed == [("R1", True, "Space")], p.listed
        # all of them, and one made later
        r = e.pick_lists([], every=True)
        assert r["all"] and [x["on"] for x in r["lists"]] == [True, False, False]
        hc.lists.append({"slug": "later", "name": "Later", "books": {10}})
        run()
        run()
        assert p.listed[-1] == ("R1", True, "Later") and len(p.listed) == 2, p.listed
        assert not e.pick_lists(["space"])["all"]


class PB:
    """Enough of Pagebound to hold statuses and shelves."""
    def __init__(self, status="interested"):
        self.ub = {"id": "U1", "status": status, "shelves": [], "owned": False}
        self.shelves, self.puts = [{"id": 1, "name": "favorites"}], []
    def req(self, path, method="GET", body=None):
        if path == "/api/v1/shelves" and method == "GET":
            return 200, list(self.shelves)
        if path == "/api/v1/shelves":
            self.shelves.append({"id": len(self.shelves) + 1, "name": body["shelf"]["name"]})
            return 201, self.shelves[-1]
        if path == "/api/v1/user_books/U1" and method == "PUT":
            self.puts.append(body)
            self.ub.update(status=body["status"], shelves=list(body["shelf_ids"]))
            return 200, {}
        raise AssertionError(path)
    def provider(self):
        p = pagebound.Pagebound.__new__(pagebound.Pagebound)
        p.log, p._req = LOG, self.req
        p._user_book = lambda rid: (dict(self.ub), None)
        return p


def test_pagebound_tbr_and_shelves():
    pb = PB()
    p = pb.provider()
    b = Book(1, "Dune", status="want")
    assert p.set_on_list("1:u", b, True, "TBR") and pb.ub["status"] == "tbr"
    assert not p.set_on_list("1:u", b, True, "To Be Read")             # already there
    assert pagebound.STATUS_BY["tbr"] == "want"
    assert p.set_favorite("1:u", b, True) and pb.ub["status"] == "tbr"   # other changes keep it on TBR
    p.set_status("1:u", "want", b)
    assert pb.ub["status"] == "tbr"
    assert p.set_on_list("1:u", b, False, "tbr") and pb.ub["status"] == "interested"
    assert not p.set_on_list("1:u", b, True, "Interested") and not pb.puts[-1]["status"] == "tbr"
    # a finished book stays finished, whatever list it's on
    pb.ub["status"] = "finished"
    assert not p.set_on_list("1:u", b, True, "TBR") and pb.ub["status"] == "finished"
    # any other list: a shelf of that name, made the first time
    assert p.set_on_list("1:u", b, True, "Cosy winter") and pb.ub["status"] == "finished"
    shelf = next(s["id"] for s in pb.shelves if s["name"] == "Cosy winter")
    assert shelf in pb.ub["shelves"] and not p.set_on_list("1:u", b, True, "cosy winter")
    assert p.set_on_list("1:u", b, False, "Cosy winter") and shelf not in pb.ub["shelves"]
    assert len(pb.shelves) == 2


def test_fable_lists():
    lists = [{"id": "S", "type": "system", "system_type": "finished", "name": "Finished"},
             {"id": "C1", "type": "custom", "name": "Book club"}]
    on, made = {"C1": set()}, []
    def req(path, method="GET", body=None):
        if path.startswith("/api/v2/users/U/book_lists?"):
            return 200, {"results": lists, "next": None}
        if path == "/api/v2/users/U/book_lists" and method == "POST":
            made.append(body)
            lists.append({"id": f"C{len(lists)}", "type": "custom", "name": body["name"]})
            on[lists[-1]["id"]] = set()
            return 201, lists[-1]
        m = re.fullmatch(r"/api/v2/users/U/book_lists/(\w+)/books\?limit=50&offset=0", path)
        if m:
            return 200, {"results": [{"book": {"id": b}} for b in on[m.group(1)]]}
        if path == "/api/v2/users/U/book_lists/book":
            for lid in body["book_list_ids"]:
                on[lid].add(body["book_id"])
            for lid in body["exclude_from"]:
                on[lid].discard(body["book_id"])
            return 200, {}
        raise AssertionError(path)
    p = fable.Fable.__new__(fable.Fable)
    p.log, p._req, p._uid = LOG, req, lambda: "U"
    b = Book(1, "Dune")
    assert p.set_on_list("B9", b, True, "book CLUB") and on["C1"] == {"B9"} and not made
    assert not p.set_on_list("B9", b, True, "Book club")
    assert p.set_on_list("B9", b, True, "Space") and made == [{"name": "Space", "privacy": "everyone"}]
    assert p.set_on_list("B9", b, False, "Book club") and on["C1"] == set()
    assert not p.set_on_list("B9", b, False, "Never made") and len(made) == 1


def test_librarything_lists_use_its_collections():
    from heliograph.providers import librarything as lt
    cols = [{"id": 1, "name": "Your library", "checked": True}, {"id": 4, "name": "Wishlist", "checked": False}]
    toggled = []
    p = lt.LibraryThing.__new__(lt.LibraryThing)
    p.log = LOG
    p._user_book = lambda rid: {"id": "77", "book_id": rid}
    def copy_collections(copy_id):
        p._every_collection = cols
        return [c for c in cols if c["checked"]]
    def set_collection(copy_id, cid, add):
        toggled.append((copy_id, cid, add))
        next(c for c in cols if c["id"] == cid)["checked"] = add
    p._copy_collections, p._set_collection = copy_collections, set_collection
    b = Book(1, "Dune")
    assert p.set_on_list("5", b, True, "wishlist") and toggled == [("77", 4, True)]
    assert not p.set_on_list("5", b, True, "Wishlist")
    assert p.set_on_list("5", b, False, "Wishlist") and toggled[-1] == ("77", 4, False)
    try:
        p.set_on_list("5", b, True, "Space")
        raise AssertionError("should ask for the collection to be made first")
    except ProviderError as e:
        assert "make a collection called 'Space'" in str(e)
    assert not p.set_on_list("5", b, False, "Space") and len(toggled) == 2


# ---- pace
def row(day, was, now, read=1, book=10, pages=None, today=date(2026, 12, 11)):
    at = datetime.combine(today - timedelta(days=day), datetime.min.time(), timezone.utc) + timedelta(hours=17)
    m = {"user_book_read_id": read, "progress_was": was, "progress": now}
    if pages:
        m.update(progress_pages_was=pages[0], progress_pages=pages[1])
    return {"book_id": book, "action_at": at.isoformat(), "metadata": m}


def est(*rows, pages=None):
    return pace.estimate(pace.points(list(rows), pages), date(2026, 12, 11))


def test_pace():
    e = est(row(4, 10, 20), row(2, 20, 40), row(0, 40, 60))
    assert e == {"days": 4, "by": "2026-12-15"}, e           # 50% in 5 days, 40% left
    assert est(row(0, 10, 60)) is None                       # one day says nothing
    assert est(row(1, 10, 20), row(0, 20, 30)) is None       # nor do two in a row
    assert est(row(9, 10, 20), row(6, 20, 40)) is None       # put down a while ago
    assert est(row(13, 10, 11), row(0, 11, 12)) is None      # months away: not worth saying
    assert est(row(4, 10, 50), row(0, 50, 20)) == {"days": 40, "by": "2027-01-20"}          # gone back: from there
    e = est(row(5, 0, 90, read=1), row(2, 0, 10, read=2), row(0, 10, 30, read=2))
    assert e["days"] == 7, e                                 # a re-read: the earlier read doesn't count
    e = est(row(2, 8, 8, pages=(48, 50)), row(0, 8, 9, pages=(50, 78)), pages=600)
    assert e["days"] == 53, e                                # pages where whole percents barely move


def test_pace_for_books_is_one_request():
    calls = []
    hc = NS(user_id=7, _q=lambda q, v: calls.append(v) or {"reading_journals": [
        row(4, 10, 20), row(2, 20, 40), row(0, 40, 60), row(0, 1, 2, book=20)]})
    books = [Book(1, "A", book_id=10), Book(2, "B", book_id=20)]
    assert set(pace.for_books(hc, books, date(2026, 12, 11))) == {1} and len(calls) == 1
    assert pace.for_books(hc, []) == {} and len(calls) == 1


if __name__ == "__main__":
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("notes, lists and pace tests passed")
