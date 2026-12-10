"""The weekly digest: your week in books, by the alert channels (Settings → Alerts → Weekly digest).

Books finished (from Hardcover), what you're reading, your goal's pace, what went to each service and anything that
needs you. It goes out at the first sync after 6 pm on the day you pick, once a week.
"""
import time
from collections import Counter
from datetime import date, datetime, timedelta

from . import alerts, emailhtml, wrapped

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
SEND_HOUR = 18
SENT_KEY = "digest_sent"
SENDS = ("status", "progress", "rating", "review", "dates")       # history kinds that are updates sent to a service


def due(cfg, state, now=None):
    """True when the digest is on, it's the chosen day, after 6 pm, and this week's hasn't gone yet."""
    now = now or datetime.now()
    if not cfg.get("weekly_digest"):
        return False
    day = DAYS.index(cfg.get("digest_day") or "sunday") if (cfg.get("digest_day") or "sunday") in DAYS else 6
    if now.weekday() != day or now.hour < SEND_HOUR:
        return False
    return state.get(SENT_KEY) != now.date().isoformat()


def _stars(r):
    return f" ★{r:g}" if r else ""


def build(engine, today=None):
    """What the digest says, as data: the text and HTML versions are both drawn from it."""
    today = today or date.today()
    start = today - timedelta(days=6)
    d = {"start": start, "end": today, "finished": None, "reading": [], "goal": None}
    try:
        hc = engine.hc()
        rows = hc._q(wrapped.READS_QUERY, {"u": hc.user_id, "a": start.isoformat(),
                                           "b": today.isoformat()})["user_book_reads"]
        d["finished"] = sorted((wrapped.entry(r) for r in rows), key=lambda r: r["finished"] or "")
    except Exception as e:
        engine.log.warning("Weekly digest: couldn't read your finished books from Hardcover: %s", e)
    d["reading"] = sorted(engine.state.books(status="reading"), key=lambda b: -(b.percent or 0))[:8]
    try:
        g = engine.reading_goal()
        if g and g.get("goal"):
            d["goal"] = g
    except Exception as e:
        engine.log.debug("Weekly digest: no goal (%s)", e)
    since = time.mktime(start.timetuple())
    hist = engine.state.history_since(since)
    labels = {p.key: p.label for p in engine.providers}
    d["sent"] = Counter(labels.get(h["service"], h["service"]) for h in hist
                        if h["kind"] in SENDS and h["at"] >= since)
    d["failing"] = len({(h["ub_id"], h["service"]) for h in hist if h["kind"] in ("error", "login")})
    d["needs"] = [a["title"] for a in alerts.active(engine)]
    n = len(d["finished"] or [])
    d["title"] = f"Your week in books: {n} finished" if d["finished"] is not None else "Your week in books"
    d["range"] = f"{start:%b} {start.day} – {today:%b} {today.day}"
    return d


def _goal_line(g):
    done = g["pace"].startswith(("Goal reached", "Ended"))             # those already give the numbers
    count = "" if done else f"{g['progress']:,} of {g['goal']:,}. "
    return f"{g['title']}: {count}{g['pace']}."


def text(d):
    """The plain-text digest (ntfy, webhooks, and mail apps that show text)."""
    lines, finished = [], d["finished"]
    if finished is None:
        lines.append("Finished: (Hardcover couldn't be reached)")
    elif finished:
        lines.append(f"Finished: {len(finished)}")
        lines += [f"• {r['title']}" + (f" by {', '.join(r['authors'])}" if r["authors"] else "") + _stars(r["rating"])
                  for r in finished]
    else:
        lines.append("Finished: none this week")
    if d["reading"]:
        lines += ["", "Reading now:"]
        lines += [f"• {b.title}" + (f" — {b.percent}%" if b.percent is not None else "") for b in d["reading"]]
    if d["goal"]:
        lines += ["", _goal_line(d["goal"])]
    total = sum(d["sent"].values())
    lines.append("")
    by = ", ".join(f"{k} {v}" for k, v in d["sent"].most_common())
    lines.append(f"Synced this week: {total} update(s) ({by})" if total else "Synced this week: nothing to send")
    if d["failing"]:
        lines.append(f"Failures this week: {d['failing']} book(s); open the Books page in Heliograph for details.")
    lines.append("Needs you: " + ("; ".join(d["needs"]) if d["needs"] else "nothing"))
    return f"{d['range']}\n\n" + "\n".join(lines)


def html(d):
    """The digest as an email in Heliograph's look (emailhtml)."""
    H, finished = emailhtml, d["finished"]
    pages = sum(r["pages"] or 0 for r in finished or [])
    total = sum(d["sent"].values())
    out = [H.tiles([(len(finished) if finished is not None else "–", "finished"),
                    (f"{pages:,}" if pages else "–", "pages read"), (total, "updates synced")])]
    out.append(H.heading("Finished this week"))
    if finished is None:
        out.append(H.para("Hardcover couldn't be reached, so this week's finished books are missing."))
    elif not finished:
        out.append(H.para("Nothing finished this week."))
    for r in finished or []:
        sub = H.e(", ".join(r["authors"])) if r["authors"] else ""
        out.append(H.book_row(r.get("cover"), r["title"], sub, H.stars(r["rating"])))
    if d["reading"]:
        out.append(H.heading("Reading now"))
        for b in d["reading"]:
            pct = b.percent
            sub = H.e(", ".join(b.authors)) if getattr(b, "authors", None) else ""
            extra = (H.bar(pct) + f'<div class="hg-mut" style="color:{H.LIGHT["mut"]};font-size:12px;margin-top:4px">'
                     f"{pct}%</div>") if pct is not None else ""
            out.append(H.book_row(getattr(b, "cover", None), b.title, sub, extra))
    if d["goal"]:
        g = d["goal"]
        out.append(H.heading(g["title"]))
        out.append(f'<div class="hg-fg" style="font-size:15px;margin-bottom:8px;color:{H.LIGHT["fg"]}">'
                   f'<b>{g["progress"]:,}</b> of {g["goal"]:,}</div>')
        out.append(H.bar(100 * g["progress"] / g["goal"]))
        out.append(f'<div class="hg-mut" style="color:{H.LIGHT["mut"]};font-size:13px;margin-top:6px">'
                   f'{H.e(g["pace"])}</div>')
    out.append(H.heading("Synced this week"))
    out.append(H.chips(d["sent"].most_common()) if total else H.para("Nothing needed sending."))
    if d["failing"]:
        out.append(H.callout(f"{d['failing']} book(s) failed to sync this week. Open the Books page in Heliograph "
                             "for details.", good=False))
    out.append(H.callout("Needs you: " + H.e("; ".join(d["needs"])), good=False) if d["needs"]
               else H.callout("Nothing needs you. Everything is in step.", good=True))
    return H.page(d["range"], d["title"], "".join(out), "digest")


def compose(engine, today=None):
    """(title, message) for the 7 days up to today."""
    d = build(engine, today)
    return d["title"], text(d)


def maybe_send(engine, now=None):
    """Send this week's digest if it's due. True if it went out."""
    cfg, now = engine.config["alerts"], now or datetime.now()
    if not due(cfg, engine.state, now) or not alerts.channels(cfg, "digest"):
        return False
    d = build(engine, now.date())
    res = alerts.send(cfg, d["title"], text(d), level="digest", html=html(d))
    for name, err in res.items():
        if err:
            engine.log.warning("Weekly digest: couldn't send by %s: %s", name, err)
    if any(err is None for err in res.values()):
        engine.state.set(SENT_KEY, now.date().isoformat())
        engine.log.info("Weekly digest sent (%s)", ", ".join(k for k, v in res.items() if v is None))
        return True
    return False


def send_now(engine):
    """The Send-the-digest-now button: {channel: error or None}."""
    d = build(engine)
    return alerts.send(engine.config["alerts"], d["title"], text(d), level="digest", html=html(d))
