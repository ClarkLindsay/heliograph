"""A daily copy of your Hardcover library: every book with all its reads, your ratings, reviews, lists and notes, and
which edition each book is linked to on your services. Hardcover is the source for every other service and has no undo,
so this is what's left when something goes wrong there. Only reads Hardcover. Kept in the user's own folder, never with
any login in it."""
import csv
import gzip
import io
import json
import os
import re
import time
from datetime import date

DAILY, MONTHLY = 14, 12          # copies kept: the last 14 days, then the first of each month for a year
RETRY = 3600                     # a failed backup is tried again after this
LATE = 3 * 86400                 # no good copy for this long: say so
NAME = re.compile(r"^hardcover-(\d{4}-\d{2}-\d{2})\.json\.gz$")
STATUS = {1: "want", 2: "reading", 3: "read", 4: "paused", 5: "dnf"}
SHELF = {"want": "to-read", "reading": "currently-reading", "read": "read", "paused": "paused", "dnf": "did-not-finish"}
BINDING = {1: "Paperback", 2: "Audiobook", 4: "Kindle Edition"}
FIELDS = """id book_id edition_id status_id rating date_added review_raw review_markdown reviewed_at
  review_has_spoilers private_notes privacy_setting_id
  book { id slug title pages release_year contributions { contribution author { name } } }
  edition { id title isbn_10 isbn_13 pages audio_seconds reading_format_id edition_format publisher { name } }
  user_book_reads(order_by: {id: asc}) { id started_at finished_at finished_at_precision edition_id progress
    progress_pages progress_seconds }"""
BOOKS = f"""query($u: Int!, $after: Int!) {{ user_books(where: {{user_id: {{_eq: $u}}, id: {{_gt: $after}}}},
  order_by: {{id: asc}}, limit: 100) {{ {FIELDS} }} }}"""
LISTS = """query { me { lists(order_by: {id: asc}) { id slug name description privacy_setting_id
  list_books(order_by: {id: asc}) { book_id edition_id position date_added } } } }"""
NOTES = """query($u: Int!, $after: bigint!) { reading_journals(where: {user_id: {_eq: $u}, id: {_gt: $after},
  event: {_in: ["note", "quote"]}}, order_by: {id: asc}, limit: 200) {
  id event entry action_at book_id edition_id privacy_setting_id metadata } }"""


def _pages(hc, query, key, size):
    """Every row, by id: a book added or removed meanwhile never shifts the pages."""
    out, after = [], 0
    while True:
        rows = hc._q(query, {"u": hc.user_id, "after": after})[key]
        out += rows
        if len(rows) < size:
            return out
        after = rows[-1]["id"]


def authors_of(book):
    return [c["author"]["name"] for c in (book or {}).get("contributions") or []
            if (c.get("author") or {}).get("name") and (c.get("contribution") or "").strip().lower() in ("", "author")]


def fetch(hc):
    """Everything worth keeping, straight from Hardcover."""
    books = _pages(hc, BOOKS, "user_books", 100)
    me = hc._q(LISTS)["me"]
    me = (me[0] if me else {}) if isinstance(me, list) else me or {}
    return {"books": books, "lists": me.get("lists") or [], "notes": _pages(hc, NOTES, "reading_journals", 200)}


def folder(engine):
    return engine.import_dir.parent / "backups"


def days(engine):
    """The days there's a copy of, newest first."""
    try:
        return sorted((m.group(1) for m in (NAME.match(f.name) for f in folder(engine).iterdir()) if m), reverse=True)
    except OSError:
        return []


def keep(have, today):
    """Which of those days stay: the newest DAILY, and the earliest of each of the last MONTHLY months."""
    have = sorted(have, reverse=True)
    first = {}
    for d in have:
        first[d[:7]] = d                                  # newest to oldest: the month's earliest ends up here
    months = sorted(first, reverse=True)[:MONTHLY]
    return set(have[:DAILY]) | {first[m] for m in months}


def run(engine, today=None):
    """Make today's copy. A library that comes back empty when the last copy had books is never kept: that's Hardcover
    (or the wrong account), not you."""
    today = today or date.today().isoformat()
    data = fetch(engine.hc())
    last = json.loads(engine.state.get("backup") or "{}")
    if not data["books"] and last.get("books"):
        raise ValueError("Hardcover sent an empty library, so the last backup was kept instead")
    links = {}
    for ub, by in engine.state.links_by_book().items():
        for key, link in by.items():
            if link["remote_id"] or link["skip"]:
                links.setdefault(str(ub), {})[key] = {"id": link["remote_id"], "skip": bool(link["skip"])}
    data = {"heliograph_backup": 1, "made": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "account": getattr(engine.hc(), "username", None), **data, "links": links}
    f = folder(engine) / f"hardcover-{today}.json.gz"
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_bytes(gzip.compress(json.dumps(data, ensure_ascii=False).encode()))
    if len(json.loads(gzip.decompress(tmp.read_bytes()))["books"]) != len(data["books"]):
        raise OSError("The backup couldn't be read back")
    os.replace(tmp, f)
    stay = keep(days(engine), today)
    for d in days(engine):
        if d not in stay:
            (f.parent / f"hardcover-{d}.json.gz").unlink(missing_ok=True)
    note = {"at": time.time(), "day": today, "books": len(data["books"]),
            "reads": sum(len(b.get("user_book_reads") or []) for b in data["books"])}
    engine.state.set("backup", json.dumps(note))
    engine.state.set("backup_failed", "")
    engine.log.info("Backup of your Hardcover library: %d books, %d reads", note["books"], note["reads"])
    return status(engine)


def maybe_run(engine):
    """Once a day, after a sync."""
    if not engine.config["common"].get("backup", True):
        return
    last, bad = json.loads(engine.state.get("backup") or "{}"), json.loads(engine.state.get("backup_failed") or "{}")
    if last.get("day") == date.today().isoformat() or time.time() - bad.get("at", 0) < RETRY:
        return
    try:
        run(engine)
    except Exception as e:
        engine.state.set("backup_failed", json.dumps({"at": time.time(), "since": bad.get("since") or time.time(),
                                                      "error": str(e)[:300]}))
        engine.log.warning("Backup of your Hardcover library failed, trying again in an hour: %s", e)


def late(engine):
    """What's wrong, once there has been no good copy for a few days; else None."""
    if not engine.config["common"].get("backup", True):
        return None
    bad = json.loads(engine.state.get("backup_failed") or "{}")
    return bad.get("error") if bad and time.time() - bad.get("since", 0) > LATE else None


def status(engine):
    last, bad = json.loads(engine.state.get("backup") or "{}"), json.loads(engine.state.get("backup_failed") or "{}")
    return {"on": bool(engine.config["common"].get("backup", True)), "last": last or None, "days": days(engine),
            "error": bad.get("error")}


def load(engine, day=None):
    have = days(engine)
    day = day or (have[0] if have else None)
    if not day or day not in have:                        # only a day that's listed ever reaches the disk
        raise KeyError("There's no backup for that day")
    return day, gzip.decompress((folder(engine) / f"hardcover-{day}.json.gz").read_bytes())


def download(engine, fmt, day=None):
    """(bytes, file name, type): everything as JSON, or a CSV in Goodreads' layout that other book apps import."""
    day, raw = load(engine, day)
    if fmt == "csv":
        return to_csv(json.loads(raw)).encode("utf-8-sig"), f"hardcover-{day}.csv", "text/csv; charset=utf-8"
    return raw, f"hardcover-{day}.json", "application/json"


COLUMNS = ("Book Id", "Title", "Author", "Author l-f", "Additional Authors", "ISBN", "ISBN13", "My Rating",
           "Average Rating", "Publisher", "Binding", "Number of Pages", "Year Published", "Original Publication Year",
           "Date Read", "Date Added", "Bookshelves", "Bookshelves with positions", "Exclusive Shelf", "My Review",
           "Spoiler", "Private Notes", "Read Count", "Owned Copies")


def to_csv(data):
    """Goodreads' export layout. It holds one finish date per book and whole stars only: the JSON has everything."""
    on = {}
    for lst in data.get("lists") or []:
        for lb in lst.get("list_books") or []:
            on.setdefault(lb.get("book_id"), []).append(lst.get("slug") or "")
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(COLUMNS)
    for ub in data["books"]:
        b, ed = ub.get("book") or {}, ub.get("edition") or {}
        names, shelf = authors_of(b) or [""], SHELF.get(STATUS.get(ub.get("status_id")), "")
        done = sorted(r["finished_at"][:10] for r in ub.get("user_book_reads") or [] if r.get("finished_at"))
        lists = [s for s in on.get(ub.get("book_id"), []) if s != "owned"]
        last = names[0].rsplit(" ", 1)
        w.writerow([ub["id"], b.get("title") or "", names[0], ", ".join(reversed(last)), ", ".join(names[1:]),
                    f'="{ed.get("isbn_10") or ""}"', f'="{ed.get("isbn_13") or ""}"',
                    int((ub.get("rating") or 0) + 0.5), "", (ed.get("publisher") or {}).get("name") or "",
                    BINDING.get(ed.get("reading_format_id"), ""), ed.get("pages") or b.get("pages") or "", "",
                    b.get("release_year") or "", done[-1].replace("-", "/") if done and shelf == "read" else "",
                    (ub.get("date_added") or "")[:10].replace("-", "/"), ", ".join(lists + [shelf]), "", shelf,
                    (ub.get("review_raw") or "").replace("\r\n", "\n").replace("\n", "<br/>"),
                    "true" if ub.get("review_has_spoilers") else "", ub.get("private_notes") or "", len(done),
                    1 if "owned" in on.get(ub.get("book_id"), []) else 0])
    return out.getvalue()
