"""The weekly digest: your week in books, by the alert channels (Settings → Alerts → Weekly digest).

Books finished (from Hardcover), what you're reading, your goal's pace, what went to each service and anything that
needs you. It goes out at the first sync after 6 pm on the day you pick, once a week.
"""
import time
from collections import Counter
from datetime import date, datetime, timedelta

from . import alerts, wrapped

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


def compose(engine, today=None):
    """(title, message) for the 7 days up to today."""
    today = today or date.today()
    start = today - timedelta(days=6)
    lines, finished = [], None
    try:
        hc = engine.hc()
        rows = hc._q(wrapped.READS_QUERY, {"u": hc.user_id, "a": start.isoformat(),
                                           "b": today.isoformat()})["user_book_reads"]
        finished = sorted((wrapped.entry(r) for r in rows), key=lambda r: r["finished"] or "")
    except Exception as e:
        engine.log.warning("Weekly digest: couldn't read your finished books from Hardcover: %s", e)
    if finished is None:
        lines.append("Finished: (Hardcover couldn't be reached)")
    elif finished:
        lines.append(f"Finished: {len(finished)}")
        lines += [f"• {r['title']}" + (f" by {', '.join(r['authors'])}" if r["authors"] else "") + _stars(r["rating"])
                  for r in finished]
    else:
        lines.append("Finished: none this week")
    reading = engine.state.books(status="reading")
    if reading:
        lines += ["", "Reading now:"]
        for b in sorted(reading, key=lambda b: -(b.percent or 0))[:8]:
            lines.append(f"• {b.title}" + (f" — {b.percent}%" if b.percent is not None else ""))
    try:
        g = engine.reading_goal()
        if g and g.get("goal"):
            done = g["pace"].startswith(("Goal reached", "Ended"))     # those already give the numbers
            count = "" if done else f"{g['progress']:,} of {g['goal']:,}. "
            lines += ["", f"{g['title']}: {count}{g['pace']}."]
    except Exception as e:
        engine.log.debug("Weekly digest: no goal (%s)", e)
    since = time.mktime(start.timetuple())
    hist = engine.state.history_since(since)
    labels = {p.key: p.label for p in engine.providers}
    sent = Counter(labels.get(h["service"], h["service"]) for h in hist if h["kind"] in SENDS and h["at"] >= since)
    total = sum(sent.values())
    lines.append("")
    by = ", ".join(f"{k} {v}" for k, v in sent.most_common())
    lines.append(f"Synced this week: {total} update(s) ({by})" if total else "Synced this week: nothing to send")
    failing = {(h["ub_id"], h["service"]) for h in hist if h["kind"] in ("error", "login")}
    if failing:
        lines.append(f"Failures this week: {len(failing)} book(s); open the Books page in Heliograph for details.")
    open_ = alerts.active(engine)
    lines.append("Needs you: " + ("; ".join(a["title"] for a in open_) if open_ else "nothing"))
    n = len(finished or [])
    title = f"Your week in books: {n} finished" if finished is not None else "Your week in books"
    head = f"{start:%b} {start.day} – {today:%b} {today.day}"
    return title, f"{head}\n\n" + "\n".join(lines)


def maybe_send(engine, now=None):
    """Send this week's digest if it's due. True if it went out."""
    cfg, now = engine.config["alerts"], now or datetime.now()
    if not due(cfg, engine.state, now) or not alerts.channels(cfg):
        return False
    title, message = compose(engine, now.date())
    res = alerts.send(cfg, title, message, level="digest")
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
    title, message = compose(engine)
    return alerts.send(engine.config["alerts"], title, message, level="digest")
