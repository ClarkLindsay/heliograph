import logging
import os
import sys
import tempfile
from types import SimpleNamespace
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from heliograph.engine import Engine
from heliograph.hardcover import Book, book_from_ub, image_url
from heliograph.state import State

UB = {"id": 9, "book_id": 4, "edition_id": 7, "status_id": 2, "rating": None, "user_book_reads": []}


def test_covers_come_with_the_library():
    ed = {"url": "https://assets.hardcover.app/edition.jpg"}
    b = book_from_ub(dict(UB, book={"title": "T", "cached_image": '{"url": "https://assets.hardcover.app/book.jpg"}'},
                          edition={"reading_format_id": 1, "cached_image": ed}))
    assert b.cover == ed["url"]                                    # your edition's cover first
    b = book_from_ub(dict(UB, book={"title": "T", "cached_image": '{"url": "https://assets.hardcover.app/book.jpg"}'},
                          edition={"reading_format_id": 1, "cached_image": None}))
    assert b.cover == "https://assets.hardcover.app/book.jpg"      # else the book's (Hardcover sends it as JSON text)
    b = book_from_ub(dict(UB, book={"title": "T", "cached_image": None}, edition={"cached_image": {}}))
    assert b.cover == ""                                           # asked, and Hardcover has none
    b = book_from_ub(dict(UB, book={"title": "T"}))
    assert b.cover is None                                         # not asked: look it up later
    assert image_url('{"url": "http://insecure.example/x.jpg"}') is None
    assert image_url("not json") is None
    tiff = {"url": "https://assets.hardcover.app/edition/25324831/x.tiff"}     # real case: 1984's edition cover
    b = book_from_ub(dict(UB, book={"title": "1984", "cached_image": {"url": "https://assets.hardcover.app/book.jpg"}},
                          edition={"reading_format_id": 1, "cached_image": tiff}))
    assert b.cover == "https://assets.hardcover.app/book.jpg"      # browsers can't show a TIFF: the book's cover


def test_covers_are_stored_and_filled_in_once():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        st = State(os.path.join(tmp, "s.db"))
        st.upsert_book(Book(1, "Has one", book_id=10, edition_id=100, cover="https://x/1.jpg"), 0)
        st.upsert_book(Book(2, "Older row", book_id=20, edition_id=200), 0)
        st.upsert_book(Book(3, "No cover anywhere", book_id=30), 0)
        assert st.get_book(1).cover == "https://x/1.jpg" and st.get_book(2).cover is None

        calls = []
        hc = SimpleNamespace(covers=lambda books: (calls.append([b.ub_id for b in books]),
                                                   {2: "https://x/2.jpg", 3: ""})[1])
        fake = SimpleNamespace(config={"hardcover": {"token": "t"}}, hc=lambda: hc, state=st,
                               log=logging.getLogger("t"))
        books = [st.get_book(i) for i in (1, 2, 3)]
        Engine.fill_covers(fake, books)
        assert calls == [[2, 3]]                                       # one request, only for the ones missing
        assert [b.cover for b in books] == ["https://x/1.jpg", "https://x/2.jpg", ""]
        Engine.fill_covers(fake, [st.get_book(i) for i in (1, 2, 3)])
        assert calls == [[2, 3]]                                       # remembered: "" means none, not "ask again"
        st.set_covers({1: "https://x/1.TIFF"})                         # stored before TIFFs were skipped
        Engine.fill_covers(fake, [st.get_book(i) for i in (1, 2, 3)])
        assert calls[-1] == [1]                                        # looked up again

        def down(_books):
            raise RuntimeError("Hardcover is down")
        st.upsert_book(Book(4, "New", book_id=40), 0)
        fake.hc = lambda: SimpleNamespace(covers=down)
        b4 = st.get_book(4)
        Engine.fill_covers(fake, [b4])                                 # a failed lookup never breaks the list...
        assert b4.cover is None and st.get_book(4).cover is None       # ...and is tried again next time


if __name__ == "__main__":
    for t in (test_covers_come_with_the_library, test_covers_are_stored_and_filled_in_once):
        t()
    print("cover tests passed")
