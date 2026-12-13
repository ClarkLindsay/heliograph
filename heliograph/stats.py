"""Reading statistics for any stretch of time: the last 30 days, a year, or everything Hardcover has.

The idea of a statistics screen you can narrow to a period comes from CaptainCamin's HardcoverSync.koplugin
(https://github.com/CaptainCamin/HardcoverSync.koplugin), a KOReader plugin for Hardcover, whose Stats screen has a
month filter. Heliograph borrows only the idea: none of its code, and nothing talks to the plugin.

Counted from your finished reads on Hardcover (wrapped.entry() each), by the day you finished them. A reread counts
again, as on Hardcover. Pages are your editions' page counts; audiobooks count in hours instead.
"""
from collections import Counter
from datetime import date, timedelta

RANGES = ("30d", "12m", "year", "last-year", "all")
EARLIEST = date(1900, 1, 1)
MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def span(name, today=None):
    """(start, end, label) for a named range, end being today for ranges that run up to now."""
    today = today or date.today()
    if name == "30d":
        return today - timedelta(days=29), today, "Last 30 days"
    if name == "12m":
        y, m = (today.year, today.month - 11) if today.month == 12 else (today.year - 1, today.month + 1)
        return date(y, m, 1), today, "Last 12 months"              # this month and the 11 before it
    if name == "year":
        return date(today.year, 1, 1), today, f"{today.year} so far"
    if name == "last-year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), str(today.year - 1)
    if name == "all":
        return EARLIEST, today, "All time"
    raise ValueError(f"Unknown range {name!r}: use one of {', '.join(RANGES)}")


def _buckets(start, end, reads):
    """Books finished per period: months for up to two years, years beyond that. [{label, key, books, pages}]."""
    first = min((r["finished"] for r in reads), default=None)
    if start == EARLIEST and first:               # "all time" starts at your first finished read
        start = date.fromisoformat(first[:7] + "-01")
    by_year = (end.year - start.year) * 12 + end.month - start.month >= 24
    out, keys = [], {}
    if by_year:
        for y in range(start.year, end.year + 1):
            keys[str(y)] = len(out)
            out.append({"label": str(y), "key": str(y), "books": 0, "pages": 0})
    else:
        y, m = start.year, start.month
        while (y, m) <= (end.year, end.month):
            key = f"{y}-{m:02d}"
            keys[key] = len(out)
            label = MONTH_ABBR[m - 1] + (f" {y % 100:02d}" if start.year != end.year else "")
            out.append({"label": label, "key": key, "books": 0, "pages": 0})
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    for r in reads:
        i = keys.get(r["finished"][:4] if by_year else r["finished"][:7])
        if i is not None:
            out[i]["books"] += 1
            out[i]["pages"] += r["pages"] or 0
    return {"by": "year" if by_year else "month", "periods": out}


def stats(reads, start, end, label=""):
    """The numbers for finished reads between start and end (dates, both included)."""
    a, b = start.isoformat(), end.isoformat()
    reads = sorted((r for r in reads if r.get("finished") and a <= r["finished"][:10] <= b),
                   key=lambda r: r["finished"])
    out = {"label": label, "start": None if start == EARLIEST else a, "end": b, "books": len(reads)}
    if not reads:
        return out
    rated = [r["rating"] for r in reads if r["rating"]]
    halves = Counter(round(x * 2) / 2 for x in rated)
    timed = [r["days"] for r in reads if r["days"]]
    authors = Counter(r["authors"][0] for r in reads if r["authors"])
    slugs = {n: s for r in reads for n, s in (r.get("author_slugs") or {}).items()}   # for links to Hardcover
    gslugs = {n: s for r in reads for n, s in (r.get("genre_slugs") or {}).items()}
    genres = Counter(g for r in reads for g in r["genres"])
    distinct = {r["book_id"] or r["title"] for r in reads}
    since = date.fromisoformat(reads[0]["finished"][:10]) if start == EARLIEST else start
    days = (end - since).days + 1
    pages = sum(r["pages"] or 0 for r in reads)
    out.update({
        "distinct": len(distinct), "rereads": len(reads) - len(distinct),
        "pages": pages, "pages_a_day": round(pages / days, 1) if days > 0 else None,
        "hours": round(sum(r["seconds"] or 0 for r in reads) / 3600),
        "audiobooks": sum(1 for r in reads if r["audio"]),
        "average": round(sum(rated) / len(rated), 2) if rated else None, "rated": len(rated),
        "ratings": [{"stars": s / 2, "books": halves.get(s / 2, 0)} for s in range(1, 11)],
        "median_days": sorted(timed)[len(timed) // 2] if timed else None,
        "authors": [{"name": n, "books": k, "slug": slugs.get(n)} for n, k in authors.most_common(5)],
        "author_count": len(authors),
        "genres": [{"name": g, "books": k, "slug": gslugs.get(g)} for g, k in genres.most_common(5)],
        "last": {k: reads[-1][k] for k in ("title", "authors", "finished", "cover")},
    })
    out.update(_buckets(start, end, reads))
    return out
