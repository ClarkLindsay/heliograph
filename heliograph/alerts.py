"""Alerts: a message when something needs you, and another when it's fixed.

After each sync cycle, check() looks for problems:
- the sync itself failing (Hardcover unreachable, token rejected);
- a service whose login fails;
- books that keep failing on a service;
- books whose BookOrbit progress doesn't reach Hardcover.

A problem is sent once it has lasted Settings → Alerts → "after" minutes, so a blip that clears itself on the next
cycle never alerts. The "fixed" message goes out when it's gone. What was sent is kept in the state database, so a
restart never sends a false "fixed".

Delivery: this app's own notifications (push.py, on the devices where you turned them on), ntfy (a phone
notification), email (SMTP) and a webhook (JSON, which Slack and Discord accept as-is).
"""
import json
import smtplib
import ssl
import time
from email.message import EmailMessage
from urllib.parse import urlsplit, urlunsplit

import requests

from . import backup, emailhtml, push
from .providers.base import BotCheck

STATE_KEY = "alerts"
ADDRESS_KEY = "app_url"                       # where you last opened Heliograph (web.py keeps it)
AUTH_KEY = "auth_failed"
TITLES = 5                                    # books named in a "keep failing" alert


DEFAULT_FOR = {"push": "alerts"}                # the digest is a long read for a notification
USES = {"problem": "alerts", "fixed": "alerts", "digest": "digest"}    # the test goes to every channel


def app_url(engine):
    """Heliograph's address for links in emails: Settings → Alerts, else where you last opened it. None if unknown."""
    own = (engine.config["alerts"].get("app_url") or "").strip()
    if own.startswith(("https://", "http://")):
        return own.rstrip("/")
    return engine.state.get(ADDRESS_KEY) or None


def channels(cfg, use=None, state=None):
    """The delivery channels set up in this user's Alerts settings; with use ("alerts" or "digest"), only those whose
    "Use … for" setting includes it. A channel set to "off" is never used, tests included; its settings stay.
    state: where the devices with notifications on are kept."""
    out = []
    if state is not None and push.devices(state):
        out.append("push")
    if (cfg.get("ntfy_url") or "").strip():
        out.append("ntfy")
    if (cfg.get("webhook_url") or "").strip():
        out.append("webhook")
    if (cfg.get("email_to") or "").strip() and (cfg.get("smtp_host") or "").strip():
        out.append("email")
    wants = {c: cfg.get(f"{c}_for") or DEFAULT_FOR.get(c, "all") for c in out}
    return [c for c in out if wants[c] != "off" and (not use or wants[c] in ("all", use))]


NTFY = {"problem": (4, "warning"), "fixed": (3, "white_check_mark"), "test": (3, "white_check_mark"),
        "digest": (3, "books")}


def _ntfy(cfg, title, message, level, html=None):
    """ntfy's JSON publishing (so titles can hold any character): POST {topic, ...} to the server's root."""
    u = urlsplit(cfg["ntfy_url"].strip().rstrip("/"))
    base, _, topic = u.path.rpartition("/")
    if not topic or u.scheme not in ("http", "https"):
        raise ValueError("the ntfy URL needs a topic, like https://ntfy.sh/your-topic")
    headers = {"Authorization": f"Bearer {cfg['ntfy_token']}"} if cfg.get("ntfy_token") else {}
    r = requests.post(urlunsplit((u.scheme, u.netloc, base + "/", "", "")), timeout=20, headers=headers,
                      json={"topic": topic, "title": title, "message": message, "priority": NTFY[level][0],
                            "tags": [NTFY[level][1]]})
    if r.status_code >= 300:
        raise ValueError(f"ntfy answered {r.status_code}: {r.text[:200]}")


def _webhook(cfg, title, message, level, html=None):
    text = f"{title}\n{message}"
    r = requests.post(cfg["webhook_url"].strip(), timeout=20,
                      json={"title": title, "message": message, "level": level,
                            "text": text, "content": text[:1990]})          # Slack reads "text", Discord "content"
    if r.status_code >= 300:
        raise ValueError(f"the webhook answered {r.status_code}: {r.text[:200]}")


def _email(cfg, title, message, level, html=None):
    """Plain text for apps that want it, and the HTML version (emailhtml) with the app icon attached inline."""
    msg = EmailMessage()
    msg["Subject"] = f"Heliograph: {title}"
    msg["From"] = (cfg.get("smtp_from") or cfg.get("smtp_user") or cfg["email_to"]).strip()
    msg["To"] = cfg["email_to"].strip()
    msg.set_content(message + "\n\n(Sent by Heliograph. Settings → Alerts to change where these go.)\n")
    msg.add_alternative(html or emailhtml.alert(title, message, level), subtype="html")
    msg.get_payload()[1].add_related(emailhtml.LOGO.read_bytes(), "image", "png", cid=f"<{emailhtml.LOGO_CID}>",
                                     filename="heliograph.png", disposition="inline")
    host, port = cfg["smtp_host"].strip(), int(cfg.get("smtp_port") or 587)
    security = cfg.get("smtp_security") or "starttls"
    if security == "ssl":
        server = smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=20)
    with server:
        if security == "starttls":
            server.starttls(context=ssl.create_default_context())
        if cfg.get("smtp_user"):
            server.login(cfg["smtp_user"], cfg.get("smtp_password") or "")
        server.send_message(msg)


SENDERS = {"ntfy": _ntfy, "webhook": _webhook, "email": _email}


def send(cfg, title, message, fixed=False, level=None, html=None, state=None, tag=None, badge=None,
         only=None):
    """Send to every channel set up. {channel: None if sent, else the error}. level: problem, fixed, test or digest.
    html: the email's HTML version (built from title and message when not given). state, tag and badge are for
    notifications on your devices (push.send). only: just this channel, if it's on (its test button)."""
    out, level = {}, level or ("fixed" if fixed else "problem")
    for name in channels(cfg, USES.get(level), state):
        if only and name != only:
            continue
        try:
            if name == "push":
                push.send(state, title, message, "/?tab=reading" if level == "digest" else "/", tag or level, badge)
            else:
                SENDERS[name](cfg, title, message, level, html=html)
            out[name] = None
        except Exception as e:                    # one channel down never stops the others
            out[name] = str(e)[:300] or type(e).__name__
    return out


# ---- what counts as a problem
def auth_failures(state):
    try:
        return json.loads(state.get(AUTH_KEY) or "{}")
    except ValueError:
        return {}


def note_auth(state, key, error):
    """A service's login failed (error) or worked (None): remembered for check(), across restarts."""
    failed = auth_failures(state)
    if error:
        failed[key] = str(error)[:300]
        if isinstance(error, BotCheck):                   # not the login: says what to do instead
            failed[key] = {"check": str(error)[:300], "todo": error.todo}
    elif key not in failed:
        return
    else:
        del failed[key]
    state.set(AUTH_KEY, json.dumps(failed))


def problems(engine):
    """({key: (title, message)} for the problems now, {keys whose state isn't known yet}): unknown ones are carried
    over as they were, neither sent nor cleared."""
    cfg = engine.config["alerts"]
    out, unknown = {}, set()
    result = str(engine.status.get("result") or "")
    if result.startswith("error:"):
        out["cycle"] = ("Syncing has stopped",
                        f"The last sync failed: {result[6:].strip()[:300]}\nNothing goes to your services until this "
                        "is fixed. Check the Hardcover token in Settings, and that Hardcover is up.")
    late = backup.late(engine)
    if late:
        out["backup"] = ("Your Hardcover library isn't being backed up",
                         f"The daily backup has failed for a few days: {late}\nThe last good copy is kept. "
                         "Tools → Backup has more.")
    auth = auth_failures(engine.state)
    active = [p for p in engine.providers if p.enabled]
    for p in active:
        if isinstance(auth.get(p.key), dict):
            out[f"login:{p.key}"] = (f"{p.label}: browser check needed",
                                     f"{p.label} wants to see a real browser before it lets Heliograph in. "
                                     f"{auth[p.key].get('todo') or ''}\nUntil then, nothing goes to {p.label}. "
                                     "What's waiting is sent once it works again.")
        elif p.key in auth:
            out[f"login:{p.key}"] = (f"{p.label}: login failing",
                                     f"{p.label} rejected Heliograph's login: {auth[p.key]}\nNothing goes to "
                                     f"{p.label} until it works again. Settings → {p.label} → Test login.")
    if cfg.get("failing_books", True):
        for p in active:
            if f"login:{p.key}" in out:
                continue                              # those books fail because of the login: one alert is enough
            bad = [(ub, link) for ub, link in engine.state.links_for_service(p.key)
                   if link["error"] and not link["skip"]]
            if bad:
                names = []
                for ub, link in bad[:TITLES]:
                    b = engine.state.get_book(ub)
                    names.append(f"• {b.title if b else ub}: {link['error'][:150]}")
                more = f"\n…and {len(bad) - TITLES} more" if len(bad) > TITLES else ""
                out[f"books:{p.key}"] = (f"{p.label}: {len(bad)} book(s) keep failing",
                                         "\n".join(names) + more + "\nThey're retried every cycle. Open each one in "
                                         "Heliograph's Books page to see more.")
    stuck = getattr(engine, "bo_stuck", None)
    if stuck is None:
        unknown.add("bookorbit:stuck")
    elif stuck:
        titles = ", ".join(f"“{s.get('title') or '?'}”" for s in stuck[:TITLES])
        out["bookorbit:stuck"] = (f"BookOrbit: progress isn't reaching Hardcover ({len(stuck)} book(s))",
                                  f"{titles}{' and more' if len(stuck) > TITLES else ''}: BookOrbit says it sent "
                                  "their progress to Hardcover, but Hardcover doesn't have it. The Dashboard shows "
                                  "what to do.")
    return out, unknown


def load(state):
    try:
        return json.loads(state.get(STATE_KEY) or "{}")
    except ValueError:
        return {}


def check(engine, now=None):
    """Compare the problems now with what was alerted, and send what's new (once it has lasted long enough) or fixed.
    Returns [(title, fixed)] sent this time."""
    cfg, now = engine.config["alerts"], now or time.time()
    after = max(0, int(cfg.get("after_minutes") or 0)) * 60
    current, unknown = problems(engine)
    saved, sent = load(engine.state), []
    can_send = bool(channels(cfg, "alerts", engine.state))
    for key, (title, message) in current.items():
        rec = saved.setdefault(key, {"since": now, "sent": False})
        rec["title"] = title
        if can_send and not rec["sent"] and now - rec["since"] >= after:
            res = send(cfg, title, message, html=emailhtml.alert(title, message, "problem", app_url(engine)),
                       state=engine.state, tag=key, badge=len(current))
            if any(err is None for err in res.values()):
                rec["sent"] = True
                sent.append((title, False))
            for name, err in res.items():
                if err:
                    engine.log.warning("Alerts: couldn't send by %s: %s", name, err)
    for key in [k for k in saved if k not in current and k not in unknown]:
        rec = saved.pop(key)
        if rec.get("sent") and can_send:
            title = f"Fixed: {rec.get('title') or key}"
            done = "This is no longer a problem. Nothing else to do."
            res = send(cfg, title, done, fixed=True, html=emailhtml.alert(title, done, "fixed", app_url(engine)),
                       state=engine.state, tag=key, badge=None if current else 0)
            sent.append((title, True))
            for name, err in res.items():
                if err:
                    engine.log.warning("Alerts: couldn't send by %s: %s", name, err)
    engine.state.set(STATE_KEY, json.dumps(saved))
    for title, fixed in sent:
        engine.log.info("Alerts: sent %s", title if fixed else f"“{title}”")
    return sent


def active(engine):
    """The problems being tracked now, for the Dashboard: [{title, since, sent}]."""
    return [{"title": r.get("title") or k, "since": r.get("since"), "sent": bool(r.get("sent"))}
            for k, r in sorted(load(engine.state).items(), key=lambda kv: kv[1].get("since") or 0)]
