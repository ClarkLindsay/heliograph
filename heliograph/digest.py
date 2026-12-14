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
SLUGS = "query($ids: [Int!]) { books(where: {id: {_in: $ids}}) { id slug } }"
BOOK_URL = "https://hardcover.app/books/"
# your progress updates this week: each one has the page you were on before and after
PROGRESS = """query($u: Int!, $since: timestamptz!) { reading_journals(where: {user_id: {_eq: $u},
  event: {_eq: "progress_updated"}, action_at: {_gte: $since}}, order_by: {action_at: asc}, limit: 2000) {
  metadata } }"""


def pages_read(rows):
    """Pages read, from progress updates: every step forward counts (a step back, such as starting a reread, doesn't),
    whether or not the book was finished. Updates without pages (some audiobooks) add nothing."""
    total = 0
    for r in rows:
        m = r.get("metadata") or {}
        a, b = m.get("progress_pages_was"), m.get("progress_pages")
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(b, bool):
            total += max(0, b - a)
        elif isinstance(m.get("pages_delta"), (int, float)):
            total += max(0, m["pages_delta"])
    return int(total)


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
    d = {"start": start, "end": today, "finished": None, "reading": [], "goal": None, "pages": None}
    try:
        hc = engine.hc()
        rows = hc._q(wrapped.READS_QUERY, {"u": hc.user_id, "a": start.isoformat(),
                                           "b": today.isoformat()})["user_book_reads"]
        d["finished"] = sorted((wrapped.entry(r) for r in rows), key=lambda r: r["finished"] or "")
    except Exception as e:
        engine.log.warning("Weekly digest: couldn't read your finished books from Hardcover: %s", e)
    try:                                                   # from the start of the week's first day, where you are
        since = datetime.combine(start, datetime.min.time()).astimezone().isoformat()
        d["pages"] = pages_read(hc._q(PROGRESS, {"u": hc.user_id, "since": since})["reading_journals"])
    except Exception as e:
        engine.log.warning("Weekly digest: couldn't read your progress from Hardcover: %s", e)
    d["reading"] = sorted(engine.state.books(status="reading"), key=lambda b: -(b.percent or 0))[:8]
    d["slugs"] = {}                                        # book id -> Hardcover slug, so each book links there
    ids = [b.book_id for b in d["reading"] if b.book_id]
    if ids:
        try:
            d["slugs"] = {r["id"]: r["slug"] for r in engine.hc()._q(SLUGS, {"ids": ids})["books"] if r.get("slug")}
        except Exception as e:
            engine.log.debug("Weekly digest: no links for the books you're reading (%s)", e)
    for r in d["finished"] or []:
        if r.get("slug"):
            d["slugs"][r["book_id"]] = r["slug"]
    d["app"] = alerts.app_url(engine)
    try:
        g = engine.reading_goal()
        if g and g.get("goal"):
            d["goal"] = g
    except Exception as e:
        engine.log.debug("Weekly digest: no goal (%s)", e)
    since = time.mktime(start.timetuple())
    hist = engine.state.history_since(since)
    labels = {p.key: p.label for p in engine.providers}
    d["homes"] = {}
    for p in engine.providers:
        try:
            d["homes"][p.label] = p.home_url()
        except Exception:
            pass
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
    if d.get("pages") is not None:
        lines.append(f"Pages read: {d['pages']:,}")
    if d["reading"]:
        lines += ["", "Reading now:"]
        lines += [f"• {b.title}" + (f" — {b.percent}%" if b.percent is not None else "") for b in d["reading"]]
    if d["goal"]:
        lines += ["", _goal_line(d["goal"])]
    total = sum(d["sent"].values())
    lines.append("")
    by = ", ".join(f"{k} {v}" for k, v in d["sent"].most_common())
    lines.append(f"Sent to your services this week: {total} update(s) ({by})" if total
                 else "Sent to your services this week: nothing")
    if d["failing"]:
        lines.append(f"Failures this week: {d['failing']} book(s); open the Books page in Heliograph for details.")
    lines.append("Needs you: " + ("; ".join(d["needs"]) if d["needs"] else "nothing"))
    return f"{d['range']}\n\n" + "\n".join(lines)


def html(d):
    """The digest as an email in Heliograph's look (emailhtml)."""
    H, finished, app = emailhtml, d["finished"], d.get("app")
    slugs = d.get("slugs") or {}

    def book_url(book_id):
        return BOOK_URL + slugs[book_id] if book_id in slugs else None

    pages = d.get("pages")
    total = sum(d["sent"].values())
    out = [H.tiles([(len(finished) if finished is not None else "–", "finished"),
                    (f"{pages:,}" if pages is not None else "–", "pages read"),
                    (total, "update sent" if total == 1 else "updates sent")])]
    out.append(H.heading("Finished this week"))
    if finished is None:
        out.append(H.para("Hardcover couldn't be reached, so this week's finished books are missing."))
    elif not finished:
        out.append(H.para("Nothing finished this week."))
    for r in finished or []:
        sub = H.e(", ".join(r["authors"])) if r["authors"] else ""
        out.append(H.book_row(r.get("cover"), r["title"], sub, H.stars(r["rating"]), book_url(r.get("book_id"))))
    if d["reading"]:
        out.append(H.heading("Reading now"))
        for b in d["reading"]:
            pct = b.percent
            sub = H.e(", ".join(b.authors)) if getattr(b, "authors", None) else ""
            extra = (H.bar(pct) + f'<div class="hg-mut" style="color:{H.LIGHT["mut"]};font-size:12px;margin-top:4px">'
                     f"{pct}%</div>") if pct is not None else ""
            out.append(H.book_row(getattr(b, "cover", None), b.title, sub, extra, book_url(b.book_id)))
    if d["goal"]:
        g = d["goal"]
        out.append(H.heading(g["title"], H.go(app, "tab=reading")))
        out.append(f'<div class="hg-fg" style="font-size:15px;margin-bottom:8px;color:{H.LIGHT["fg"]}">'
                   f'<b>{g["progress"]:,}</b> of {g["goal"]:,}</div>')
        out.append(H.bar(100 * g["progress"] / g["goal"]))
        out.append(f'<div class="hg-mut" style="color:{H.LIGHT["mut"]};font-size:13px;margin-top:6px">'
                   f'{H.e(g["pace"])}</div>')
    out.append(H.heading("Sent to your services", H.go(app, "tab=tools&sub=log")))
    homes = d.get("homes") or {}
    out.append(H.chips([(k, n, homes.get(k)) for k, n in d["sent"].most_common()]) if total
               else H.para("Nothing needed sending."))
    if d["failing"]:
        out.append(H.callout(f"{d['failing']} book(s) failed to sync this week. The Books page in Heliograph has "
                             "the details.", good=False, href=H.go(app, "tab=books")))
    out.append(H.callout("Needs you: " + H.e("; ".join(d["needs"])), good=False, href=H.go(app)) if d["needs"]
               else H.callout("Nothing needs you. Everything is in step.", good=True))
    return H.page(d["range"], d["title"], "".join(out), "digest", app)


def compose(engine, today=None):
    """(title, message) for the 7 days up to today."""
    d = build(engine, today)
    return d["title"], text(d)


def maybe_send(engine, now=None):
    """Send this week's digest if it's due. True if it went out."""
    cfg, now = engine.config["alerts"], now or datetime.now()
    if not due(cfg, engine.state, now) or not alerts.channels(cfg, "digest", engine.state):
        return False
    d = build(engine, now.date())
    res = alerts.send(cfg, d["title"], text(d), level="digest", html=html(d), state=engine.state)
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
    return alerts.send(engine.config["alerts"], d["title"], text(d), level="digest", html=html(d), state=engine.state)
