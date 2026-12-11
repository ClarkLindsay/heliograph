"""The series and the authors of a book, on the book's page: every book of its series in order, with what you've done
with each, and who wrote it. Hardcover's answers are kept (engine.book_about); your shelves are applied on each look.
"""
from datetime import date

from .series import _released, _whole
from .wrapped import _image

BOOK_QUERY = """query($id: Int!) { books_by_pk(id: $id) { id
  contributions { contribution author { id name slug cached_image bio born_year death_year } }
  book_series { position featured compilation series { id name slug } } } }"""

SERIES_QUERY = """query($ids: [Int!]) { series(where: {id: {_in: $ids}}) { id name slug
  book_series(where: {compilation: {_eq: false}, position: {_is_null: false}}, order_by: {position: asc}) {
    position book { id title slug release_date release_year users_count cached_image } } } }"""

AUTHORS = 3
BIO = 1500                   # characters kept of an author's biography


def memberships(book):
    """The book's series, the one Hardcover features first; box sets and the like left out."""
    out = [bs for bs in book.get("book_series") or [] if (bs.get("series") or {}).get("name")
           and not bs.get("compilation")]
    return sorted(out, key=lambda bs: (not bs.get("featured"), bs.get("position") is None))


def authors(book):
    out, seen = [], set()
    for c in book.get("contributions") or []:
        a = c.get("author") or {}
        role = (c.get("contribution") or "").strip().lower()
        if not a.get("name") or a.get("id") in seen or role not in ("", "author"):
            continue
        seen.add(a.get("id"))
        bio = " ".join((a.get("bio") or "").split())
        out.append({"name": a["name"], "slug": a.get("slug"), "image": _image(a.get("cached_image")),
                    "bio": bio if len(bio) <= BIO else bio[:BIO].rsplit(" ", 1)[0] + "…",
                    "born": a.get("born_year"), "died": a.get("death_year")})
    return out[:AUTHORS]


def keep(book, rows):
    """What's kept of Hardcover's answers: {"authors", "also": [other series], "series": the main one or None}. Each
    position of the series lists every Hardcover book there (translations and reissues share one), most-read first."""
    mine = memberships(book)
    out = {"authors": authors(book), "series": None,
           "also": [{"name": bs["series"]["name"], "slug": bs["series"].get("slug"), "position": bs.get("position")}
                    for bs in mine[1:4]]}
    row = next((r for r in rows if mine and r["id"] == mine[0]["series"]["id"]), None)
    if not row:
        return out
    spots = {}
    for bs in row.get("book_series") or []:
        if bs.get("book"):
            spots.setdefault(float(bs["position"]), []).append(bs["book"])
    books = []
    for pos in sorted(spots):
        all_here = sorted(spots[pos], key=lambda b: -(b.get("users_count") or 0))
        b = all_here[0]
        books.append({"position": pos, "ids": [x["id"] for x in all_here], "book_id": b["id"],
                      "title": b.get("title") or "?", "slug": b.get("slug"), "cover": _image(b.get("cached_image")),
                      "release_date": b.get("release_date"), "release_year": b.get("release_year")})
    out["series"] = {"name": row["name"], "slug": row.get("slug"), "position": mine[0].get("position"), "books": books}
    return out


def _numbered(pos):
    """A main book of the series: #1, #2...; not #2.5 or a #0 side book."""
    return _whole(pos) and pos >= 1


def view(kept, book, shelf, today=None):
    """The kept answers with your shelves laid over them. shelf: your books (hardcover.Book). Numbered books are all
    listed; in-between ones (#2.5) and #0 only when they're yours."""
    today = today or date.today()
    yours = {b.book_id: b for b in shelf if b.book_id and b.status}
    out = {"also": kept["also"], "authors": [], "series": None}
    for a in kept["authors"]:
        by = [b for b in yours.values() if a["name"].casefold() in (x.casefold() for x in b.authors)]
        out["authors"].append(dict(a, shelved=len(by), read=sum(b.status == "read" for b in by)))
    s = kept["series"]
    if not s:
        return out
    books = []
    for x in s["books"]:
        own = yours.get(book.book_id) if book.book_id in x["ids"] else next(
            (yours[i] for i in x["ids"] if i in yours), None)
        if not own and not _numbered(x["position"]):
            continue
        item = {k: v for k, v in x.items() if k != "ids"}
        item.update(position=int(x["position"]) if _whole(x["position"]) else x["position"],
                    released=_released(x, today) or bool(own and own.status == "read"),
                    status=own.status if own else None, this=book.book_id in x["ids"])
        if own:
            item.update(title=own.title or x["title"], cover=own.cover or x["cover"])
        books.append(item)
    main = [x for x in books if _numbered(x["position"])]
    out["series"] = dict(s, books=books, out=sum(x["released"] for x in main), total=len(main),
                         read=sum(x["status"] == "read" for x in main))
    return out
