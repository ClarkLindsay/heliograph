"""Read dates on the services: a corrected read is changed, another read never replaces one."""
import logging
import os
import sys
import tempfile
from types import SimpleNamespace as NS
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from heliograph.hardcover import Book, book_from_ub
from heliograph.providers import goodreads, pagebound
from heliograph.providers.base import ReadMissing, read_to_date
from heliograph.providers.librarything import LibraryThing
from heliograph.providers.storygraph import StoryGraph
from test_engine import make

LOG = logging.getLogger("t")


def read(i, finished, started=None):
    return {"id": i, "started": started, "finished": finished}


def book(*reads, ub=1, status="read", **kw):
    last = reads[0] if reads else {}
    return Book(ub_id=ub, title="T", authors=["A"], status=status, book_id=ub, finished_on=last.get("finished"),
                started_on=last.get("started"), reads=list(reads), **kw)


def day(s):
    y, m, d = (int(x) for x in s.split("-"))
    return {"year": y, "month": m, "day": d}


def test_hardcover_gives_every_finished_read():
    b = book_from_ub({"id": 1, "status_id": 3, "book": {"title": "T"}, "user_book_reads": [],
                      "last_finished": [{"id": 9, "started_at": "2026-01-02", "finished_at": "2026-02-03"},
                                        {"id": 4, "started_at": None, "finished_at": "2021-05-06"}]})
    assert b.finished_on == "2026-02-03" and [r["id"] for r in b.reads] == [9, 4]
    assert b.reads[1] == {"id": 4, "started": None, "finished": "2021-05-06"}


def test_which_read_gets_the_dates():
    reads = [{"finished": "2021-05-06", "id": 1}]
    def newest(r):
        return r["id"]
    b = book(read(9, "2026-02-03"), read(4, "2021-05-06"))
    assert read_to_date(reads, b, newest) is None                      # the only read there is another one
    assert read_to_date(reads + [{"finished": None, "id": 2}], b, newest)["id"] == 2
    b = book(read(4, "2021-05-08"))
    b.finished_was = "2021-05-06"
    assert read_to_date(reads + [{"finished": "2023-01-01", "id": 2}], b, newest)["id"] == 1      # corrected
    assert read_to_date(reads, book(read(4, "2021-05-06")), newest)["id"] == 1


def test_engine_tells_a_correction_from_another_read():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = make(tmp)
        seen = []
        real = p.set_status
        def set_status(r, s, b):
            seen.append(b.finished_was)
            real(r, s, b)
        p.set_status = set_status
        first = book(read(4, "2021-05-06"))
        def cycle(b):
            hc.lib[1] = b
            seen.clear()
            e.run_once()
            return list(seen)
        assert cycle(first) == []                                        # baseline: recorded only
        assert e.state.link(1, "goodreads")["read_id"] == 4
        e.state.save_link(1, "goodreads", remote_id="R1")
        assert cycle(book(read(4, "2021-05-08"))) == ["2021-05-06"]      # the same read, corrected
        assert cycle(book(read(4, "2021-05-08"))) == []
        assert cycle(book(read(9, "2026-02-03"), read(4, "2021-05-08"))) == [None]          # another read
        assert e.state.link(1, "goodreads")["read_id"] == 9
        # the earlier one corrected at the same time as a new one was added
        assert cycle(book(read(12, "2026-09-09"), read(9, "2026-02-04"), read(4, "2021-05-08"))) == [None]
        # deleted and made again by another app: still a correction
        assert cycle(book(read(13, "2026-09-10"), read(9, "2026-02-04"), read(4, "2021-05-08"))) == ["2026-09-09"]
        # the latest one was removed: the earlier one isn't a correction of it
        assert cycle(book(read(9, "2026-02-04"), read(4, "2021-05-08"))) == [None]


def test_links_from_older_versions_have_no_read_id():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = make(tmp)
        st = {"dates": "|2021-05-06", "read_id": None}
        assert e.finish_sent(book(read(4, "2021-05-08")), st) == "2021-05-06"
        assert e.finish_sent(book(read(9, "2026-01-01"), read(4, "2021-05-06")), st) is None
        assert e.finish_sent(book(read(4, "2021-05-06")), st) is None
        assert e.finish_sent(book(status="reading"), st) is None
        assert e.finish_sent(book(read(4, "2021-05-08")), {"dates": None}) is None


def test_a_missing_read_is_noted_and_not_retried():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        hc, p, e = make(tmp)
        hc.lib[1] = book(read(4, "2021-05-06"))
        e.run_once()
        e.state.save_link(1, "goodreads", remote_id="R1")
        calls = []
        def set_status(r, s, b):
            calls.append(s)
            raise ReadMissing("no second read there")
        p.set_status = set_status
        hc.lib[1] = book(read(9, "2026-02-03"), read(4, "2021-05-06"))
        e.run_once()
        e.run_once()
        link = e.state.link(1, "goodreads")
        assert calls == ["read"] and not link["error"] and link["dates"] == "|2026-02-03", (calls, link)
        assert "no second read there" in e.state.history(1)[0]["detail"]


def test_goodreads_changes_the_corrected_read():
    one = [{"id": "a", "bookId": "k", "state": "COMPLETED", "startedDate": day("2021-04-01"),
            "endedDate": day("2021-05-06")}]
    def run(fin, was=None, started=None):
        return goodreads.prepare_finished_sessions(one, "k", day(fin), 5, started and day(started), was and day(was))[0]
    out = run("2021-05-08", was="2021-05-06")
    assert len(out) == 1 and out[0]["endedDate"] == day("2021-05-08") and out[0]["startedDate"] == day("2021-04-01")
    assert run("2021-05-08", was="2021-05-06", started="2021-04-03")[0]["startedDate"] == day("2021-04-03")
    assert run("2021-03-01", was="2021-05-06")[0]["startedDate"] is None            # never a start after the finish
    out = run("2026-02-03")                                                          # another read: both are there
    assert [s["endedDate"] for s in out] == [day("2021-05-06"), day("2026-02-03")]


def test_librarything_changes_the_corrected_read():
    p = LibraryThing.__new__(LibraryThing)
    saved = []
    p._save_reading_date_rows = lambda b, c, u, rows: saved.append([r["finished"] for r in rows])
    p._reading_date_rows = lambda b, c, u: [{"started": "2021-04-01", "finished": "2021-05-06"}]
    st = {"usernum": 1, "book_id": 2, "id": 3}
    p._finish_read(st, "2021-05-08", "2021-05-06")
    p._finish_read(st, "2026-02-03")
    p._finish_read(st, "2021-05-06")
    assert saved == [["2021-05-08"], ["2021-05-06", "2026-02-03"]], saved


def storygraph(reads):
    p = StoryGraph.__new__(StoryGraph)
    p.log = LOG
    fields = [("authenticity_token", "t")] + [(f"read_instance[{x}]", "") for x in (
        "year", "month", "day", "start_year", "start_month", "start_day")]
    p._reads = lambda rid, paths: [dict(r, fields=fields, action=f"/a/{r['id']}", path=f"/r/{r['id']}") for r in reads
                                   if f"/r/{r['id']}" in paths]
    p._page = lambda rid: {"read_edits": [f"/r/{r['id']}" for r in reads], "status": "read", "csrf": "t"}
    def req(method, url, data, **kw):
        d = dict(data)
        r = next(x for x in reads if url == f"/a/{x['id']}")
        r["finished"] = "-".join(d[f"read_instance[{x}]"].zfill(2) for x in ("year", "month", "day"))
        return NS(status_code=200, sign_in_redirect=False)
    p._req = req
    return p


def test_storygraph_never_overwrites_another_read():
    reads = [{"id": 1, "started": None, "finished": "2021-05-06"}]
    p = storygraph(reads)
    b = book(read(9, "2026-02-03"), read(4, "2021-05-06"))
    try:
        p.set_status("x", "read", b)
        raise AssertionError("should say there's no read for it")
    except ReadMissing:
        pass
    assert reads[0]["finished"] == "2021-05-06"
    b = book(read(4, "2021-05-08"))
    b.finished_was = "2021-05-06"
    p.set_status("x", "read", b)
    assert reads[0]["finished"] == "2021-05-08"
    reads.append({"id": 2, "started": None, "finished": "2026-03-01"})            # the read StoryGraph made itself
    p.set_status("x", "read", book(read(9, "2026-02-03"), read(4, "2021-05-08")))
    assert [r["finished"] for r in reads] == ["2021-05-08", "2026-02-03"]


def test_pagebound_never_overwrites_another_read():
    p = pagebound.Pagebound.__new__(pagebound.Pagebound)
    sent = []
    there = {"id": 1, "finished_reading_at_date": "5/6/2021", "started_reading_at_date": None}
    p._user_book = lambda rid: ({"reads": [there]}, None)
    goal = []
    p._req = lambda path, method, body: (goal.append(body) if "yearly_goal" in path
                                         else sent.append((path, body["finished_reading_at"]))) or (200, {})
    try:
        p._set_read_dates("1", book(read(9, "2026-02-03"), read(4, "2021-05-06")))
        raise AssertionError("should say there's no read for it")
    except ReadMissing:
        pass
    assert not sent
    b = book(read(4, "2021-05-08"))
    b.finished_was = "2021-05-06"
    p._set_read_dates("1", b)
    assert len(sent) == 1 and sent[0][0].endswith("/1"), sent
    assert goal == [{"book_id": 1, "year": 2021}]                    # and counted toward 2021's goal


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("REREAD TESTS OK")
