"""Next in your series: for each series you've finished a book of, the next book that isn't on any of your shelves.

"Next" is the first whole-numbered position after the furthest one you've finished (#2.5 novellas are skipped) that
you don't have, so reading book 6 of a series you finished 1-5 of suggests book 7. Hardcover lists translations and
special editions at the same position, so the book with the most readers there stands for it. A series you marked a
book of Did Not Finish is left alone, and so is one you hide. Books not out yet are listed apart, as coming.
"""
from datetime import date

from .wrapped import _image

MINE_QUERY = """query($u: Int!) { user_books(where: {user_id: {_eq: $u}}) { status_id last_read_date
  book { id book_series(where: {compilation: {_eq: false}}) { position series { id } } } } }"""

SERIES_QUERY = """query($ids: [Int!]) { series(where: {id: {_in: $ids}}) { id name slug
  book_series(where: {compilation: {_eq: false}, position: {_is_null: false}}, order_by: {position: asc}) {
    position book { id title slug release_date release_year users_count cached_image
      contributions { contribution author { name } } } } } }"""

READ, DNF = 3, 5
ON_SHELF = {1, 2, 3, 4}                      # want, reading, read, paused


def _whole(pos):
    return pos is not None and float(pos) == int(float(pos))


def shelves(mine):
    """{series id: {"read": [positions finished], "have": {positions on a shelf}, "dnf": bool, "last": last read}}"""
    out = {}
    for ub in mine:
        for bs in (ub.get("book") or {}).get("book_series") or []:
            if bs.get("position") is None or not bs.get("series"):
                continue
            s = out.setdefault(bs["series"]["id"], {"read": [], "have": set(), "dnf": False, "last": ""})
            pos = float(bs["position"])
            if ub.get("status_id") == READ:
                s["read"].append(pos)
                s["last"] = max(s["last"], ub.get("last_read_date") or "")
            if ub.get("status_id") in ON_SHELF:
                s["have"].add(pos)
            if ub.get("status_id") == DNF:
                s["dnf"] = True
    return {k: v for k, v in out.items() if v["read"] and not v["dnf"]}


def _released(b, today):
    if b.get("release_date"):
        return b["release_date"][:10] <= today.isoformat()
    return bool(b.get("release_year")) and int(b["release_year"]) < today.year


def _due(x):
    """Sorts books to come: by date, one with only a year after that year's dated ones, undated ones last."""
    return x["release_date"] or (f"{x['release_year']}-99" if x["release_year"] else "9999-99")


def suggestions(mine, series_rows, hidden=(), today=None):
    """{"next": [...released], "coming": [...not out yet]}, the series you read most recently first."""
    today, mine_by = today or date.today(), shelves(mine)
    own_books = {(ub.get("book") or {}).get("id") for ub in mine}
    out, seen = [], set()
    for s in series_rows:
        me = mine_by.get(s["id"])
        if not me or s["id"] in hidden:
            continue
        furthest = max(me["read"])
        by_pos = {}
        for bs in s.get("book_series") or []:
            pos = bs.get("position")
            if not _whole(pos) or float(pos) <= furthest or float(pos) in me["have"]:
                continue
            best = by_pos.get(float(pos))
            if best is None or (bs["book"].get("users_count") or 0) > (best.get("users_count") or 0):
                by_pos[float(pos)] = bs["book"]
        if not by_pos:
            continue
        pos = min(by_pos)
        b = by_pos[pos]
        if b["id"] in own_books or b["id"] in seen:
            continue
        seen.add(b["id"])
        authors = [c["author"]["name"] for c in b.get("contributions") or []
                   if (c.get("author") or {}).get("name")
                   and (c.get("contribution") or "").strip().lower() in ("", "author")]
        out.append({"series_id": s["id"], "series": s["name"], "series_slug": s.get("slug"), "position": int(pos),
                    "after": int(furthest) if _whole(furthest) else furthest, "last_read": me["last"],
                    "book_id": b["id"], "title": b.get("title") or "?", "slug": b.get("slug"),
                    "authors": authors[:2], "cover": _image(b.get("cached_image")),
                    "release_date": b.get("release_date"), "release_year": b.get("release_year"),
                    "released": _released(b, today)})
    out.sort(key=lambda x: x["last_read"], reverse=True)
    coming = sorted((x for x in out if not x["released"]), key=lambda x: (_due(x), x["series"]))
    return {"next": [x for x in out if x["released"]], "coming": coming}
