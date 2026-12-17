"""What should I read next? Three books from your own Want to Read list, shown on Home while you aren't reading
anything: the next one in a series you've been reading, a short one, and the one that has waited longest."""
from datetime import date, timedelta

from .backup import authors_of
from .series import _released, shelves
from .wrapped import _image

QUERY = """query($u: Int!) {
  want: user_books(where: {user_id: {_eq: $u}, status_id: {_eq: 1}}) { id status_id last_read_date date_added
    edition { pages audio_seconds reading_format_id cached_image }
    book { id slug title pages release_date release_year cached_image contributions { contribution author { name } }
      book_series(where: {compilation: {_eq: false}}) { position series { id name } } } }
  been: user_books(where: {user_id: {_eq: $u}, status_id: {_in: [3, 5]}}) { status_id last_read_date
    book { id book_series(where: {compilation: {_eq: false}}) { position series { id } } } } }"""
SHORT = 350                          # pages: a longer one isn't offered as the short one
WAITED = 30                          # days on the list before a book counts as waiting
ROUNDS = 5                           # sets of three to look through
AUDIO = 2


def _entry(ub):
    b, ed = ub.get("book") or {}, ub.get("edition") or {}
    audio = ed.get("reading_format_id") == AUDIO
    return {"id": ub["id"], "title": b.get("title") or "?", "authors": authors_of(b)[:2], "slug": b.get("slug"),
            "pages": (None if audio else ed.get("pages")) or b.get("pages") or None,
            "hours": round(ed["audio_seconds"] / 3600) or 1 if audio and ed.get("audio_seconds") else None,
            "cover": _image(ed.get("cached_image")) or _image(b.get("cached_image")),
            "added": (ub.get("date_added") or "")[:10] or None}


def _out(b, today):
    """Out already? A book Hardcover has no date for counts as out: it's on your list, and most are old ones."""
    return _released(b, today) or not b.get("release_date") and not b.get("release_year")


def rounds(want, been, today=None):
    """[[up to three books, each with why]]: the best three first, then others. No book twice."""
    today = today or date.today()
    want = [ub for ub in want if _out(ub.get("book") or {}, today)]
    mine, following = shelves(been), []
    for ub in want:
        for bs in (ub.get("book") or {}).get("book_series") or []:
            me = mine.get((bs.get("series") or {}).get("id"))
            if me and bs.get("position") is not None and 0 < float(bs["position"]) - max(me["read"]) <= 1:
                following.append((me["last"], -float(bs["position"]), ub, bs))
    following.sort(key=lambda x: x[:2], reverse=True)              # the series you read most recently first
    books = [_entry(ub) for ub in want]
    by_id = {e["id"]: e for e in books}
    old = (today - timedelta(days=WAITED)).isoformat()
    queues = [
        [dict(by_id[ub["id"]], why="series", series=bs["series"].get("name"), position=float(bs["position"]))
         for _, _, ub, bs in following],
        [dict(e, why="short") for e in sorted((e for e in books if e["pages"] and e["pages"] <= SHORT),
                                              key=lambda e: e["pages"])],
        [dict(e, why="waiting") for e in sorted((e for e in books if e["added"] and e["added"] <= old),
                                                key=lambda e: e["added"])]]
    seen, out = set(), []
    for _ in range(ROUNDS):
        three = []
        for q in queues:
            hit = next((e for e in q if e["id"] not in seen), None)
            if hit:
                seen.add(hit["id"])
                three.append(hit)
        if three:
            out.append(three)
    return out
