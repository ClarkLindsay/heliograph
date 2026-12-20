"""Your year (or month) in books: a Wrapped-style summary of the reads you finished in it, from Hardcover."""
import json
from calendar import monthrange
from collections import Counter
from datetime import date, timedelta

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
READS_QUERY = """query($u: Int!, $a: date!, $b: date!) {
  user_book_reads(where: {user_book: {user_id: {_eq: $u}}, finished_at: {_gte: $a, _lte: $b}}, order_by: {finished_at:
  asc}) {
    id started_at finished_at
    edition { pages audio_seconds reading_format_id cached_image }
    user_book { id rating edition { cached_image } book { id slug title pages cached_image cached_tags release_year
    contributions { contribution author { name slug } } } }
  } }"""
AUDIO = 2                              # Hardcover's reading_format_id for audiobooks
SPELLING = {"litrpg": "LitRPG", "gamelit": "GameLit", "ya": "YA", "lgbt": "LGBT", "lgbtq": "LGBTQ", "sci-fi": "Sci-Fi"}


def _day(v):
    try:
        return date.fromisoformat((v or "")[:10])
    except ValueError:
        return None


def _image(img):
    if isinstance(img, str):
        try:
            img = json.loads(img)
        except ValueError:
            return img if img.startswith("https://") else None
    url = (img or {}).get("url") if isinstance(img, dict) else None
    return url if isinstance(url, str) and url.startswith("https://") else None


def _tags(book, kind, top=3, slugs=None):
    """The book's top tags of one kind, tidied. With slugs (a dict): each one's Hardcover address is put in it."""
    tags = book.get("cached_tags") or {}
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = {}
    out = []
    for t in (tags.get(kind) or [])[:top]:
        name = (t.get("tag") or "").strip() if isinstance(t, dict) else ""
        if name and name.lower() not in (x.lower() for x in out):
            out.append(SPELLING.get(name.lower()) or name[:1].upper() + name[1:])
            if slugs is not None and t.get("tagSlug"):
                slugs[out[-1]] = t["tagSlug"]
    return out


def entry(r):
    """One finished read, flattened: what the summary and the page need."""
    ub = r.get("user_book") or {}
    b, ed = ub.get("book") or {}, r.get("edition") or {}
    credited = [c["author"] for c in b.get("contributions") or []
                if (c.get("author") or {}).get("name")
                and (c.get("contribution") or "").strip().lower() in ("", "author")]
    authors = [a["name"] for a in credited]
    genre_slugs = {}
    audio = ed.get("reading_format_id") == AUDIO
    start, fin = _day(r.get("started_at")), _day(r.get("finished_at"))
    return {"title": b.get("title") or "?", "authors": authors[:2], "rating": ub.get("rating"),
            "author_slugs": {a["name"]: a["slug"] for a in credited[:2] if a.get("slug")},
            "finished": fin.isoformat() if fin else None, "started": start.isoformat() if start else None,
            "days": (fin - start).days + 1 if start and fin and start <= fin else None,
            "pages": None if audio else (ed.get("pages") or b.get("pages") or None),
            "seconds": (ed.get("audio_seconds") or None) if audio else None, "audio": audio,
            "year": b.get("release_year"), "book_id": b.get("id"), "slug": b.get("slug"),
            # the cover the Books page shows (your edition on Hardcover), then the read's edition, then the book's
            "cover": _image((ub.get("edition") or {}).get("cached_image")) or _image(ed.get("cached_image"))
            or _image(b.get("cached_image")),
            "genres": _tags(b, "Genre", slugs=genre_slugs), "moods": _tags(b, "Mood"), "genre_slugs": genre_slugs}


def days_of(year, month=None):
    """The first and last day of a year, or of one month of it."""
    return date(year, month or 1, 1), date(year, month or 12, monthrange(year, month or 12)[1])


def before(year, month=None):
    """The year before, as (year, None), or the month before, as (year, month)."""
    if not month:
        return year - 1, None
    return (year, month - 1) if month > 1 else (year - 1, 12)


def key_of(year, month=None):
    return f"{year}-{month:02d}" if month else str(year)


def name_of(year, month=None):
    return f"{MONTHS[month - 1]} {year}" if month else str(year)


def _neg(day):
    """Sorts later days first: "2026-12-01" before "2026-03-02", a missing day last."""
    return tuple(-ord(c) for c in day) if day else (1,)


def summarize(year, reads, month=None, loved=()):
    """The summary of one year (or one month of it) from its finished reads (entry() each), oldest first."""
    reads = [r for r in reads if r["finished"] and r["finished"].startswith(key_of(year, month))]
    reads.sort(key=lambda r: r["finished"])
    out = {"year": year, "month": month, "name": name_of(year, month), "books": len(reads),
           "made": date.today().isoformat()}
    if not reads:
        return out
    pages = sum(r["pages"] or 0 for r in reads)
    seconds = sum(r["seconds"] or 0 for r in reads)
    months = [0] * 12
    for r in reads:
        months[int(r["finished"][5:7]) - 1] += 1
    busiest = max(range(12), key=lambda i: (months[i], -i))
    authors = Counter(r["authors"][0] for r in reads if r["authors"])
    top_author = None
    if authors:
        name, n = authors.most_common(1)[0]
        theirs = {}                        # a tile a book (not twice for a reread), blank without a cover
        for r in reads:
            if r["authors"][:1] == [name]:
                theirs.setdefault(r["title"], r["cover"])
        top_author = {"name": name, "books": n, "covers": list(theirs.values())[:12]}
    genres = Counter(g for r in reads for g in r["genres"])
    moods = Counter(m for r in reads for m in r["moods"])
    rated = [r for r in reads if r["rating"]]
    # favorites: one place a book, ranked by stars, then read more than once this time, then on your Hardcover
    # Favorites list (`loved`, its book ids), then the one finished most recently
    times = Counter(r["book_id"] or r["title"] for r in rated)
    best = {}
    for r in rated:
        k = r["book_id"] or r["title"]
        if k not in best or (r["rating"], r["finished"] or "") > (best[k]["rating"], best[k]["finished"] or ""):
            best[k] = r
    by_rating = sorted(best.values(), key=lambda r: (-r["rating"], -times[r["book_id"] or r["title"]],
                                                     r["book_id"] not in loved, _neg(r["finished"])))
    paged = [r for r in reads if r["pages"]]
    timed = [r for r in reads if r["days"]]
    dated = [r for r in reads if r["year"]]
    distinct = {r["book_id"] or r["title"] for r in reads}
    def slim(r):
        return r and {k: r[k]
                      for k in ("title", "authors", "cover", "rating", "finished", "pages", "days", "year", "audio")}
    out.update({
        "distinct": len(distinct), "rereads": len(reads) - len(distinct),
        "pages": pages, "hours": round(seconds / 3600), "audiobooks": sum(r["audio"] for r in reads),
        "per_month": round(len(reads) / 12, 1),
        "months": months, "busiest": {"month": MONTHS[busiest], "books": months[busiest],
                                       "tied": [MONTHS[i] for i in range(12) if months[i] == months[busiest]]},
        "top_author": top_author, "authors": len(authors),
        "genres": [{"name": g, "books": n} for g, n in genres.most_common(5)],
        "moods": [m for m, _ in moods.most_common(3)],
        "average": round(sum(r["rating"] for r in rated) / len(rated), 2) if rated else None,
        "five_stars": sum(1 for r in rated if r["rating"] >= 5),
        "favorites": [slim(r) for r in by_rating[:5]],
        "longest": slim(max(paged, key=lambda r: r["pages"])) if paged else None,
        "fastest": slim(min(timed, key=lambda r: (r["days"], -(r["pages"] or 0)))) if timed else None,
        "oldest": slim(min(dated, key=lambda r: r["year"])) if dated else None,
        "first": slim(reads[0]), "last": slim(reads[-1]),
        "covers": [r["cover"] for r in reads if r["cover"]],
    })
    return out


def so_far(year, today=None, month=None):
    """{"so_far": True, "through": "2026-12-10"} for the year (or month) still going on, else {"so_far": False}."""
    today = today or date.today()
    start, end = days_of(year, month)
    if start <= today < end:
        return {"so_far": True, "through": today.isoformat()}
    return {"so_far": False}


def compare(year, reads, today=None, month=None):
    """The year (or month) before, to compare with: its books and pages, only up to the same date while this one is
    still going (so one in progress isn't measured against a whole one). None if nothing was finished then."""
    today = today or date.today()
    start, end = days_of(year, month)
    was = before(year, month)
    cut = None
    if start <= today <= end:
        cut = (f"{year - 1}-{today:%m-%d}" if not month else
               min(days_of(*was)[0] + timedelta(days=today.day - 1), days_of(*was)[1]).isoformat())
    prev = [r for r in reads if r["finished"] and r["finished"].startswith(key_of(*was))
            and (cut is None or r["finished"][:10] <= cut)]
    if not prev:
        return None
    return {"year": was[0], "name": MONTHS[was[1] - 1] if month else str(was[0]), "books": len(prev),
            "pages": sum(r["pages"] or 0 for r in prev), "same_date": cut is not None}


def season_year(today=None):
    """The year a summary is offered for: in December the year ending, in January the one just ended."""
    today = today or date.today()
    return today.year if today.month == 12 else today.year - 1 if today.month == 1 else None


# ---- your Hardcover reading goal, and how you're doing against it
GOALS_QUERY = """query($u: Int!) { goals(where: {user_id: {_eq: $u}, archived: {_eq: false}},
    order_by: {end_date: desc}, limit: 10) { id goal metric start_date end_date progress description completed_at } }"""


def _units(n, metric):
    word = {"book": "book", "page": "page", "minute": "minute", "hour": "hour"}.get(metric or "book", metric or "book")
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def pick_goal(goals, today=None):
    """The goal running today, else the latest one (goals come newest first)."""
    today = (today or date.today()).isoformat()
    running = [g for g in goals if (g.get("start_date") or "") <= today <= (g.get("end_date") or "")]
    return (running or goals or [None])[0]


def goal_view(g, today=None):
    """A Hardcover goal with its pace: how far along you'd be by today at an even rate, and what's left to do."""
    today = today or date.today()
    start, end = date.fromisoformat(g["start_date"][:10]), date.fromisoformat(g["end_date"][:10])
    total = max((end - start).days + 1, 1)
    elapsed = min(max((today - start).days + 1, 0), total)
    goal, done, metric = int(g.get("goal") or 0), int(g.get("progress") or 0), g.get("metric") or "book"
    expected = goal * elapsed / total
    days_left = max((end - today).days + 1, 0) if today <= end else 0
    out = {"title": g.get("description") or f"{start.year} reading goal", "goal": goal, "progress": done,
           "metric": metric, "start": start.isoformat(), "end": end.isoformat(), "days_left": days_left,
           "percent": round(done / goal * 100) if goal else 0, "expected": round(expected, 1),
           "ahead": round(done - expected), "reached": bool(goal) and done >= goal}
    if out["reached"]:
        extra = done - goal
        out["pace"] = f"Goal reached: {done:,} of {_units(goal, metric)}" + (f", {extra:,} more than planned"
                                                                              if extra else "")
    elif today > end:
        out["pace"] = f"Ended with {done:,} of {_units(goal, metric)}"
    elif out["ahead"] > 0:
        out["pace"] = f"{_units(out['ahead'], metric)} ahead of pace"
    elif out["ahead"] == 0:
        out["pace"] = "Right on pace"
    else:
        left = goal - done
        if metric == "page":
            rate = f"about {-(-left // max(days_left, 1)):,} pages a day"
        elif days_left <= 31:
            rate = f"{_units(left, metric)} in {days_left} day{'' if days_left == 1 else 's'}"
        else:
            rate = f"about {-(-left // (days_left / 30.44)):g} a month"
        out["pace"] = f"{_units(-out['ahead'], metric)} behind pace: {rate} to finish"
    return out
