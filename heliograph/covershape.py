"""Give every BookOrbit cover the same shape: audiobook covers square, ebook covers one portrait shape.

Covers of mixed shapes show as tiles of mixed heights on e-readers and in grids. This finds the covers that are off,
reshapes them and uploads them back to BookOrbit as custom covers:
- a cover close to the target (within 6% by default) is stretched to it, which you won't notice;
- one further off keeps its artwork whole and gets blurred bars made from the cover itself.
Covers are never enlarged or shrunk, only reshaped.

It runs on its own (needs `requests` and `pillow`), and it's also what Heliograph's Tools -> BookOrbit ->
"Cover shapes" uses:

    python covershape.py --url http://localhost:3000 --key bok_...            # list what would change
    python covershape.py --url http://localhost:3000 --key bok_... --apply    # change it

The key can come from BOOKORBIT_API_KEY, the address from BOOKORBIT_URL. With --apply each cover's original is first
saved in --backup (default: ./cover-backup). If your BookOrbit library writes covers to files, BookOrbit then puts
each new cover into that book's files too.
"""
import argparse
import io
import os
import re
import sys
import time
from collections import Counter

EBOOK_DEFAULT = 1.5              # height / width (2:3) when a library has no ebook covers to learn the shape from
STRETCH = 0.06                   # a cover this close to the target is stretched; further off, it gets bars
MEDIA = ("ebook", "audio")


class CoverError(Exception):
    pass


def parse_ratio(text):
    """'2:3', '45x68' or '1.5' -> height / width. '' or 'auto' -> None (use the library's most common shape)."""
    t = str(text or "").strip().lower()
    if t in ("", "auto"):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[:x/]\s*(\d+(?:\.\d+)?)", t)
    try:
        r = float(m.group(2)) / float(m.group(1)) if m else float(t)
    except (ValueError, ZeroDivisionError):
        raise CoverError(f"Can't read the shape {text!r}: use width:height like 2:3, or leave it blank")
    if not 1.0 < r <= 2.0:
        raise CoverError("An ebook cover shape must be taller than wide, and at most twice as tall (for example 2:3)")
    return r


def common_ratio(sizes):
    """The shape most ebook covers already have (the median of the most common one), so the fewest covers change."""
    ratios = [h / w for w, h in sizes if w and h and 1.2 <= h / w <= 1.9]
    if not ratios:
        return EBOOK_DEFAULT
    top = Counter(round(r, 2) for r in ratios).most_common(1)[0][0]
    near = sorted(r for r in ratios if abs(r - top) <= 0.01)
    return near[len(near) // 2]


def plan(width, height, ratio, stretch=STRETCH):
    """What a cover needs to become `ratio` (height / width): None, or (how, new width, new height)."""
    if not width or not height:
        return None
    want = round(width * ratio)
    if abs(height - want) <= max(1, height // 500):       # a pixel or two of rounding isn't a different shape
        return None
    off = (height / width) / ratio
    if 1 - stretch <= off <= 1 + stretch:
        return "stretch", width, want
    if off < 1:                                           # too wide: bars above and below
        return "bars", width, want
    return "bars", round(height / ratio), height          # too tall: bars at the sides


def reshape(data, ratio, stretch=STRETCH):
    """The image `data` as a JPEG of the shape `ratio`, or None when it already is. Needs Pillow."""
    try:
        from PIL import Image, ImageEnhance, ImageFilter, ImageOps
    except ImportError:
        raise CoverError("Reshaping covers needs the Pillow package (pip install pillow)")
    try:
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except Exception as e:
        raise CoverError(f"Can't read the cover image: {e}")
    p = plan(im.width, im.height, ratio, stretch)
    if not p:
        return None
    how, w, h = p
    if how == "stretch":
        out = im.resize((w, h), Image.LANCZOS)
    else:
        out = ImageOps.fit(im, (w, h), Image.LANCZOS).filter(ImageFilter.GaussianBlur(max(w, h) // 18))
        out = ImageEnhance.Brightness(out).enhance(0.75)
        out.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def describe(width, height, p):
    how, w, h = p
    if how == "stretch":
        return f"stretch {abs(h / height - 1) * 100:.1f}%"
    return "blurred bars " + ("above and below" if w == width else "at the sides")


def find(client, ebook_ratio=None, stretch=STRETCH, progress=None):
    """Every cover that's off: (ebook ratio used, [{book_id, title, medium, width, height, to, how}], covers seen)."""
    books = client.books()
    covers = []
    for n, b in enumerate(books, 1):
        if progress:
            progress(n, len(books))
        if not b.get("hasCover", True):
            continue
        detail = client.book(b["id"]) or {}
        if detail.get("libraryReadOnly"):
            continue
        for medium in MEDIA:
            c = (detail.get("covers") or {}).get(medium) or {}
            if c.get("width") and c.get("height"):
                covers.append({"book_id": b["id"], "title": detail.get("title") or b.get("title") or "",
                               "medium": medium,
                               "width": int(c["width"]), "height": int(c["height"]),
                               "locked": ("cover" if medium == "ebook" else "audioCover")
                               in (detail.get("lockedFields") or [])})
    ratio = ebook_ratio or common_ratio([(c["width"], c["height"]) for c in covers if c["medium"] == "ebook"])
    out = []
    for c in covers:
        p = plan(c["width"], c["height"], 1.0 if c["medium"] == "audio" else ratio, stretch)
        if p:
            out.append(dict(c, to=[p[1], p[2]], how=describe(c["width"], c["height"], p)))
    return ratio, out, len(covers)


def fix(client, item, ratio, stretch=STRETCH, backup_dir=None):
    """Reshape one cover found by find() and upload it. True if it changed."""
    medium = item["medium"]
    data = client.cover(item["book_id"], medium)
    if not data:
        raise CoverError("BookOrbit didn't send the cover")
    new = reshape(data, 1.0 if medium == "audio" else ratio, stretch)
    if new is None:
        return False
    if backup_dir:
        os.makedirs(backup_dir, exist_ok=True)
        path = os.path.join(str(backup_dir), f"{int(item['book_id'])}_{medium}.jpg")
        if not os.path.exists(path):                      # the first original is the one worth keeping
            with open(path, "wb") as f:
                f.write(data)
    client.upload_cover(item["book_id"], medium, new)
    return True


class Client:
    """The four BookOrbit calls this needs, for running on its own. (Heliograph passes its own client.)"""
    def __init__(self, url, key, timeout=120):
        import requests
        self.r, self.url, self.key, self.timeout = requests, (url or "").rstrip("/"), (key or "").strip(), timeout
        if not self.url or not self.key:
            raise CoverError("Give BookOrbit's address and an API key "
                             "(--url and --key, or BOOKORBIT_URL and BOOKORBIT_API_KEY)")

    def _req(self, method, path, **kw):
        try:
            r = self.r.request(method, self.url + path, timeout=self.timeout,
                               headers={"Authorization": f"Bearer {self.key}"}, **kw)
        except self.r.RequestException as e:
            raise CoverError(f"BookOrbit unreachable at {self.url}: {e}")
        if r.status_code in (401, 403):
            raise CoverError("BookOrbit refused the API key (it needs permission to edit metadata)")
        return r

    def _json(self, method, path, **kw):
        r = self._req(method, path, **kw)
        if r.status_code >= 400:
            raise CoverError(f"BookOrbit {method} {path} -> HTTP {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else None

    def books(self):
        out, page = [], 0
        while True:
            d = self._json("POST", "/api/v1/books/query", json={"pagination": {"page": page, "size": 100}}) or {}
            items = d.get("items") or []
            out += items
            if len(items) < 100:
                return out
            page += 1

    def book(self, book_id):
        return self._json("GET", f"/api/v1/books/{int(book_id)}")

    def cover(self, book_id, medium):
        r = self._req("GET", f"/api/v1/books/{int(book_id)}/cover", params={"medium": medium, "strict": "true"})
        return r.content if r.status_code == 200 else None

    def upload_cover(self, book_id, medium, data):
        r = self._req("POST", f"/api/v1/books/{int(book_id)}/cover", params={"medium": medium},
                      files={"file": ("cover.jpg", data, "image/jpeg")})
        if r.status_code >= 400:
            raise CoverError(f"BookOrbit wouldn't take the cover: HTTP {r.status_code}: {r.text[:200]}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Give every BookOrbit cover the same shape: audiobook covers square, "
                                             "ebook covers one portrait shape. Lists what would change unless --apply.")
    ap.add_argument("--url", default=os.environ.get("BOOKORBIT_URL", ""),
                    help="BookOrbit's address, e.g. http://localhost:3000")
    ap.add_argument("--key", default=os.environ.get("BOOKORBIT_API_KEY", ""),
                    help="a BookOrbit API key (Settings -> API keys)")
    ap.add_argument("--ratio", default="auto", help="ebook cover shape as width:height, e.g. 2:3. Default: the shape "
                                                    "most of your ebook covers already have")
    ap.add_argument("--stretch", type=float, default=STRETCH * 100,
                    help="stretch covers within this many percent of the shape; others get blurred bars (default 6)")
    ap.add_argument("--only", choices=MEDIA, help="only ebook covers, or only audiobook covers")
    ap.add_argument("--apply", action="store_true", help="change the covers (without this, nothing is changed)")
    ap.add_argument("--backup", default="cover-backup",
                    help="folder for the originals of changed covers (default ./cover-backup)")
    a = ap.parse_args(argv)
    try:
        client, stretch = Client(a.url, a.key), max(0.0, a.stretch) / 100
        show = sys.stderr.isatty()
        ratio, items, seen = find(client, parse_ratio(a.ratio), stretch,
                                  (lambda n, t: print(f"\rReading covers {n}/{t}", end="", file=sys.stderr))
                                  if show else None)
        if show:
            print(file=sys.stderr)
        items = [i for i in items if not a.only or i["medium"] == a.only]
        print(f"{seen} covers. Ebook shape: 1:{ratio:.3f} (width:height). {len(items)} to change.")
        changed = failed = 0
        for i in items:
            line = (f"  {i['medium']:5} {i['width']}x{i['height']} -> {i['to'][0]}x{i['to'][1]}  "
                    f"{i['how']:32} {i['title'][:50]}")
            if i["locked"]:
                print(line + "  [skipped: cover locked in BookOrbit]")
                continue
            if a.apply:
                try:
                    changed += bool(fix(client, i, ratio, stretch, a.backup))
                    time.sleep(0.3)
                except CoverError as e:
                    failed += 1
                    line += f"  [failed: {e}]"
            print(line)
        if a.apply:
            print(f"Changed {changed}" + (f", {failed} failed" if failed else "")
                  + f". Originals are in {os.path.abspath(a.backup)}")
        elif items:
            print("Nothing was changed. Run again with --apply to change them.")
        return 1 if failed else 0
    except CoverError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
