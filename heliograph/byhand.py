"""What to change on StoryGraph yourself while Heliograph doesn't sync to it: the differences between Hardcover and what
StoryGraph last got. Nothing here contacts StoryGraph. Ticking a book off records it as sent, so it leaves the list and
isn't sent again if syncing is turned back on."""
import hashlib
import json
import time

from .providers.base import mapped_page

KEY = "storygraph"
KEEP = 300                                               # seconds one reading of the Hardcover library is used
WORDS = {"want": "To Read", "reading": "Currently Reading", "read": "Read", "paused": "Paused", "dnf": "Did Not Finish"}


def on(engine):
    c = engine.config[KEY]
    return bool(c.get("by_hand") and not c.get("enabled"))


def _library(engine):
    """Your Hardcover library with reviews and dates, which the local copy doesn't hold. Read again after each sync."""
    kept, end = getattr(engine, "_by_hand", None), engine.status.get("last_end")
    if not kept or kept[1] != end or time.time() - kept[0] > KEEP:
        kept = engine._by_hand = (time.time(), end, {b.ub_id: b for b in engine.hc().fetch_library()})
    return kept[2]


def _json(engine, key):
    try:
        return set(json.loads(engine.state.get(key) or "[]"))
    except (TypeError, ValueError):
        return set()


def _changes(engine, p, b, st, owned, marked):
    """([what to do, in words], the fields that record it as done)"""
    c, todo, rec = engine.common, [], {}
    status = st["status"] != b.status
    if status:
        todo.append(f"Set to {WORDS.get(b.status, b.status)}")
        rec["status"] = b.status
    pos = b.position
    if b.status == "reading" and pos and (pos != st["pages"] or not engine._same_unit(b, st)):
        page = mapped_page(b, st["remote_pages"])
        of = st["remote_pages"] or b.total_pages
        todo.append(f"Progress: {b.percent}%" if b.timed or page is None else
                    f"Progress: page {page}" + (f" of {of}" if of else ""))
        rec.update(pages=pos, unit=engine.unit(b), held=None)
    dates = engine.dates_sig(b)
    if dates and (status or (st["dates"] and st["dates"] != dates)):
        start, _, end = dates.partition("|")
        todo += [f"Started: {start}"] if start else []
        todo += [f"Finished: {end}"] if end else []
        rec.update(dates=dates, read_id=engine.read_id(b))
    if c["sync_ratings"] and b.status == "read" and b.rating and b.rating != st["rating"]:
        todo.append(f"Rating: {b.rating:g} stars")
        rec["rating"] = b.rating
    elif c["sync_ratings"] and not b.rating and st["rating"]:
        todo.append("Take your rating off")
        rec["rating"] = None
    sig = engine.review_sig(b) if c.get("sync_reviews") else None
    if sig and st["review"] not in (sig, "kept:" + sig):
        todo.append("Review" + (" (mark it as having spoilers)" if b.review_spoilers else ""))
        rec["review"] = sig
    mark = f"{KEY}|{st['remote_id']}" if st["remote_id"] else None
    if c.get("sync_owned", True) and b.book_id in owned and mark and mark not in marked:
        todo.append("Mark as owned")
        rec["owned"] = True
    return todo, rec


def _todo(engine):
    p, links = engine.provider(KEY), dict(engine.state.links_for_service(KEY))
    owned, marked = _json(engine, "hc_owned"), _json(engine, "owned_marked")
    out = []
    for b in _library(engine).values():
        st = links.get(b.ub_id) or dict(engine.state.DEFAULT)
        if not b.status or st["skip"] or not engine._allowed(p, b.status):
            continue
        todo, rec = _changes(engine, p, b, st, owned, marked)
        if todo:
            sig = hashlib.sha1(json.dumps([todo, rec], sort_keys=True).encode()).hexdigest()[:16]
            out.append((b, st, todo, rec, sig))
    return sorted(out, key=lambda x: x[0].updated_at or "", reverse=True)


def view(engine, limit=20):
    if not on(engine):
        return {"on": False, "books": [], "total": 0}
    p, rows = engine.provider(KEY), _todo(engine)
    covers = {b.ub_id: b.cover for b in engine.state.books()}
    return {"on": True, "total": len(rows), "books": [{
        "id": b.ub_id, "title": b.title, "authors": b.authors, "cover": covers.get(b.ub_id) or None, "todo": todo,
        "sig": sig, "review": b.review if "review" in rec else None,
        "url": p.book_url(st["remote_id"]) if st["remote_id"] else None} for b, st, todo, rec, sig in rows[:limit]]}


def done(engine, ub_id, sig):
    """You made these changes on StoryGraph. Only what you were shown is recorded: anything newer stays on the list."""
    if not on(engine):
        raise ValueError("The StoryGraph list is off")
    row = next((r for r in _todo(engine) if r[0].ub_id == int(ub_id)), None)
    if row and row[4] != sig:
        raise ValueError("This book has changed on Hardcover since: look at it again, then tick it off")
    if row and not engine.dry:
        b, st, todo, rec, _ = row
        if rec.pop("owned", None):
            engine._owned_mark(f"{KEY}|{st['remote_id']}", False)
        now = time.time()
        engine.state.save_link(b.ub_id, KEY, pushed_at=now, error=None, error_at=0, **rec)
        engine.state.add_history(b.ub_id, KEY, "byhand", "done by you: " + ", ".join(todo), now)
    return view(engine)
