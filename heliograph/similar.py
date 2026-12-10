"""Similar books, on a book's page: Hardcover's own list of books like this one, minus what you already have.

The idea of a "similar to this book" row on every book's page comes from CaptainCamin's HardcoverSync.koplugin
(https://github.com/CaptainCamin/HardcoverSync.koplugin), a KOReader plugin for Hardcover. Heliograph borrows only
the idea: none of its code, and nothing talks to the plugin.

Hardcover keeps the list on each book (books.cached_similar_book_ids, refreshed by Hardcover now and then). Books on
any of your shelves are left out, and so are the other books of this book's series: "Next in your series" on the
Dashboard covers those, in order.
"""
from .wrapped import _image

BOOK_QUERY = """query($id: Int!) { books_by_pk(id: $id) { id cached_similar_book_ids
  book_series { series_id } } }"""

BOOKS_QUERY = """query($ids: [Int!]) { books(where: {id: {_in: $ids}}) { id title slug release_year users_count
  cached_image contributions { contribution author { name } } book_series { series_id position series { name } } } }"""

SHOWN = 12
KEPT = 40                    # kept per book, so 12 are left once the ones you add since drop out


def _ids(raw):
    """cached_similar_book_ids, as a list of ints in Hardcover's order (it has held plain ids; take {id} too)."""
    out = []
    for x in raw or []:
        try:
            out.append(int(x["id"] if isinstance(x, dict) else x))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _series_label(memberships):
    """ "The Expanse #9", or just the name when Hardcover has no position; None outside a series."""
    first = next((bs for bs in memberships if (bs.get("series") or {}).get("name")), None)
    if not first:
        return None
    if first.get("position") is None:
        return first["series"]["name"]
    return f"{first['series']['name']} #{float(first['position']):g}"


def pick(book, rows, own_books, limit=SHOWN):
    """The similar books to show: [{book_id, title, slug, authors, cover, series, year}], in Hardcover's order."""
    order = _ids(book.get("cached_similar_book_ids"))
    mine = {bs.get("series_id") for bs in book.get("book_series") or []} - {None}
    by_id = {r["id"]: r for r in rows}
    out = []
    for i in order:
        r = by_id.get(i)
        if not r or i == book.get("id") or i in own_books:
            continue
        series = r.get("book_series") or []
        if mine & {bs.get("series_id") for bs in series}:
            continue
        authors = [c["author"]["name"] for c in r.get("contributions") or []
                   if (c.get("author") or {}).get("name")
                   and (c.get("contribution") or "").strip().lower() in ("", "author")]
        out.append({"book_id": i, "title": r.get("title") or "?", "slug": r.get("slug"), "authors": authors[:2],
                    "cover": _image(r.get("cached_image")), "year": r.get("release_year"),
                    "series": _series_label(series)})
        if len(out) == limit:
            break
    return out
