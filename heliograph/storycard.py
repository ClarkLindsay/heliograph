"""Each page of "your year in books" as its own 1080x1920 picture to share, drawn like the page: its colours, its words
and covers, signed with Heliograph's icon. The words follow the page (web_index.html, wrSlides)."""
import io
from datetime import date
from PIL import Image, ImageDraw, ImageOps

from .sharecard import W, H, GOLD, WHITE, font, wrap, sign

PAD = 90
BG = [("#4a1fb8", "#140833"), ("#0d7a74", "#05232a"), ("#c2306f", "#2b0a1f"), ("#d9822b", "#3a1606"),
      ("#2456d6", "#0a1238"), ("#2f8a3a", "#0b230e"), ("#7d2fc2", "#1b0b33"), ("#b8462a", "#2a0d08"),
      ("#18233f", "#05070f")]                      # WR_BG, in order
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
KINDS = ("intro", "total", "months", "genre", "author", "favorites", "records", "bookends", "wall")


def plural(n, word):
    return f"{n or 0:,} {word}{'' if n == 1 else 's'}"


def and_list(xs):
    xs = list(xs)
    return xs[0] if len(xs) < 2 else ", ".join(xs[:-1]) + " and " + xs[-1]


def pages(s):
    """The pages of the story that have something to show: [(kind, blocks)], in the story's order."""
    mon = MONTHS[s["month"] - 1] if s.get("month") else None
    year, out = s["year"], []
    thru = ""
    if s.get("so_far") and s.get("through"):
        d = date.fromisoformat(s["through"])
        thru = f"{MONTHS[d.month - 1]} {d.day}"
    out.append(("intro", [("k", f"Heliograph · through {thru}" if thru else "Heliograph"),
                          ("big", mon or str(year), 150 if mon else 300),
                          ("sub", f"Your {'month' if mon else 'year'} in books"
                                  + (" so far" if thru else f", {year}" if mon else ""))]))
    if not s.get("books"):
        return out
    total = [("k", "You finished"), ("big", str(s["books"]), 300), ("sub", "book" if s["books"] == 1 else "books"),
             ("gap", 30)]
    if s.get("pages"):
        total.append(("sub", f"{s['pages']:,} pages turned"))
    if s.get("hours"):
        total.append(("sub", f"{plural(s['hours'], 'hour')} listened"))
    if not (s.get("so_far") or mon):
        total.append(("sub", f"About {s['per_month']:g} a month"))
    if s.get("rereads"):
        total.append(("sub", f"{plural(s['rereads'], 're-read')} among them"))
    ly = s.get("last_year")
    if ly:
        when = ((("at this point in " if ly.get("same_date") else "") + ly["name"]) if mon else
                "this time last year" if ly.get("same_date") else str(ly["year"]))
        diff = s["books"] - ly["books"]
        total += [("gap", 20), ("gold", f"The same as {when}" if diff == 0 else
                                f"{plural(abs(diff), 'book')} {'more' if diff > 0 else 'fewer'} than {when}")]
        pd = (s.get("pages") or 0) - (ly.get("pages") or 0)
        total.append(("dim", f"{ly['books']} then" + (f" · {'+' if pd >= 0 else '−'}{abs(pd):,} pages"
                                                      if ly.get("pages") and s.get("pages") else "")))
    out.append(("total", total))
    if not mon:
        tied = s["busiest"].get("tied") or [s["busiest"]["month"]]
        out.append(("months", [("k", "Month by month"),
                               ("head", f"{and_list(tied)} were your biggest months" if len(tied) > 1
                                else f"{tied[0]} was your biggest month"),
                               ("sub", f"{plural(s['busiest']['books'], 'book')}{' each' if len(tied) > 1 else ''}"),
                               ("months", s["months"], tied)]))
    if s.get("genres") and (not mon or s["books"] > 1):
        g = s["genres"]
        blocks = [("k", "Your top genre"), ("big", g[0]["name"], 130),
                  ("gold", f"{plural(g[0]['books'], 'book')} of {s['books']}"), ("gap", 20)]
        blocks += [("sub", f"{i}. {x['name']} · {x['books']}") for i, x in enumerate(g[1:], 2)]
        if s.get("moods"):
            blocks += [("gap", 20), ("sub", f"Your books felt {and_list(m.lower() for m in s['moods'])}.")]
        out.append(("genre", blocks))
    ta = s.get("top_author")
    if ta and ta["books"] > 1:
        out.append(("author", [("k", "Your most-read author"), ("big", ta["name"], 120),
                               ("sub", f"{plural(ta['books'], 'book')}, out of {plural(s['authors'], 'author')} "
                                       "you read"), ("gap", 30), ("covers", ta.get("covers") or [])]))
    if s.get("favorites"):
        blocks = [("k", "Your favorites")]
        blocks += [("row", f["cover"], str(i), f["title"], f"{f['rating']:g} out of 5" if f.get("rating") else "")
                   for i, f in enumerate(s["favorites"], 1)]
        if s.get("average"):
            blocks.append(("sub", f"Average rating {s['average']:g} · {plural(s['five_stars'], 'five-star book')}"))
        out.append(("favorites", blocks))
    if not mon or s["books"] > 2:
        rows = [(k, b, line) for k, b, line in (
            ("Longest", s.get("longest"), lambda b: f"{b['pages']:,} pages"),
            ("Quickest", s.get("fastest"), lambda b: f"Read in {plural(b['days'], 'day')}"),
            ("Oldest", s.get("oldest"), lambda b: f"Published {b['year']}")) if b]
        out.append(("records", [("k", "Records")] + [("row", b["cover"], k, b["title"], line(b))
                                                      for k, b, line in rows]))
    if not mon and s.get("first") and s.get("last") and s["books"] > 1:
        now = date.today().year
        out.append(("bookends", [("k", "Bookends"), ("sub", "You started the year with"),
                                 ("row", s["first"]["cover"], "", s["first"]["title"], ""), ("gap", 20),
                                 ("sub", "and most recently finished" if year == now else "and ended it with"),
                                 ("row", s["last"]["cover"], "", s["last"]["title"], "")]))
    stats = [(str(s["books"]), "book" if s["books"] == 1 else "books")]
    stats += [(f"{s['pages']:,}", "pages")] if s.get("pages") else []
    stats += [(str(s["hours"]), "hours")] if s.get("hours") else []
    stats += [(f"{s['average']:g}", "avg rating")] if s.get("average") else []
    out.append(("wall", [("k", f"{s.get('name') or year} in books"), ("wall", s.get("covers") or []), ("gap", 20),
                         ("stats", stats)]))
    return out


def urls(blocks):
    """The covers a page shows, to fetch before drawing it."""
    out = []
    for b in blocks:
        if b[0] in ("covers", "wall"):
            out += [u for u in b[1] if u]
        elif b[0] == "row" and b[1]:
            out.append(b[1])
    return out


def _rgb(hexs):
    return tuple(int(hexs[i:i + 2], 16) for i in (1, 3, 5))


def background(index):
    """The page's 160° gradient, light top left to dark bottom right."""
    a, b = (Image.new("RGBA", (W, H), _rgb(c) + (255,)) for c in BG[index % len(BG)])
    down = Image.linear_gradient("L").resize((W, H), Image.BICUBIC)            # mostly down, a little across
    across = Image.linear_gradient("L").rotate(90).transpose(Image.FLIP_LEFT_RIGHT).resize((W, H), Image.BICUBIC)
    return Image.composite(b, a, Image.blend(down, across, 0.3))


def _tile(img, data, x, y, w, h, radius=14, blank=None):
    if data:
        try:
            t = ImageOps.fit(Image.open(io.BytesIO(data)).convert("RGB"), (w, h), Image.LANCZOS)
            m = Image.new("L", (w, h), 0)
            ImageDraw.Draw(m).rounded_rectangle([0, 0, w - 1, h - 1], radius, fill=255)
            img.paste(t, (x, y), m)
            return
        except Exception:                              # a cover that won't open: a blank tile in its place
            pass
    (blank or ImageDraw.Draw(img)).rounded_rectangle([x, y, x + w - 1, y + h - 1], radius, fill=(255, 255, 255, 26))


def render(blocks, index=0, images=None):
    """One page as a PNG: blocks laid out down the page, centred in the space above the sign."""
    images, img = images or {}, background(index)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d, width = ImageDraw.Draw(layer), W - 2 * PAD
    steps = []                                           # (height, draw at y)

    def text(lines, f, fill, lh, after):
        def draw(y):
            for i, ln in enumerate(lines):
                d.text((PAD, y + i * lh), ln, font=f, fill=fill)
        steps.append((len(lines) * lh + after, draw))

    for b in blocks:
        kind = b[0]
        if kind == "k":
            text([b[1].upper()], font(34, "Medium", mono=True), (255, 255, 255, 195), 44, 26)
        elif kind == "big":
            size = b[2]
            while size > 60:
                f = font(size, "Bold")
                lines = wrap(d, b[1], f, width, 3)
                if all(d.textlength(w, font=f) <= width for w in b[1].split()) and not lines[-1].endswith("…"):
                    break
                size -= 6
            text(lines, f, WHITE + (255,), int(size * 1.02), 34)
        elif kind == "head":
            text(wrap(d, b[1], font(76, "Bold"), width, 3), font(76, "Bold"), WHITE + (255,), 84, 30)
        elif kind == "gold":
            text(wrap(d, b[1], font(52, "Bold"), width, 2), font(52, "Bold"), GOLD + (255,), 64, 10)
        elif kind == "sub":
            text(wrap(d, b[1], font(46, "Regular"), width, 3), font(46, "Regular"), (255, 255, 255, 235), 60, 12)
        elif kind == "dim":
            text(wrap(d, b[1], font(40, "Regular"), width, 2), font(40, "Regular"), (255, 255, 255, 175), 52, 8)
        elif kind == "gap":
            steps.append((b[1], lambda y: None))
        elif kind == "covers":
            us, w, gap = b[1], 200, 26
            per = max(1, (width + gap) // (w + gap))
            rows = -(-len(us) // per) if us else 0

            def draw(y, us=us, w=w, gap=gap, per=per):
                for i, u in enumerate(us):
                    r, c = divmod(i, per)
                    _tile(img, images.get(u), PAD + c * (w + gap), y + r * (int(w * 1.5) + gap), w, int(w * 1.5),
                          blank=d)
            steps.append((rows * (int(w * 1.5) + gap), draw))
        elif kind == "row":
            _, u, label, title, line = b
            tf, lf, sf = font(50, "Bold"), font(30, "Medium", mono=True), font(40, "Regular")
            tl = wrap(d, title, tf, width - 200, 2)

            def draw(y, u=u, label=label, tl=tl, line=line, tf=tf, lf=lf, sf=sf):
                _tile(img, images.get(u), PAD, y, 150, 225, 12, blank=d)
                ty = y + 225 // 2 - (len(tl) * 58 + (40 if label else 0) + (50 if line else 0)) // 2
                if label:
                    d.text((PAD + 190, ty), label.upper(), font=lf, fill=(255, 255, 255, 180))
                    ty += 40
                for i, ln in enumerate(tl):
                    d.text((PAD + 190, ty + i * 58), ln, font=tf, fill=WHITE + (255,))
                if line:
                    d.text((PAD + 190, ty + len(tl) * 58 + 4), line, font=sf, fill=(255, 255, 255, 220))
            steps.append((255, draw))
        elif kind == "months":
            vals, best = b[1], b[2]
            top = max(1, *vals)

            def draw(y, vals=vals, best=best, top=top):
                bw = (width - 11 * 10) / 12
                base = y + 420
                for i, v in enumerate(vals):
                    x0 = PAD + i * (bw + 10)
                    h_ = max(6, v / top * 400) if v else 4
                    lead = v and MONTHS[i] in best
                    fill = GOLD + (255,) if v and lead else GOLD + (160,) if v else (255, 255, 255, 64)
                    d.rounded_rectangle([x0, base - h_, x0 + bw, base], 8, fill=fill)
                    if lead:
                        d.text((x0 + bw / 2, base - h_ - 12), str(v), font=font(36, "Bold", mono=True),
                               fill=WHITE + (255,), anchor="ms")
                    d.text((x0 + bw / 2, base + 46), MONTHS[i][0], font=font(30, "Regular", mono=True),
                           fill=(255, 255, 255, 180), anchor="ms")
                d.line([PAD, base, PAD + width, base], fill=(255, 255, 255, 90), width=2)
            steps.append((480, draw))
        elif kind == "wall":
            from .sharecard import cover_grid
            us = b[1][:150]
            if us:
                cols, rows, cw, ch, gap = cover_grid(len(us), width, 1000)

                def draw(y, us=us, cols=cols, cw=cw, ch=ch, gap=gap):
                    for i, u in enumerate(us):
                        r, c = divmod(i, cols)
                        _tile(img, images.get(u), PAD + c * (cw + gap), y + r * (ch + gap), cw, ch, max(3, cw // 16),
                              blank=d)
                steps.append((rows * (ch + gap), draw))
        elif kind == "stats":
            stats = b[1]

            def draw(y, stats=stats):
                x = PAD
                for n, label in stats:
                    nf = font(72, "Bold")
                    d.text((x, y), n, font=nf, fill=GOLD + (255,))
                    d.text((x, y + 86), label, font=font(34, "Regular"), fill=(255, 255, 255, 210))
                    x += max(d.textlength(n, font=nf), d.textlength(label, font=font(34, "Regular"))) + 60
            steps.append((140, draw))
    room_top, room_bottom = 140, H - 190
    y = max(room_top, room_top + (room_bottom - room_top - sum(h for h, _ in steps)) // 2)
    for h_, draw in steps:
        if y + h_ > room_bottom + 40:
            break                                        # a very long page keeps what fits
        draw(y)
        y += h_
    img.alpha_composite(layer)
    sign(img)
    out = io.BytesIO()
    img.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()
