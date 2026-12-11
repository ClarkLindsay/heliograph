"""When you'll finish the books you're reading, at your pace: worked out from the progress Hardcover's journal has for
the last two weeks (the idea is Readync's). It says nothing unless there's enough to go on."""
import math
from datetime import date, datetime, timedelta

WINDOW = 14                      # days of progress that count
QUERY = """query($u: Int!, $b: [Int!], $since: timestamptz!) { reading_journals(where: {user_id: {_eq: $u},
  book_id: {_in: $b}, event: {_eq: "progress_updated"}, action_at: {_gte: $since}}, order_by: {action_at: asc},
  limit: 1000) { book_id action_at metadata } }"""


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def points(rows, pages):
    """One book's journal rows as [(day, percent before, percent after)], oldest first, for the read in progress only.
    Pages are finer than Hardcover's whole percents, so they're used where the book's length is known."""
    read = next((m.get("user_book_read_id") for m in (r.get("metadata") or {} for r in reversed(rows))), None)
    out = []
    for r in rows:
        m = r.get("metadata") or {}
        if m.get("user_book_read_id") != read:
            continue
        a, b = _num(m.get("progress_pages_was")), _num(m.get("progress_pages"))
        if pages and a is not None and b is not None and b <= pages:
            a, b = a * 100 / pages, b * 100 / pages
        else:
            a, b = _num(m.get("progress_was")), _num(m.get("progress"))
        try:                                              # the day where you are, not in UTC
            day = datetime.fromisoformat(str(r["action_at"]).replace("Z", "+00:00")).astimezone().date()
        except ValueError:
            continue
        if b is not None:
            out.append((day, a or 0, b))
    return out


def estimate(pts, today=None):
    """{"days", "by"} or None: None unless you've read on at least two days over at least three, lately, and the answer
    is within two months."""
    today = today or date.today()
    pts = [p for p in pts if (today - p[0]).days < WINDOW]
    if len({p[0] for p in pts}) < 2:
        return None
    span, left = (today - pts[0][0]).days + 1, 100 - pts[-1][2]
    done = pts[-1][2] - pts[0][1]
    if span < 3 or (today - pts[-1][0]).days > 4 or done < 2 or left <= 0:
        return None
    days = math.ceil(left / (done / span))
    return {"days": days, "by": (today + timedelta(days=days)).isoformat()} if days <= 60 else None


def for_books(hc, books, today=None):
    """{user_book id: estimate} for the books you're reading; one request."""
    books = [b for b in books if b.book_id]
    if not books:
        return {}
    since = (datetime.now().astimezone() - timedelta(days=WINDOW)).isoformat()
    rows = hc._q(QUERY, {"u": hc.user_id, "b": [b.book_id for b in books], "since": since})["reading_journals"]
    out = {}
    for b in books:
        mine = [r for r in rows if r["book_id"] == b.book_id]
        est = estimate(points(mine, None if b.audio else b.total_pages), today)
        if est:
            out[b.ub_id] = est
    return out
