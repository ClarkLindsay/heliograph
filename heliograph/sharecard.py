"""A share card for one book: a 1080x1920 picture to share, with its cover, your stars, the title and
author, when you finished it and a line of your review. Made from Hardcover's data; nothing is sent anywhere."""
import io
import math
import re
from datetime import date
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

W, H = 1080, 1920
FONTS = Path(__file__).with_name("fonts")
GOLD, DIM, WHITE = (255, 196, 64), (255, 255, 255, 70), (255, 255, 255)


def font(size, weight="Regular", mono=False):
    f = ImageFont.truetype(str(FONTS / ("jetbrains-mono.woff2" if mono else "space-grotesk.woff2")), size)
    try:
        f.set_variation_by_name(weight)          # the bundled fonts are variable: Light .. Bold
    except (OSError, ValueError):
        pass
    return f


def wrap(draw, text, fnt, width, lines):
    """Text broken into at most `lines` lines that fit `width`; the last one ends in "…" if some was left out."""
    words, out, cur = text.split(), [], ""
    for i, w in enumerate(words):
        test = f"{cur} {w}".strip()
        if draw.textlength(test, font=fnt) <= width:
            cur = test
            continue
        if cur:
            out.append(cur)
        cur = w
        if len(out) == lines:
            break
    else:
        if cur:
            out.append(cur)
        return out
    last = out[lines - 1]
    while last and draw.textlength(last + "…", font=fnt) > width:
        last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
    return out[:lines - 1] + [last.rstrip(",;:") + "…"]


def star(cx, cy, r):
    pts = []
    for i in range(10):
        a = -math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * 0.42
        pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    return pts


def draw_stars(img, rating, cx, cy, size=92, gap=22):
    """Five stars centred on (cx, cy), filled to the rating (a half or quarter star is filled that far)."""
    k = 4                                                # drawn 4x and scaled down: smooth edges
    total = 5 * size + 4 * gap
    shape = Image.new("L", (total * k, size * k), 0)
    sd = ImageDraw.Draw(shape)
    fill = Image.new("L", shape.size, 0)
    fd = ImageDraw.Draw(fill)
    for i in range(5):
        x = i * (size + gap) * k
        sd.polygon(star(x + size * k / 2, size * k / 2 + 2 * k, size * k / 2), fill=255)
        part = max(0.0, min(1.0, rating - i))
        if part > 0:
            fd.rectangle([x, 0, x + size * k * part, size * k], fill=255)
    shape = shape.resize((total, size), Image.LANCZOS)
    gold = ImageChops.multiply(shape, fill.resize((total, size), Image.LANCZOS))
    layer = Image.new("RGBA", (total, size), (0, 0, 0, 0))
    layer.paste(DIM, (0, 0, total, size), shape)
    layer.paste(GOLD + (255,), (0, 0, total, size), gold)
    img.alpha_composite(layer, (int(cx - total / 2), int(cy - size / 2)))


def stars_text(rating):
    return f"{rating:g}" if rating else ""


def nice_date(iso):
    try:
        d = date.fromisoformat((iso or "")[:10])
    except ValueError:
        return None
    return d.strftime("%b ") + str(d.day) + d.strftime(", %Y")


def render(title, authors, rating=None, finished_on=None, started_on=None, status=None, review=None, spoilers=False,
           cover=None):
    """The card as PNG bytes. `cover` is the cover image's bytes (None: a plain card)."""
    try:
        art = Image.open(io.BytesIO(cover)).convert("RGB") if cover else None
    except Exception:
        art = None
    if art:
        bg = ImageOps.fit(art, (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(60))
        bg = Image.blend(bg, Image.new("RGB", (W, H), (12, 12, 16)), 0.62)
    else:
        bg = Image.new("RGB", (W, H), (24, 26, 34))
    img = bg.convert("RGBA")
    shade = Image.new("L", (1, H))
    for y in range(H):                                   # darker towards the bottom, where the text is
        shade.putpixel((0, y), int(40 + 150 * max(0, (y - 700) / (H - 700))))
    img.paste(Image.new("RGBA", (W, H), (0, 0, 0, 255)), (0, 0), shade.resize((W, H)))
    card = img                                           # the background; what's below goes on its own layer,
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))        # so it can be centred once its height is known
    d = ImageDraw.Draw(img)

    text = re.sub(r"\s+", " ", review or "").strip() if not spoilers else ""
    y = 150
    if art:                                              # the cover, as large as fits a 600 x 860 box, with a shadow
        a = ImageOps.contain(art, (520, 720) if text else (600, 860), Image.LANCZOS)   # smaller: room for the review
        x = (W - a.width) // 2
        sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle([x + 10, y + 26, x + a.width + 10, y + a.height + 26], 24,
                                             fill=(0, 0, 0, 170))
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(28)))
        m = Image.new("L", a.size, 0)
        ImageDraw.Draw(m).rounded_rectangle([0, 0, a.width - 1, a.height - 1], 18, fill=255)
        img.paste(a, (x, y), m)
        y += a.height + 90

    tf = font(70, "Bold")
    for line in wrap(d, title, tf, W - 160, 3):
        d.text((W / 2, y), line, font=tf, fill=WHITE, anchor="ma")
        y += 84
    if authors:
        af = font(42, "Medium")
        d.text((W / 2, y + 6), wrap(d, authors, af, W - 200, 1)[0], font=af, fill=(225, 225, 230), anchor="ma")
        y += 80
    y += 40
    if rating:
        draw_stars(img, float(rating), W / 2, y + 46)
        d = ImageDraw.Draw(img)
        y += 92 + 34
        d.text((W / 2, y), stars_text(float(rating)), font=font(40, "Bold", mono=True), fill=GOLD + (255,), anchor="ma")
        y += 70
    when = nice_date(finished_on) if status == "read" else nice_date(started_on)
    label = ("Finished " if status == "read" else "Reading since " if status == "reading" else "") if when else ""
    if when:
        d.text((W / 2, y + 10), label + when, font=font(36, "Regular", mono=True), fill=(220, 220, 228), anchor="ma")
        y += 80
    if text and y < H - 240:
        rf = font(40, "Light")
        room = max(1, min(5, (H - 190 - y - 30) // 56))   # clear of the name at the bottom
        y += 30
        for line in wrap(d, f"“{text}”", rf, W - 200, room):
            d.text((W / 2, y), line, font=rf, fill=(240, 240, 244), anchor="ma")
            y += 56
    # centred in the room above the name: no long empty stretch when there's no review, rating or cover
    box = img.getbbox()
    if box:
        top, bottom = 90, H - 160
        shift = max(top - box[1], min(((top + bottom) - (box[1] + box[3])) // 2, bottom - box[3]))
        if shift >= 0:
            card.alpha_composite(img, (0, shift))
        else:                                            # taller than the room: moved up, never above the top
            card.alpha_composite(img, (0, 0), (0, -shift))
    sign(card)
    out = io.BytesIO()
    card.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


ICON = Path(__file__).with_name("icon-512.png")


def sign(img, y=H - 70, size=52):
    """Heliograph's icon and name, centred, sitting on line y (the bottom of the card)."""
    d, f = ImageDraw.Draw(img), font(34, "Medium")
    gap, tw = 16, ImageDraw.Draw(img).textlength("Heliograph", font=f)
    x = int((W - (size + gap + tw)) / 2)
    try:
        icon = Image.open(ICON).convert("RGBA").resize((size, size), Image.LANCZOS)
        m = Image.new("L", (size, size), 0)
        ImageDraw.Draw(m).rounded_rectangle([0, 0, size - 1, size - 1], size // 4.5, fill=255)
        icon.putalpha(Image.composite(icon.getchannel("A"), m, m))
        img.alpha_composite(icon, (x, y - size))
    except OSError:
        x -= (size + gap) // 2                            # no icon file: just the name, still centred
        size = -gap
    d.text((x + size + gap, y - 26 if size > 0 else y), "Heliograph", font=f, fill=(225, 225, 235), anchor="lm")


def filename(title):
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title or "book").strip("-")[:60] or "book"
    return f"{slug}-share.png"


def cover_grid(n, width, height):
    """(columns, rows, cover width, cover height, gap): the fewest columns (the largest covers, 2:3, none wider than
    210) with which n covers fit in width x height."""
    for cols in range(1, n + 1):
        gap = 18 if cols <= 4 else 12 if cols <= 7 else 8
        cw = min(210, (width - (cols - 1) * gap) // cols)
        ch = int(cw * 1.5)
        rows = math.ceil(n / cols)
        if rows * ch + (rows - 1) * gap <= height or cw < 24:
            return cols, rows, cw, ch, gap
    return n, 1, max(1, width // max(n, 1)), int(max(1, width // max(n, 1)) * 1.5), 0


def render_year(s, covers=()):
    """Your year or month in books as one 1080x1920 picture: a wall of covers, then the numbers."""
    img = Image.new("RGBA", (W, H), (18, 16, 32, 255))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([-300, -200, 800, 900], fill=(120, 60, 200, 120))
    gd.ellipse([400, 1000, 1400, 2100], fill=(255, 140, 60, 90))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(160)))
    d = ImageDraw.Draw(img)
    title = f"MY {s.get('name') or s['year']} IN BOOKS".upper() + (" SO FAR" if s.get("so_far") else "")
    size = 52 if not s.get("so_far") else 46
    while d.textlength(title, font=font(size, "Bold")) > W - 120:          # "MY SEPTEMBER 2026 IN BOOKS SO FAR"
        size -= 2
    d.text((W / 2, 110), title, font=font(size, "Bold"), fill=WHITE, anchor="ma")
    arts = []
    for c in covers:
        try:
            arts.append(Image.open(io.BytesIO(c)).convert("RGB"))
        except Exception:
            pass
    y = 230
    if arts:                                             # every cover, as large as lets them all fit
        cols, rows, cw, ch, gap = cover_grid(len(arts), W - 120, 930)
        for i, a in enumerate(arts):
            r, c = divmod(i, cols)
            n_row = min(cols, len(arts) - r * cols)
            x0 = (W - (n_row * cw + (n_row - 1) * gap)) // 2
            t = ImageOps.fit(a, (cw, ch), Image.LANCZOS)
            m = Image.new("L", t.size, 0)
            ImageDraw.Draw(m).rounded_rectangle([0, 0, cw - 1, ch - 1], max(3, cw // 16), fill=255)
            img.paste(t, (x0 + c * (cw + gap), y + r * (ch + gap)), m)
        y += rows * (ch + gap) + 50
    else:
        y = 480
    big, small = font(110, "Bold"), font(34, "Medium")
    stats = [(f"{s.get('books', 0)}", "book" if s.get("books") == 1 else "books")]
    if s.get("pages"):
        stats.append((f"{s['pages']:,}", "pages"))
    if s.get("hours"):
        stats.append((f"{s['hours']}", "hours listened"))
    colw = W // len(stats)
    for i, (n, label) in enumerate(stats):
        cx = colw * i + colw / 2
        f = big if d.textlength(n, font=big) < colw - 30 else font(80, "Bold")
        d.text((cx, y), n, font=f, fill=GOLD + (255,), anchor="ma")
        d.text((cx, y + 128), label, font=small, fill=(225, 225, 235), anchor="ma")
    y += 210
    lines = []
    if s.get("genres"):
        lines.append(("Top genre", s["genres"][0]["name"]))
    if s.get("top_author"):
        lines.append(("Most read", f"{s['top_author']['name']} ({s['top_author']['books']})"))
    if s.get("average"):
        lines.append(("Average rating", f"{s['average']:g} out of 5"))
    fav = (s.get("favorites") or [None])[0]
    if fav:
        lines.append(("Favorite", fav["title"]))
    lf, vf = font(30, "Regular", mono=True), font(46, "Bold")
    for label, value in lines:
        if y > H - 150:
            break
        d.text((W / 2, y), label.upper(), font=lf, fill=(190, 185, 210), anchor="ma")
        d.text((W / 2, y + 42), wrap(d, value, vf, W - 160, 1)[0], font=vf, fill=WHITE, anchor="ma")
        y += 122
    d.text((W / 2, H - 80), "heliograph", font=font(28, "Regular", mono=True), fill=(150, 145, 170), anchor="ma")
    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()
