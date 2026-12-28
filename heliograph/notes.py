"""Notes and quotes you write on Hardcover, sent on to the services that keep them with a book (StoryGraph's journal).
Off until turned on, and then only what's written from that moment. Only entries you made public on Hardcover are sent,
each one once: before any second try, the service is asked whether it's already there."""
import json
import time
from datetime import datetime
from .providers.base import AuthError

PUBLIC = 1                       # Hardcover's privacy_setting_id: 1 public, 2 followers, 3 private
TRY_FOR = 3 * 86400              # an entry that keeps failing is given up on after this
EVERY = 900                      # looked for at most this often
LATEST = """query($u: Int!) { reading_journals(where: {user_id: {_eq: $u}}, order_by: {id: desc}, limit: 1) { id } }"""
NEW = """query($u: Int!, $after: bigint!) { reading_journals(where: {user_id: {_eq: $u}, id: {_gt: $after},
  event: {_in: ["note", "quote"]}}, order_by: {id: asc}, limit: 100) {
  id event entry action_at book_id privacy_setting_id } }"""


def providers(engine):
    return [p for p in engine.providers if p.enabled and getattr(p, "supports_notes", False)]


def _load(state, key):
    try:
        return json.loads(state.get(key) or "null")
    except ValueError:
        return None


def collect(engine):
    """Put new public notes and quotes in the queue. The first look only notes where to start."""
    hc, state = engine.hc(), engine.state
    after = state.get("notes_after")
    if after is None:
        rows = hc._q(LATEST, {"u": hc.user_id})["reading_journals"]
        state.set("notes_after", str(rows[0]["id"] if rows else 0))
        return
    rows = hc._q(NEW, {"u": hc.user_id, "after": int(after)})["reading_journals"]
    if not rows:
        return
    queue = _load(state, "notes_queue") or []
    for r in rows:
        text = (r.get("entry") or "").strip()
        if text and r.get("privacy_setting_id") == PUBLIC:
            queue.append({"id": r["id"], "kind": r["event"], "text": text, "book_id": r["book_id"],
                          "day": _day(r.get("action_at")), "to": [p.key for p in providers(engine)],
                          "since": time.time()})
    state.set("notes_queue", json.dumps(queue))            # the queue first: a stop in between can't lose one
    state.set("notes_after", str(rows[-1]["id"]))


def _day(at):
    try:                                                  # the day where you are, not in UTC
        return datetime.fromisoformat(str(at).replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return time.strftime("%Y-%m-%d")


def send(engine):
    """Send what's in the queue. -> how many went out."""
    queue = _load(engine.state, "notes_queue") or []
    if not queue:
        return 0
    books, n, down = {b.book_id: b for b in engine.state.books() if b.book_id}, 0, set()
    for item in queue:
        b = books.get(item["book_id"])
        for key in list(item["to"]):
            p = next((p for p in providers(engine) if p.key == key), None)
            if not p:                                     # turned off since: not sent later by surprise
                item["to"].remove(key)
                continue
            link = engine.state.link(b.ub_id, key) if b else {"skip": False, "remote_id": None}
            if link["skip"]:
                item["to"].remove(key)
                continue
            error = "the book isn't linked there yet" if not link["remote_id"] else None
            if not error and key not in down:
                try:
                    with engine.busy(key, timeout=60, why="sending a note"):
                        new = p.add_note(link["remote_id"], item["text"], item["kind"] == "quote", item["day"], b)
                    item["to"].remove(key)
                    if new:
                        n += 1
                        engine.log.info("%s: '%s' %s sent", p.label, b.title, item["kind"])
                        engine._history(b, p, [("note", f"{item['kind']} sent")], time.time())
                    engine.state.set("notes_queue", json.dumps([i for i in queue if i["to"]]))
                    continue
                except AuthError as e:
                    down.add(key)
                    error = str(e)
                except Exception as e:
                    error = str(e)
            item["error"] = f"{p.label}, '{b.title if b else '?'}': {error}"[:300] if error else None
            if error and time.time() - item["since"] > TRY_FOR:
                item["to"].remove(key)
                engine.log.warning("%s: a %s on '%s' wasn't sent, and won't be tried again: %s", p.label, item["kind"],
                                   b.title if b else "a book you removed", error[:200])
                if b:
                    engine._history(b, p, [("note", f"{item['kind']} not sent: {error[:200]}")], time.time())
            elif error and not item.get("told"):
                item["told"] = True
                engine.log.info("%s: a %s on '%s' is waiting: %s", p.label, item["kind"], b.title if b else "?",
                                error[:200])
    engine.state.set("notes_queue", json.dumps([i for i in queue if i["to"]]))
    return n


def sync(engine):
    """After each cycle. Turning it off forgets the place, so turning it on again starts from then."""
    if engine.dry:
        return
    if not engine.config["common"].get("sync_notes") or not providers(engine):
        if engine.state.get("notes_after") is not None:
            engine.state.forget("notes_after")
            engine.state.forget("notes_queue")
        return
    if time.time() - getattr(engine, "_notes_at", 0) < EVERY:
        return
    engine._notes_at = time.time()
    collect(engine)
    send(engine)
