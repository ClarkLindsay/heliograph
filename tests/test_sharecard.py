import io
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from PIL import Image, ImageDraw
from heliograph import sharecard


def cover_bytes(w=400, h=600):
    out = io.BytesIO()
    Image.new("RGB", (w, h), (150, 40, 40)).save(out, "JPEG")
    return out.getvalue()


def test_cards_are_story_sized_with_or_without_a_cover():
    for cover in (cover_bytes(), cover_bytes(80, 120), b"not a picture", None):
        png = sharecard.render("Emma", "Jane Austen", 4.25, "2026-03-04", None, "read", "Loved it. " * 80, False, cover)
        img = Image.open(io.BytesIO(png))
        assert img.format == "PNG" and img.size == (1080, 1920)
    # no stars, no review
    png = sharecard.render("Dune", "", None, None, "2026-10-18", "reading", "spoils it", True, None)
    assert Image.open(io.BytesIO(png)).size == (1080, 1920)


def test_stars_fill_to_the_rating():
    img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 255))
    sharecard.draw_stars(img, 2.5, 540, 500)
    def gold(x):
        return img.getpixel((int(x), 500))[:3] == sharecard.GOLD
    left = 540 - (5 * 92 + 4 * 22) / 2
    centres = [left + i * 114 + 46 for i in range(5)]
    assert gold(centres[0]) and gold(centres[1]) and not gold(centres[3]) and not gold(centres[4])
    assert gold(centres[2] - 20) and not gold(centres[2] + 20)         # the half star: gold on the left only


def test_wrapping_and_names():
    d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    f = sharecard.font(40)
    lines = sharecard.wrap(d, "word " * 200, f, 600, 3)
    assert len(lines) == 3 and lines[-1].endswith("…") and all(d.textlength(line, font=f) <= 600 for line in lines)
    assert sharecard.wrap(d, "short", f, 600, 3) == ["short"]
    assert sharecard.filename("The Well of Ascension") == "The-Well-of-Ascension-share.png"
    assert sharecard.filename("../../etc") == "etc-share.png" and sharecard.filename("") == "book-share.png"
    assert sharecard.nice_date("2024-08-09") == "Aug 9, 2024" and sharecard.nice_date(None) is None


if __name__ == "__main__":
    for t in (test_cards_are_story_sized_with_or_without_a_cover, test_stars_fill_to_the_rating,
              test_wrapping_and_names):
        try:
            t()
        except Exception:
            print("FAILED", t.__name__)
            raise
    print("share card tests passed")
