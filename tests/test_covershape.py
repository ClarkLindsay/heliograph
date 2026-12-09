import io
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph import covershape as cs
from heliograph.bookorbit_jobs import BookOrbitJobs


def jpeg(w, h, colour=(200, 40, 40)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, "JPEG")
    return buf.getvalue()


def size(data):
    from PIL import Image
    return Image.open(io.BytesIO(data)).size


class Fake:
    """BookOrbit, faked: book id -> {medium: (width, height)}."""
    def __init__(self, covers, locked=(), read_only=()):
        self.covers, self.locked, self.read_only, self.uploads = dict(covers), set(locked), set(read_only), {}

    def books(self):
        return [{"id": i, "title": f"Book {i}", "hasCover": True} for i in self.covers]

    def book(self, i):
        return {"id": i, "title": f"Book {i}", "libraryReadOnly": i in self.read_only,
                "lockedFields": ["cover"] if i in self.locked else [],
                "covers": {m: {"width": w, "height": h} for m, (w, h) in self.covers[i].items()}}

    def cover(self, i, medium):
        return jpeg(*self.covers[i][medium])

    def upload_cover(self, i, medium, data):
        self.uploads[(i, medium)] = data
        self.covers[i][medium] = size(data)


def test_ratio_text():
    assert cs.parse_ratio("") is None and cs.parse_ratio("auto") is None
    assert cs.parse_ratio("2:3") == 1.5 and cs.parse_ratio("45x68") == 68 / 45 and cs.parse_ratio("1.6") == 1.6
    for bad in ("3:2", "banana", "1:5", "0:3"):
        try:
            cs.parse_ratio(bad)
        except cs.CoverError:
            continue
        raise AssertionError(bad)


def test_the_common_shape_wins():
    sizes = [(450, 680)] * 20 + [(1000, 1500)] * 3 + [(1500, 1500)]
    assert abs(cs.common_ratio(sizes) - 680 / 450) < 1e-9
    assert cs.common_ratio([]) == cs.EBOOK_DEFAULT


def test_plan():
    r = 68 / 45
    assert cs.plan(450, 680, r) is None
    assert cs.plan(314, 475, r) is None                           # a pixel of rounding is the same shape
    assert cs.plan(2756, 4163, r) is None                         # ...and so are two on a big cover
    assert cs.plan(1000, 1500, r) == ("stretch", 1000, 1511)
    assert cs.plan(1500, 1500, r) == ("bars", 1500, 2267)         # too wide: taller canvas
    assert cs.plan(1400, 2473, r) == ("bars", 1637, 2473)         # too tall: wider canvas
    assert cs.plan(1440, 1500, 1.0) == ("stretch", 1440, 1440) and cs.plan(1000, 1000, 1.0) is None
    assert cs.plan(0, 0, r) is None


def test_reshape_keeps_size_and_changes_shape():
    r = 1.5
    assert cs.reshape(jpeg(400, 600), r) is None
    assert size(cs.reshape(jpeg(400, 610), r)) == (400, 600)      # stretched
    assert size(cs.reshape(jpeg(600, 600), r)) == (600, 900)      # bars above and below
    assert size(cs.reshape(jpeg(400, 800), r)) == (533, 800)      # bars at the sides
    try:
        cs.reshape(b"not an image", r)
    except cs.CoverError:
        pass
    else:
        raise AssertionError("a broken image must be refused")


def test_find_and_fix():
    fake = Fake({1: {"ebook": (450, 680)}, 2: {"ebook": (450, 680), "audio": (1000, 1000)}, 3: {"ebook": (450, 680)},
                 4: {"ebook": (1000, 1500), "audio": (1440, 1500)}, 5: {"ebook": (1500, 1500)},
                 6: {"ebook": (600, 600)}, 7: {"ebook": (700, 700)}}, locked=[6], read_only=[7])
    ratio, items, seen = cs.find(fake)
    # the read-only library's book is left out
    assert abs(ratio - 680 / 450) < 1e-9 and seen == 8, (ratio, seen)
    assert [(i["book_id"], i["medium"], i["locked"]) for i in items] == [(4, "ebook", False), (4, "audio", False),
                                                                         (5, "ebook", False), (6, "ebook", True)], items
    assert items[0]["how"].startswith("stretch") and items[2]["how"] == "blurred bars above and below"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for i in items:
            if not i["locked"]:
                assert cs.fix(fake, i, ratio, backup_dir=tmp)
        assert sorted(os.listdir(tmp)) == ["4_audio.jpg", "4_ebook.jpg", "5_ebook.jpg"]
        assert size(open(os.path.join(tmp, "4_audio.jpg"), "rb").read()) == (1440, 1500)      # the original
    assert fake.covers[4] == {"ebook": (1000, 1511), "audio": (1440, 1440)} and fake.covers[5]["ebook"] == (1500, 2267)
    assert [i["book_id"] for i in cs.find(fake)[1]] == [6]                     # only the locked one is still off
    # a shape you choose overrides the common one
    assert cs.find(fake, ebook_ratio=1.5)[1][0]["to"] == [450, 675]


def test_the_heliograph_job():
    class Eng(BookOrbitJobs):
        cover_pause = 0
        def __init__(self, client, tmp):
            self.client, self.log, self.import_dir = client, logging.getLogger("t"), Path(tmp) / "imports"
            self.cover_job = {"running": False}
        def bookorbit(self):
            return self.client

    def run(eng, **kw):
        eng.start_bookorbit_covers(**kw)
        for _ in range(400):
            if not eng.cover_job["running"]:
                return eng.cover_job
            time.sleep(0.02)
        raise AssertionError("the job never finished")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        fake = Fake({1: {"ebook": (450, 680)}, 2: {"ebook": (450, 680)},
                     3: {"ebook": (1500, 1500), "audio": (500, 520)},
                     4: {"ebook": (600, 600)}}, locked=[4])
        eng = Eng(fake, tmp)
        j = run(eng)                                                           # checking changes nothing
        assert len(j["items"]) == 3 and not fake.uploads and "3 of 5" in j["message"], j
        j = run(eng, apply=True)
        assert (j["changed"], j["failed"]) == (2, 0) and sorted(fake.uploads) == [(3, "audio"), (3, "ebook")], j
        assert [i["result"] for i in j["items"]] == ["changed", "changed", "skipped: cover locked in BookOrbit"]
        assert (Path(tmp) / "cover-backup" / "3_ebook.jpg").exists()
        try:
            eng.start_bookorbit_covers(ratio="3:2")
        except ValueError:
            pass
        else:
            raise AssertionError("a landscape shape must be refused")


if __name__ == "__main__":
    for t in (test_ratio_text, test_the_common_shape_wins, test_plan, test_reshape_keeps_size_and_changes_shape,
              test_find_and_fix, test_the_heliograph_job):
        t()
    print("cover shape tests passed")
