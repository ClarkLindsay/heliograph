"""Putting things back from a backup (backup.py): what has gone or changed on Hardcover since a day there's a copy of,
and writing the ones you pick back. Each book is read again right before it's written, so something that changed after
you looked is left alone. Nothing on Hardcover is ever deleted."""
import hashlib
import json
import threading
import time

from . import backup
from .hardcover import HardcoverDailyLimit

ONE = f"""query($u: Int!, $i: Int!, $b: Int!) {{ user_books(where: {{user_id: {{_eq: $u}},
  _or: [{{id: {{_eq: $i}}}}, {{book_id: {{_eq: $b}}}}]}}) {{ {backup.FIELDS} }} }}"""
FAR = {"want": 0, "reading": 1, "paused": 1, "dnf": 2, "read": 2}        # how far along a shelf is
READ_FIELDS = ("started_at", "finished_at", "finished_at_precision", "edition_id", "progress_pages",
               "progress_seconds")
SHOWN = 400                                     # characters of a review or note shown in the list
KINDS = ("book", "status", "rating", "dates", "review", "notes")         # in the order they're listed


def _dates(r):
    return [(r.get(k) or "")[:10] or None for k in ("started_at", "finished_at")]


def _review(ub):
    return (ub.get("review_markdown") or ub.get("review_raw") or "").strip()


def _same_text(a, b):
    return "".join(a.split()) == "".join(b.split())


def find_now(old, books):
    """The book as it is now: the same library entry, else one for the same book (removed and added again)."""
    return (next((b for b in books if b["id"] == old["id"]), None)
            or next((b for b in books if b.get("book_id") == old.get("book_id")), None))


def differences(old, now):
    """What one book had then that it hasn't now: [{kind, lost, was, now, read_id}]. `lost`: it's gone, rather than
    replaced by something else. Moving on (started, finished, rated since) isn't a difference to put back."""
    reads = old.get("user_book_reads") or []
    if not now:
        done = [_dates(r) for r in reads if any(_dates(r))]
        return [{"kind": "book", "lost": True, "now": None,
                 "was": {"status": backup.STATUS.get(old.get("status_id")), "rating": old.get("rating"), "reads": done,
                         "review": bool(_review(old)), "notes": bool(old.get("private_notes"))}}]
    out, have = [], now.get("user_book_reads") or []
    by_id = {r["id"]: r for r in have}
    was, cur = (backup.STATUS.get(b.get("status_id")) for b in (old, now))
    again = any(r["id"] not in {x["id"] for x in reads} for r in have)         # a new read since: reading it again
    if was and cur and FAR[cur] < FAR[was] and not (cur == "reading" and again):
        out.append({"kind": "status", "lost": cur == "want", "was": was, "now": cur})
    if old.get("rating") and old["rating"] != now.get("rating"):
        out.append({"kind": "rating", "lost": not now.get("rating"), "was": old["rating"], "now": now.get("rating")})
    for r in reads:
        s, f = _dates(r)
        if not s and not f:
            continue
        x = by_id.get(r["id"])
        if not x:
            others = [_dates(o) for o in have]
            if [s, f] not in others and not (not f and s in [o[0] for o in others]):
                out.append({"kind": "dates", "lost": True, "was": [s, f], "now": None, "read_id": r["id"]})
            continue
        a, b = _dates(x)
        want = [s or a, f or b]
        if want != [a, b]:
            out.append({"kind": "dates", "lost": bool(s and not a or f and not b), "was": want, "now": [a, b],
                        "read_id": r["id"]})
    for kind, a, b in (("review", _review(old), _review(now)),
                       ("notes", (old.get("private_notes") or "").strip(), (now.get("private_notes") or "").strip())):
        if a and not _same_text(a, b):
            out.append({"kind": kind, "lost": not b, "was": a, "now": b or None})
    return out


def compare(then, books):
    """Every difference between a backup's books and the library now, each with a key that only fits these values."""
    by_id, by_book, out = {b["id"]: b for b in books}, {b.get("book_id"): b for b in books}, []
    for old in then:
        now, b = by_id.get(old["id"]) or by_book.get(old.get("book_id")), old.get("book") or {}
        for d in differences(old, now):
            mark = hashlib.sha256(json.dumps([d["was"], d["now"]]).encode()).hexdigest()[:12]
            out.append(dict(d, key=f"{old['id']}|{d['kind']}|{d.get('read_id', '')}|{mark}", id=old["id"],
                            title=b.get("title") or "?", authors=", ".join(backup.authors_of(b)[:2]),
                            slug=b.get("slug") or str(old.get("book_id")), result=""))
    return out


def _read_fields(r, **over):
    """A read as Hardcover takes it: an update replaces the whole record, so everything it has is sent."""
    return {k: v for k, v in dict({k: r.get(k) for k in READ_FIELDS}, **over).items()
            if v is not None or k in ("started_at", "finished_at")}


def put_back(hc, old, picked, now):
    """Write the picked differences of one book back. -> (its user_book id, anything to tell you, or None)."""
    kinds, want = {d["kind"] for d in picked}, old.get("user_book_reads") or []
    before = {r["id"]: r for r in (now or {}).get("user_book_reads") or []}
    fields = {}
    if kinds & {"book", "status"} and old.get("status_id"):
        fields["status_id"] = old["status_id"]
    if kinds & {"book", "rating"} and old.get("rating"):
        fields["rating"] = old["rating"]
    if kinds & {"book", "review"} and _review(old):
        fields.update(review_markdown=_review(old), review_has_spoilers=bool(old.get("review_has_spoilers")))
        if old.get("reviewed_at"):
            fields["reviewed_at"] = old["reviewed_at"][:10]
    if kinds & {"book", "notes"} and old.get("private_notes"):
        fields["private_notes"] = old["private_notes"]
    if "book" in kinds:
        fields.update({k: old[k] for k in ("book_id", "edition_id", "privacy_setting_id") if old.get(k)})
        if old.get("date_added"):
            fields["date_added"] = old["date_added"][:10]
        ub_id = hc.add_book(fields)
    else:
        ub_id, gone = now["id"], {d["read_id"] for d in picked if d["kind"] == "dates" and d["now"] is None}
        want = [r for r in want if r["id"] in gone]
        if fields:
            hc.update_book(ub_id, fields)
    extra = []
    if "status_id" in fields:             # Hardcover can add or close a read of its own when a book changes shelf
        after = hc._q(ONE, {"u": hc.user_id, "i": int(ub_id), "b": int(old["book_id"])})["user_books"]
        after = next((b for b in after if b["id"] == ub_id), {}).get("user_book_reads") or []
        extra = [r for r in after if r["id"] not in before]
        for r in after:
            if r["id"] in before and _dates(r) != _dates(before[r["id"]]):
                hc.save_read(ub_id, r["id"], _read_fields(before[r["id"]]))
    for d in picked:
        if d["kind"] == "dates" and d["now"] is not None:
            hc.save_read(ub_id, d["read_id"],
                         _read_fields(before[d["read_id"]], started_at=d["was"][0], finished_at=d["was"][1]))
    want = [r for r in want if any(_dates(r)) or r.get("progress_pages") or r.get("progress_seconds")]
    for r in sorted(want, key=lambda r: r["id"]):                  # in the order they were made
        hc.save_read(ub_id, extra.pop(0)["id"] if extra else None, _read_fields(r))
    if extra:
        when = " to ".join(x for x in _dates(extra[0]) if x)
        return ub_id, f"Hardcover added a read of its own{f' ({when})' if when else ''}: remove it there if it's wrong"
    return ub_id, None


# ---- the job behind Tools -> Backup
def _start(engine, job, target, *args):
    engine.restore_job = job
    threading.Thread(target=target, args=args, daemon=True, name="restore").start()
    return job


def look(engine, day=None):
    """Compare a day's copy with Hardcover now, in the background."""
    if engine.restore_job.get("running"):
        raise ValueError("Already working on it")
    day, raw = backup.load(engine, day)
    return _start(engine, {"running": True, "phase": "look", "day": day, "items": [], "done": 0, "total": 0,
                           "started": time.time(), "message": "Reading your Hardcover library…"}, _look, engine, raw)


def _look(engine, raw):
    job = engine.restore_job
    try:
        then = json.loads(raw)["books"]
        books = backup._pages(engine.hc(), backup.BOOKS, "user_books", 100)
        if then and not books:
            raise ValueError("Hardcover sent an empty library, so there's nothing to compare with. Try again later")
        ids, book_ids = {b["id"] for b in then}, {b.get("book_id") for b in then}
        items = compare(then, books)
        job.update(items=sorted(items, key=lambda i: (not i["lost"], i["title"].lower(), KINDS.index(i["kind"]))),
                   added=sum(1 for b in books if b["id"] not in ids and b.get("book_id") not in book_ids),
                   message="")
    except Exception as e:
        engine.log.error("Comparing with the backup of %s failed: %s", job["day"], e)
        job["message"] = f"Failed: {e}"
    finally:
        job["running"] = False


def start(engine, keys):
    """Put the picked differences back on Hardcover, in the background."""
    job = engine.restore_job
    if job.get("running"):
        raise ValueError("Already working on it")
    if engine.dry:
        raise ValueError("This is a dry run: nothing is written")
    keys = set(keys)
    todo = [i for i in job.get("items") or [] if i["key"] in keys and not i["result"].startswith("✓")]
    if not todo:
        raise ValueError("Pick at least one thing to put back")
    data = json.loads(backup.load(engine, job["day"])[1])
    job.update(running=True, phase="write", done=0, total=len(todo), message="Putting it back on Hardcover…")
    return _start(engine, job, _write, engine, data, todo)


def _write(engine, data, todo):
    job, ok, by_book = engine.restore_job, 0, {}
    then = {b["id"]: b for b in data["books"]}
    for i in todo:
        by_book.setdefault(i["id"], []).append(i)
    try:
        hc = engine.hc()
        for old_id, items in by_book.items():
            old = then[old_id]
            try:
                now = find_now(old, hc._q(ONE, {"u": hc.user_id, "i": int(old_id), "b": int(old["book_id"])})
                               ["user_books"])
                still = {d["key"]: d for d in compare([old], [now] if now else [])}
                picked = [still[i["key"]] for i in items if i["key"] in still]
                for i in items:
                    if i["key"] not in still:
                        i["result"] = "Not changed: Hardcover has something else there now. Look again."
                if picked:
                    ub_id, note = put_back(hc, old, picked, now)
                    done = [i for i in items if i["key"] in still]
                    for i in done:
                        i["result"] = "✓ Put back" + (f". {note}" if note else "")
                    ok += len(done)
                    engine.log.info("Hardcover: put back from the backup of %s: '%s' (%s)", job["day"],
                                    items[0]["title"], ", ".join(sorted({i["kind"] for i in done})))
                    _keep_links(engine, data.get("links") or {}, old_id, ub_id)
                    b = hc.fetch_one(ub_id)
                    if b:
                        engine.state.upsert_book(b, time.time())
            except HardcoverDailyLimit:                  # none of the rest would get through either
                raise
            except Exception as e:
                for i in items:
                    i["result"] = i["result"] or f"Failed: {str(e)[:200]}"
            job["done"] += len(items)
        bad = len(todo) - ok
        job["message"] = f"{ok} put back on Hardcover" + (f", {bad} not" if bad else "") + (
            ". Your services follow with the next sync." if ok else "")
    except Exception as e:
        engine.log.error("Putting things back from the backup failed: %s", e)
        job["message"] = f"Failed: {e}"
    finally:
        job["running"] = False
        if ok:
            engine.wake.set()


def _keep_links(engine, links, old_id, ub_id):
    """A book that was added again is linked to the same editions on your services as before."""
    for key, was in (links.get(str(old_id)) or {}).items():
        if not engine.state.link(ub_id, key)["remote_id"] and engine.provider(key):
            engine.state.save_link(ub_id, key, remote_id=was.get("id"), skip=int(bool(was.get("skip"))))


def view(engine):
    """The job as the page shows it: long texts cut short."""
    def cut(v):
        return v[:SHOWN] + "…" if isinstance(v, str) and len(v) > SHOWN else v
    job = engine.restore_job
    return dict(job, items=[dict(i, was=cut(i["was"]), now=cut(i["now"])) for i in job.get("items") or []])
