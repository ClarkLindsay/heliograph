"""HTML emails in Heliograph's look, readable in light and dark mail apps.

Mail apps are not browsers, so this keeps to what they all draw: tables for layout, inline styles, a solid colour under
every gradient (Outlook on Windows ignores gradients), and pictures that degrade to their alt text. Light colours are
the default; a prefers-color-scheme block (Apple Mail, iOS, Outlook.com via data-ogsc, Proton, Thunderbird) swaps in
the app's dark theme. Apps that recolour on their own (Gmail's dark mode) are given colours that survive inverting:
the header band and badges carry white text on saturated colour, and nothing relies on a background to be legible.

The app icon goes with the message as an inline (cid:) picture, so it shows without "load remote images". Book
covers are links to Hardcover's images, so a mail app that blocks remote pictures shows a lettered tile in their place.
"""
from html import escape
from pathlib import Path
from string import Template

LOGO = Path(__file__).with_name("apple-touch-icon.png")
LOGO_CID = "heliograph-logo"
PAGE = Template(Path(__file__).with_name("email_page.html").read_text(encoding="utf-8"))   # the frame

FONT = "'Space Grotesk',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
LIGHT = {"bg": "#eef0f4", "card": "#fbfbfd", "fg": "#191c22", "mut": "#5f6672", "line": "#dde1e8",
         "track": "#e3e7ee", "acc": "#2563ff"}
DARK = {"bg": "#0c0f16", "card": "#161b27", "fg": "#f4f6ff", "mut": "#99a3bd", "line": "#283044",
        "track": "#1d2335", "acc": "#4d9fff"}
GRAD = "linear-gradient(135deg,#2f6bff 0%,#7c3aed 55%,#c026d3 100%)"
GRAD_SOLID = "#5b3df0"                       # what Outlook on Windows shows instead of the gradient
STAR = "#f59e0b"
BADGES = {"problem": ("#b45309", "⚠ Needs you"), "fixed": ("#15803d", "✓ Fixed"),
          "test": ("#2563ff", "✓ Test"), "digest": ("#7c3aed", "Weekly digest")}


def e(text):
    return escape(str(text if text is not None else ""), quote=True)


def _dark_css():
    d = DARK
    rules = (f".hg-bg{{background:{d['bg']}!important}}"
             f".hg-card{{background:{d['card']}!important;border-color:{d['line']}!important}}"
             f".hg-fg{{color:{d['fg']}!important}}.hg-mut{{color:{d['mut']}!important}}"
             f".hg-line{{border-color:{d['line']}!important}}.hg-track{{background:{d['track']}!important}}"
             f".hg-tile{{background:{d['track']}!important}}.hg-acc{{color:{d['acc']}!important}}")
    ogsc = "".join(f"[data-ogsc] {r}}}" for r in rules.split("}") if r)       # Outlook.com's dark mode
    return f"@media (prefers-color-scheme:dark){{{rules}}}{ogsc}"


def page(kicker, title, body, level="digest"):
    """A whole email: the gradient header with the icon, a badge, a title, then body (HTML) on a card."""
    c = LIGHT
    colour, label = BADGES.get(level, BADGES["digest"])
    return PAGE.substitute(title=e(title), kicker=e(kicker), dark_css=_dark_css(), bg=c["bg"], card=c["card"],
                           line=c["line"], fg=c["fg"], mut=c["mut"], grad_solid=GRAD_SOLID, grad=GRAD,
                           logo_cid=LOGO_CID, font=FONT, badge=colour, label=e(label), body=body)


def para(text):
    """Plain text as paragraphs: blank lines split them, single newlines become line breaks."""
    out = []
    for block in str(text or "").split("\n\n"):
        if block.strip():
            out.append(f'<p class="hg-fg" style="margin:0 0 12px;color:{LIGHT["fg"]}">'
                       + "<br>".join(e(x) for x in block.split("\n")) + "</p>")
    return "".join(out)


def heading(text):
    return (f'<h2 class="hg-mut" style="margin:22px 0 10px;font-size:13px;letter-spacing:1.2px;'
            'text-transform:uppercase;'
            f'color:{LIGHT["mut"]};font-weight:700">{e(text)}</h2>')


def tiles(items):
    """A row of big numbers: [(number, label), ...]."""
    cells = "".join(
        f'<td class="hg-tilecell" width="{100 // len(items)}%" style="padding:0 4px;vertical-align:top">'
        f'<div class="hg-tile" style="background:{LIGHT["track"]};border-radius:12px;padding:12px 14px">'
        f'<div class="hg-fg" style="font-size:26px;font-weight:700;line-height:1.1;color:{LIGHT["fg"]}">{e(n)}</div>'
        f'<div class="hg-mut" style="font-size:12px;color:{LIGHT["mut"]};margin-top:3px">{e(label)}</div></div></td>'
        for n, label in items)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:6px -4px 4px;width:calc(100% + 8px)"><tr>{cells}</tr></table>')


def bar(percent):
    """A progress bar in the app's gradient, on the track colour."""
    p = max(0, min(100, int(round(percent or 0))))
    fill = (f'<td width="{p}%" bgcolor="{GRAD_SOLID}" style="background:{GRAD_SOLID};background-image:{GRAD};'
            f'height:8px;font-size:0;line-height:0;border-radius:6px">&nbsp;</td>') if p else ""
    rest = (f'<td class="hg-track" bgcolor="{LIGHT["track"]}" style="background:{LIGHT["track"]};height:8px;'
            f'font-size:0;line-height:0">&nbsp;</td>') if p < 100 else ""
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="hg-track" '
            f'style="background:{LIGHT["track"]};border-radius:6px;border-collapse:separate;overflow:hidden">'
            f'<tr>{fill}{rest}</tr></table>')


def cover(url, title, w=46, h=69):
    """The book's cover, or a lettered tile in the gradient when there's none (or pictures are blocked)."""
    letter = e((str(title or "?").strip() or "?")[0].upper())
    if url:
        return (f'<img src="{e(url)}" width="{w}" height="{h}" alt="{letter}" style="display:block;width:{w}px;'
                f'height:{h}px;border-radius:5px;object-fit:cover;background:{GRAD_SOLID};color:#ffffff;'
                f'font:700 20px {FONT};text-align:center;line-height:{h}px">')
    return (f'<div style="width:{w}px;height:{h}px;border-radius:5px;background:{GRAD_SOLID};background-image:{GRAD};'
            f'color:#ffffff;font:700 20px {FONT};text-align:center;line-height:{h}px">{letter}</div>')


def book_row(url, title, sub, extra=""):
    """A cover with the title, a muted line under it, and anything else (a bar, stars) below."""
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            'style="margin:0 0 12px">'
            f'<tr><td width="58" style="vertical-align:top;padding-right:12px">{cover(url, title)}</td>'
            f'<td style="vertical-align:middle"><div class="hg-fg" style="font-weight:700;color:{LIGHT["fg"]};'
            f'font-size:15px;line-height:1.3">{e(title)}</div>'
            + (f'<div class="hg-mut" style="color:{LIGHT["mut"]};font-size:13px;margin-top:2px">{sub}</div>'
               if sub else "")
            + (f'<div style="margin-top:7px">{extra}</div>' if extra else "") + "</td></tr></table>")


def stars(rating):
    return (f'<span style="color:{STAR};font-weight:700">★ {e(f"{rating:g}")}</span>') if rating else ""


def chips(items):
    """Small rounded labels: [(text, count), ...]."""
    return "".join(f'<span class="hg-tile hg-fg" style="display:inline-block;background:{LIGHT["track"]};'
                   f'color:{LIGHT["fg"]};border-radius:999px;padding:4px 11px;margin:0 6px 6px 0;font-size:13px">'
                   f'{e(t)} <b>{e(n)}</b></span>' for t, n in items)


def callout(text, good):
    colour = "#15803d" if good else "#b45309"
    return (f'<div style="border-left:4px solid {colour};padding:9px 13px;margin:6px 0;border-radius:6px;'
            f'background:{colour}1a"><span class="hg-fg" style="color:{LIGHT["fg"]}">{text}</span></div>')


def alert(title, message, level):
    """A problem, a fix or the test message."""
    kicker = {"problem": "Something needs you", "fixed": "All clear", "test": "Alerts are working"}.get(level, "Alert")
    return page(kicker, title, para(message), level)
