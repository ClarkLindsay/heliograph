import csv
import hashlib
import io
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from urllib.parse import quote
import requests
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from . import alerts, backup, dates, digest, hardcover_login, notes, smartmatch, wantlist
from .matching import isbn_forms
from .smartmatch import shelf_match
from .bookorbit_jobs import BookOrbitJobs
from .config import APP_DIR

from .hardcover import HardcoverClient, HardcoverDailyLimit, web_image
from .providers.base import AuthError, Match, NeedsAuthor, Provider, ReadMissing, TryLater, is_audio


def review_norm(text):
    """Review text as compared across services: tags and entities gone, quotes straightened, whitespace collapsed."""
    t = re.sub(r"<br\s*/?>|</p>|</div>", "\n", str(text or ""), flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = (t.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
          .replace("&quot;", '"').replace("&#39;", "'"))
    t = t.translate(str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "..."}))
    return " ".join(t.split())


def said(value):
    """A detail a service gave, or None when it gave a placeholder ("None", "Not specified", "")."""
    s = str(value if value is not None else "").strip()
    return None if s.lower() in ("", "none", "null", "not specified", "unknown") else value


def edition_format(word):
    """A service's word for an edition's format, as print, audio or ebook; None when it doesn't say."""
    s = str(word or "").strip().lower()
    if not s:
        return None
    if s in ("none", "null", "not specified", "unknown"):
        return None
    if "audio" in s or s in ("listened", "mp3", "cd"):
        return "audio"
    if s in ("digital", "ebook", "e-book", "kindle", "epub") or "kindle" in s or "ebook" in s:
        return "ebook"
    return "print"


NO_MATCH = "no confident match found"
ASKED = "asked to add it: looked for again shortly"
ADD_TRIES = (2, 8)               # after asking a service to add a book: looked for 2 s and 10 s later, while you wait,
ADD_LATER = (20, 30)             # then at 30 s and a minute (its search can take that long to list it),
ADD_WAIT = 15 * 60               # and at 15 minutes, at a sync
RELINK_EACH = 5                  # unmatched books looked for again at one sync, longest ago first
RELINK_AFTER = 6 * 3600          # retry an unmatched book every 6h
LIST_RETRY_AFTER = 6 * 3600   # a book a list sync couldn't mark (owned, favorite) is tried again after this
IMPORT_RETRY_DELAYS = (10, 30)   # a failed book/service is retried after these many seconds...
IMPORT_AUTH_DELAYS = (20, 60)    # ...longer for login/WAF/refresher problems
IMPORT_BREAKER = 5               # this many login failures in a row pause a service until the retry rounds
IMPORT_ROUND_WAIT = 60           # pause before each end-of-import retry round
IMPORT_ROUNDS = 2
MAX_CURSOR_HOLD = 7 * 86400      # after this long a failing book no longer pins the incremental window
MAX_SERVICE_HOLD = 60 * 86400    # ...but a service that's down as a whole does, so nothing is missed once it's back
PROFILE_EVERY = 7 * 86400        # how often each service is asked where your profile is (dashboard icon link)
REMOVAL_CHECK_EVERY = 30 * 60  # how often the whole library is compared with ours to spot removed books
# more books than this gone at once: hold them for you to confirm (glitch / wrong account?)
REMOVAL_BREAKER = 5
UI_WAIT = 15                    # a web UI action waits this long for a busy service before saying so
DATES_CHECK = 3600              # how often finished books are checked for read dates changed on Hardcover
CYCLE_WAIT = 120                 # a poll cycle waits this long for a busy service before skipping it this cycle


class Busy(Exception):
    pass


class Engine(BookOrbitJobs):
    def __init__(self, config, providers, state, log=None, hardcover=None, dry_run=False, heartbeat=None,
                 data_dir=None):
        self.config, self.providers, self.state = config, providers, state
        self.log = log or logging.getLogger("heliograph")
        self._hc, self.dry, self.heartbeat = hardcover, dry_run, heartbeat
        self._cycle_lock = threading.Lock()   # only one poll cycle at a time
        self._again_lock = threading.Lock()
        self._locks = {}                      # one lock per service: a stuck Goodreads doesn't block StoryGraph
        self._doing = {}                      # service key -> what currently holds its lock (for "busy" messages)
        self._problems = 0
        self._use_matcher(smartmatch.Matcher(self._learned_weights()))   # learns from the editions you pick by hand
        self._searches = {}                   # (ub_id, service) -> last "Find edition" results, to learn from your pick
        self._edition_lists = {}              # (ub_id, service) -> the editions last listed, to pick from
        self.wake = threading.Event()
        self.status = {"running": False, "last_start": 0, "last_end": 0, "examined": 0, "pushed": 0,
                       "result": "not run yet", "next_run": 0}
        self.job = {"running": False}
        self.ed_job = {"running": False}
        self.link_job = {"running": False}
        self.dates_job = {"running": False}
        self.restore_job = {"running": False}             # Tools -> Backup: what changed, and putting it back
        self.health_job = {"running": False}
        self._bo_init()
        self.job_entries, self.job_results = [], []
        self.import_dir = (Path(data_dir) if data_dir else APP_DIR) / "imports"      # each user's own import logs
        self._covers = {}
        for p in self.providers:
            p.state = self.state

    @property
    def common(self):
        return self.config["common"]

    def hc(self):
        if self._hc is None:
            # a dry run may be a copy of the settings: renewing there would end the sign-in of the real one
            self._hc = HardcoverClient("", hardcover_login.Session(self.config, self.log, early=not self.dry))
        return self._hc

    def reset_hardcover(self):
        self._hc = None

    def provider(self, key):
        return next((p for p in self.providers if p.key == key), None)

    @contextmanager
    def busy(self, *keys, timeout=UI_WAIT, why="a web UI action"):
        """Exclusive use of the given services, so one service's session isn't used by two threads at once.
        Each service has its own lock: a Goodreads WAF challenge (minutes of waiting on the cookie refresher)
        only holds up Goodreads, never the other services or the rest of the UI."""
        got = []
        try:
            for k in sorted(set(keys)):                      # fixed order, so two multi-service holders can't deadlock
                lock = self._locks.setdefault(k, threading.Lock())
                if not lock.acquire(timeout=timeout):
                    raise Busy(self._busy_message(k))
                got.append(k)
                self._doing[k] = why
            yield
        finally:
            for k in reversed(got):
                self._doing.pop(k, None)
                self._locks[k].release()

    def _busy_message(self, key):
        p = self.provider(key)
        label = p.label if p else key
        what = self._doing.get(key) or "another task"
        waiting = getattr(p, "waiting_on", None)
        return (f"{label} is busy with {what}" + (f" ({waiting})" if waiting else "")
                + f". Try again in a moment; other services aren't affected.")

    # ---- one poll cycle
    def run_once(self):
        if not self._cycle_lock.acquire(blocking=False):
            return 0
        self.status.update(running=True, last_start=time.time(), examined=0, pushed=0)
        try:
            n = self._cycle()
            self.status["result"] = "ok" if not self._problems else f"{self._problems} update(s) failed, will retry"
            try:
                self.bookorbit_from_hardcover(self._cycle_books)
                if self.state.get("bookorbit_from_hc_missed") != "1":      # else what it missed is still to be done
                    self._job_ran("bo_ratings")
            except Exception as e:
                self._job_ran("bo_ratings", e)
                self.log.warning("BookOrbit: couldn't copy ratings and reviews: %s", e)
            try:
                self.bookorbit_reviews_to_hardcover()
                self._job_ran("bo_reviews")
            except Exception as e:
                self._job_ran("bo_reviews", e)
                self.log.warning("BookOrbit: couldn't copy reviews to Hardcover: %s", e)
            try:
                self.check_removed()
                self._job_ran("removed")
            except Exception as e:
                self._job_ran("removed", e)
                self.log.error("Checking for books removed from Hardcover failed: %s", e)
            try:
                self.refresh_profile_links()
            except Exception as e:
                self.log.debug("Couldn't refresh profile links: %s", e)
            self.bookorbit_ebooks()
            try:
                self.bookorbit_check_progress()
                self._job_ran("bo_progress")
            except Exception as e:
                self._job_ran("bo_progress", e)
                self.log.debug("BookOrbit: couldn't check its progress sync: %s", e)
            try:
                self.sync_owned()
                self._job_ran("lists")
            except Exception as e:
                self._job_ran("lists", e)
                self.log.warning("Couldn't check your Hardcover Owned and Favorites lists: %s", e)
            for what, job, name in (("send your notes and quotes", notes.sync, "notes"),
                                    ("back up your library", backup.maybe_run, None)):    # it has its own alert
                try:
                    if not self.dry:
                        job(self)
                        self._job_ran(name)
                except Exception as e:
                    self._job_ran(name, e)
                    self.log.warning("Couldn't %s: %s", what, e)
            try:
                self.bookorbit_owned_auto()
            except Exception as e:
                self._job_ran("bo_owned", e)
                self.log.warning("BookOrbit: couldn't start marking books as owned: %s", e)
            try:
                wantlist.maybe_run(self)
                self._job_ran("bo_want")
            except Exception as e:
                self._job_ran("bo_want", e)
                self.log.warning("BookOrbit: couldn't put books on your Hardcover Want to Read: %s", e)
            try:
                self.bookorbit_shelves_auto()
            except Exception as e:
                self._job_ran("bo_shelves", e)
                self.log.warning("BookOrbit: couldn't start copying your shelves: %s", e)
            return n
        except Exception as e:
            self.status["result"] = f"error: {e}"
            raise
        finally:
            self.status.update(running=False, last_end=time.time())
            if not self.dry:
                try:
                    alerts.check(self)
                except Exception as e:
                    self.log.warning("Alerts: couldn't check for problems: %s", e)
                try:
                    digest.maybe_send(self)
                except Exception as e:
                    self.log.warning("Weekly digest: %s", e)
            self._cycle_lock.release()

    def _logins_again(self, active, failed, worked):
        """A service whose login failed before: fixed once it took an update this cycle, or (when there was nothing
        to send) once it answers a login check. Not asked while it's being left alone."""
        for p in active:
            if p.key not in alerts.auth_failures(self.state) or p.key in failed:
                continue
            if p.key not in worked:
                if p.resting():
                    continue
                try:
                    with self.busy(p.key, timeout=CYCLE_WAIT, why="a login check"):
                        p.check_auth()
                except AuthError as e:
                    alerts.note_auth(self.state, p.key, e)
                    continue
                except Exception as e:                       # can't tell: as it was
                    self.log.debug("%s: login check: %s", p.label, e)
                    continue
            alerts.note_auth(self.state, p.key, None)

    def _date_edits(self, hc, active, seen):
        """Finished books (and books in progress, for their start date) whose dates on Hardcover differ from the dates
        that were sent. Changing a read's dates
        doesn't mark the book as updated, so once an hour the whole library is looked at for it."""
        last = float(self.state.get("dates_checked") or 0)
        if time.time() - last < DATES_CHECK:
            return []
        out, library = [], hc.fetch_library()
        if not self.dry:
            self.state.set_reads(library)
        for b in library:
            sig = self.dates_sig(b)
            if not sig or b.ub_id in seen:
                continue
            for p in active:
                st = self.state.link(b.ub_id, p.key)
                if st["skip"] or not st["remote_id"] or st["status"] != b.status:
                    continue
                if b.status == "reading" and not p.sends_reading_start:
                    continue
                if not st.get("dates"):
                    if not self.dry:
                        # first look: what's there counts as sent
                        self.state.save_link(b.ub_id, p.key, dates=sig, read_id=self.read_id(b))
                elif st["dates"] != sig:
                    if b not in out:
                        out.append(b)
                elif not st["read_id"] and self.read_id(b) and not self.dry:
                    self.state.save_link(b.ub_id, p.key, read_id=self.read_id(b))    # links from before 0.12.0
        if not self.dry:
            self.state.set("dates_checked", str(time.time()))
        return out

    # ---- a book marked Read waits a few minutes first: a slip put right in that time never reaches your services
    def _waiting_reads(self):
        try:
            return json.loads(self.state.get("read_waits") or "{}")
        except ValueError:
            return {}

    def _read_wait(self, b):
        """True while a book newly marked Read should wait before it's sent (Settings: Wait before sending...)."""
        mins = int(self.common.get("read_wait_minutes") or 0)
        if mins <= 0:
            return False
        waits, now = self._waiting_reads(), time.time()
        first = waits.get(str(b.ub_id))
        if first is None:
            if not self.dry:
                waits[str(b.ub_id)] = now
                self.state.set("read_waits", json.dumps(waits))
            self.log.info("'%s' marked Read on Hardcover: sending it in %d minute(s), unless it's put back by then",
                          b.title, mins)
            return True
        return now - first < mins * 60

    def _forget_waits(self, books):
        """Done with a waiting book once its wait is over (it went out this cycle) or it's no longer Read."""
        waits = self._waiting_reads()
        if not waits or self.dry:
            return
        mins, now, by_id = int(self.common.get("read_wait_minutes") or 0), time.time(), {str(b.ub_id): b for b in books}
        for ub, first in list(waits.items()):
            b = by_id.get(ub)
            if b is None or b.status != "read":
                if b is not None:
                    self.log.info("'%s' is no longer Read on Hardcover: not sent", b.title)
                del waits[ub]
            elif now - first >= mins * 60:
                del waits[ub]
        self.state.set("read_waits", json.dumps(waits))

    def _cycle(self):
        active = [p for p in self.providers if p.enabled]
        if not active:
            self.log.info("No target services enabled")
            self.status["result"] = "no services enabled"
            return 0
        hc, started = self.hc(), datetime.now(timezone.utc)
        # a service enabled for the first time gets its own baseline/import, whenever that happens
        firsts = {p.key for p in active if self.state.get(f"baselined:{p.key}") is None}
        last_poll = self.state.get("last_poll")
        if firsts:
            books = hc.fetch_library()
        else:
            seen = {b.ub_id: b for b in hc.fetch_updated_since(last_poll)}
            for b in hc.fetch_reading():          # progress edits may not bump user_books.updated_at
                seen[b.ub_id] = b
            catch_up = self.common.get("sync_reviews") and self.state.get("reviews_caught_up") != "1"
            if catch_up:                          # reviews written before review syncing was turned on
                for b in hc.fetch_reviewed():
                    seen.setdefault(b.ub_id, b)
            for b in self._date_edits(hc, active, seen):
                seen[b.ub_id] = b
            for ub in self._unmatched(active, seen):  # nothing changed on Hardcover, but the service may have it now
                b = hc.fetch_one(ub)
                if b:
                    seen[b.ub_id] = b
            for b in self._sending_again(hc, seen):   # you linked them by hand: Hardcover has nothing new to say
                seen[b.ub_id] = b
            for ub in self._waiting_reads():          # marked Read a moment ago: their wait may be over now
                if int(ub) not in seen:
                    b = hc.fetch_one(int(ub))
                    if b:
                        seen[b.ub_id] = b
            books = list(seen.values())
        base = self.common["initial_sync"] == "baseline"
        self._cycle_books = books
        self.log.info("Hardcover: %d book(s) to examine%s", len(books),
                      (f" (first run for {', '.join(sorted(firsts))}: "
                       + ("recording only, nothing pushed)" if base else "importing)")) if firsts else "")
        failed, worked, n, self._problems = set(), set(), 0, 0
        for b in books:
            if not self.dry:
                old = self.state.get_book(b.ub_id)
                self.state.upsert_book(b, time.time())
                if old and old.edition_id and b.edition_id and old.edition_id != b.edition_id:
                    self.log.info("Hardcover: '%s' is on edition %s now (was %s)", b.title, b.edition_id,
                                  old.edition_id)
                    self._edition_changed(b, wait=False)
            for p in active:
                if p.key in failed:
                    continue
                try:
                    with self.busy(p.key, timeout=CYCLE_WAIT, why="the sync cycle"):
                        sent = self._sync(b, p, base and p.key in firsts, failed, wait=True)
                    n += sent
                    if sent:
                        worked.add(p.key)
                except Busy:
                    # e.g. an import is waiting on this service; skip it this cycle (the Hardcover window stays open)
                    self.log.info("%s: busy with %s - skipping it this cycle", p.label,
                                  self._doing.get(p.key) or "another task")
                    failed.add(p.key)
        self._forget_waits(books)
        if not self.dry:
            self._logins_again(active, failed, worked)
        self.status.update(examined=len(books), pushed=n)
        self.log.info("Cycle done: %d book(s) examined, %d update(s) pushed%s", len(books), n,
                      ""
                      if n or firsts else " (nothing changed since the last sync; see Books in the web UI, or turn on "
                      "verbose logging to see each book's status and page)")
        clean = not failed and not self._problems
        if not self.dry:
            for p in active:
                if p.key in firsts and p.key not in failed:
                    self.state.set(f"baselined:{p.key}", "1")
            held_too_long = (bool(last_poll) and (started - datetime.fromisoformat(last_poll)).total_seconds()
                             > (MAX_SERVICE_HOLD if failed else MAX_CURSOR_HOLD))
            if clean or held_too_long or not last_poll:
                self.state.set("last_poll", (started - timedelta(minutes=10)).isoformat())
            if clean and self.common.get("sync_reviews"):
                self.state.set("reviews_caught_up", "1")
            if not clean:
                self.log.warning("Some updates failed; keeping the Hardcover window open so they are retried")
            if self.heartbeat:
                self.heartbeat.write_text(str(time.time()))
        return n

    def _unmatched(self, active, seen):
        """Books a service had no match for, whose six hours are over: the next few to look for again."""
        due = {}
        for p in active:
            if p.resting():
                continue
            for ub, link in self.state.links_for_service(p.key):
                b = self.state.get_book(ub)
                if (link["error"] in (NO_MATCH, ASKED) and not link["remote_id"] and not link["skip"]
                        and not link["status"]
                        and time.time() - link["link_failed_at"] >= RELINK_AFTER
                        and ub not in seen and b and self._allowed(p, b.status)):
                    due[ub] = min(due.get(ub, link["link_failed_at"]), link["link_failed_at"])
        return sorted(due, key=due.get)[:RELINK_EACH]

    def add_to_service(self, ub_id, key, author=None):
        """Ask a service to add a book it doesn't have: from the book's Goodreads page (linked here already), or its
        ISBN."""
        p = self.provider(key)
        if not p or not p.ADDS_FROM:
            raise ValueError("That service can't add books from here")
        b, gid = self.state.get_book(ub_id), self.state.link(ub_id, "goodreads")["remote_id"]
        if not b:
            raise KeyError("unknown book")
        if p.ADDS_FROM == "Goodreads" and not gid:
            raise ValueError(f"Link this book on Goodreads first: {p.label} adds it from its Goodreads page")
        if p.ADDS_FROM in ("ISBN", "Hardcover"):         # ISBNs aren't kept here: Hardcover's, for your edition
            try:
                b = self.hc().fetch_one(ub_id) or b
                self.hc().hydrate(b)
                if p.ADDS_FROM == "Hardcover":           # and the rest of what its add-a-book form asks for
                    b.details = self.hc().edition_details(ub_id)
            except Exception as e:
                self.log.debug("couldn't read the edition from Hardcover: %s", e)
        if author and author.strip():                    # you named the author (Hardcover has none)
            b.authors = [author.strip()]
        try:
            with self.busy(key, why="adding a book"):
                new = p.add_to_catalog(gid, b)
        except NeedsAuthor as e:
            try:
                e.credits = self.hc().credits(ub_id)      # offered instead: the book's other credits on Hardcover
            except Exception:
                pass
            raise
        asked = time.time()
        if new:                                          # the service said which book it made: linked now
            try:
                self.link_candidate(ub_id, key, ref=new)
                self.push_now(ub_id, key)                # and its status sent, as at a sync
                self.log.info("%s: added '%s' and linked it (%s)", p.label, b.title, new)
                return True
            except Exception as e:
                self.log.debug("linking the added book %s: %s", new, e)
        whence = {"Goodreads": f"Goodreads ({gid})", "ISBN": f"its ISBN ({b.isbn13 or b.isbn10})"}.get(
            p.ADDS_FROM, "your Hardcover edition's details")
        self._history(b, p, [("link", f"asked {p.label} to add it from {whence}")], asked, dry=False)
        self.log.info("%s: asked to add '%s' from %s", p.label, b.title, whence)
        for wait in ADD_TRIES:
            time.sleep(wait)
            if self._look_for_added(ub_id, key, asked):
                return True
        self._add_later = threading.Thread(target=self._look_later, args=(ub_id, key, asked), daemon=True,
                                           name="add-" + key)
        self._add_later.start()
        return False

    def _look_later(self, ub_id, key, asked):
        for wait in ADD_LATER:
            if self._look_for_added(ub_id, key, asked, wait):
                return

    def _look_for_added(self, ub_id, key, asked, wait=0):
        """Look on the service for a book it was asked to add; if it isn't there yet, the next look is 15 minutes after
        asking (at a sync), then the usual six hours."""
        time.sleep(wait)
        try:
            if self.push_now(ub_id, key)["linked"]:
                self.log.info("%s: the added book is linked", self.provider(key).label)
                return True
        except Exception as e:
            self.log.debug("looking for the added book: %s", e)
        if not self.state.link(ub_id, key)["remote_id"]:
            self.state.save_link(ub_id, key, error=ASKED, link_failed_at=asked - RELINK_AFTER + ADD_WAIT, suggest=None)
        return False

    def _allowed(self, p, status):
        c = self.common
        if status == "want":
            return c["sync_want_to_read"]
        if status in ("paused", "dnf"):
            return c["sync_paused_dnf"] and p.supports(status)
        return status in ("reading", "read")

    @staticmethod
    def unit(b):
        """What b.position counts: "percent" for audiobooks timed in Hardcover, else "page"."""
        return "percent" if b.timed else "page"

    @staticmethod
    def as_percent(value, unit, b):
        if value is None:
            return None
        if unit == "percent":
            return value
        return value * 100 / b.total_pages if b.total_pages else None

    def _same_unit(self, b, st):
        return (st.get("unit") or self.unit(b)) == self.unit(b)    # links from before 0.6.4 have no unit: as now

    def _progress_due(self, b, st, status_changed, now):
        pos = b.position                         # pages, or percent for audiobooks timed in Hardcover
        same = self._same_unit(b, st)
        if b.status != "reading" or pos is None or (pos == st["pages"] and same):
            return False
        if pos == 0 and not st["pages"]:
            return False                         # nothing read yet
        if status_changed:
            return True
        c = self.common
        if now - st["pushed_at"] < c["min_update_interval_seconds"]:
            return False
        if st["pages"] is None:
            return True
        if not same:                             # switched between ebook/print (pages) and audiobook (percent)
            was, now_pct = self.as_percent(st["pages"], st["unit"], b), self.as_percent(pos, self.unit(b), b)
            if was is None or now_pct is None:
                return True
            return abs(now_pct - was) >= c["progress_step_percent"]
        if b.timed:
            return abs(pos - st["pages"]) >= c["progress_step_percent"]
        if c["progress_mode"] == "percent" and b.total_pages:
            return abs(pos - st["pages"]) * 100 / b.total_pages >= c["progress_step_percent"]
        return abs(pos - st["pages"]) >= c["progress_step_pages"]

    def went_back(self, b, st):
        """(from, its unit) if this progress is further back than what was last sent, by at least the progress step;
        else None. A re-read (read -> reading) isn't going back."""
        old, new = st["pages"], b.position
        if old is None or new is None or b.status != "reading" or st["status"] != "reading":
            return None
        c, ou, nu = self.common, st.get("unit") or self.unit(b), self.unit(b)
        if ou == nu and nu == "page" and not (c["progress_mode"] == "percent" and b.total_pages):
            drop, step = old - new, c["progress_step_pages"]
        else:
            o, n = self.as_percent(old, ou, b), self.as_percent(new, nu, b)
            if o is None or n is None:
                return None
            drop, step = o - n, c["progress_step_percent"]
        return (old, ou) if drop > 0 and drop >= step else None

    def _held_back(self, b, p, st, dry):
        """True: don't send this progress yet. It's further back than what the service has, and you haven't said to
        send it (Books -> Progress went back). Anything else about the book still goes out."""
        try:
            held = json.loads(st.get("held") or "null") or None
        except ValueError:
            held = None
        back = self.went_back(b, st)
        if not back:
            if held and not dry:
                self.state.save_link(b.ub_id, p.key, held=None)
            return False
        pos, unit = b.position, self.unit(b)
        if held and held.get("to") == pos and held.get("unit") == unit:
            return not held.get("ok")            # you said send it -> go; otherwise still waiting (or you said keep)
        if not dry:
            self.state.save_link(b.ub_id, p.key, held=json.dumps(
                {"to": pos, "unit": unit, "from": back[0], "from_unit": back[1], "at": time.time()}))
        def fmt(v, u):
            return f"{v}%" if u == "percent" else f"p.{v}"
        self.log.warning("%s: '%s' progress went back on Hardcover, from %s to %s. Not sent: confirm it on the Books "
                         "tab (Progress went back) if it's right", p.label, b.title, fmt(*back), fmt(pos, unit))
        return True

    STATUS_WORDS = {"want": "Want to read", "reading": "Reading", "read": "Read", "paused": "Paused",
                    "dnf": "Did not finish"}

    def _history(self, b, p, events, now, dry=None):
        """Note on the book's history what was sent to (or failed on) one service: [(kind, detail)]."""
        if self.dry if dry is None else dry:
            return
        for kind, detail in events:
            try:
                self.state.add_history(b.ub_id, p.key, kind, str(detail)[:300], now)
            except Exception as e:                       # the history never gets in the way of syncing
                self.log.debug("History: couldn't note '%s' for '%s': %s", kind, b.title, e)

    def _note(self, b, p, error, now, dry=None):
        if not (self.dry if dry is None else dry):
            self.state.save_link(b.ub_id, p.key, error=(str(error)[:300] if error else None),
                                 error_at=now if error else 0)

    @staticmethod
    def review_sig(b):
        """Which review (text + spoiler flag) was sent: links remember it so a review only goes out when it changes."""
        if not b.review:
            return None
        text = review_norm(b.review) + ("|spoilers" if b.review_spoilers else "")
        return hashlib.sha1(text.encode()).hexdigest()[:16]

    @staticmethod
    def dates_sig(b):
        """The read dates a finished book carries ("start|finish"): links remember them, so dates changed on Hardcover
        after the book was marked Read still go out. None for a book that isn't finished or has no finish date."""
        if b.status == "reading":                       # a read in progress: its start date ("start|")
            return f"{b.reading_since[:10]}|" if b.reading_since else None
        fin = (b.finished_on or "")[:10]
        if b.status != "read" or not fin:
            return None
        start = (b.started_on or "")[:10]
        return f"{start if start <= fin else ''}|{fin}"

    @staticmethod
    def read_id(b):
        """The Hardcover id of the read those dates belong to (None while the book is still being read)."""
        return b.reads[0]["id"] if b.status == "read" and b.reads else None

    def finish_sent(self, b, st):
        """The finish date the service was given for this same read, when it has been corrected on Hardcover since. None
        when there's nothing to correct, or when the latest read is another one: the dates sent before stay."""
        was, fin = (st.get("dates") or "").partition("|")[2], (b.finished_on or "")[:10]
        if b.status != "read" or not was or was == fin:
            return None
        sent = st.get("read_id")
        if sent and any(r["id"] == sent for r in b.reads):
            return was if sent == self.read_id(b) else None
        if sent and b.reads and b.reads[0]["id"] < sent:
            return None                                  # that read was removed: an earlier one is the latest again
        # no id (an older link), or that read was deleted and made again: another read if its date is still there
        return None if any(r["finished"] == was for r in b.reads) else was

    def _twin(self, b, p, st, rid, twin_ok):
        """Before sending a book to a record that isn't on your shelves there: if another entry of yours there is the
        same book, ask (link that one, or Push now to add this one anyway) instead of making a second copy."""
        if twin_ok or self._twin_shown(b.ub_id, p.key, "answered"):
            return False
        taken = {str(link["remote_id"]) for ub, link in self.state.links_for_service(p.key)
                 if link["remote_id"] and ub != b.ub_id}
        twin = p.twin_on_shelves(rid, b, taken=taken)
        if not twin:
            return False
        msg = (f"already on your {p.label} shelves as '{twin['title']}': use that one, or press Push "
               f"current status now to add this one as well")
        self.log.warning("%s: '%s' not sent: %s", p.label, b.title, msg)
        self.state.save_link(b.ub_id, p.key, error=msg, error_at=time.time(), suggest=json.dumps(twin))
        return True

    def _further_there(self, b, p, rid, now):
        """A book's first Want to Read, on a service that already has it as started or read: that's left as it is, with
        its dates and rating. What Hardcover says next is sent as usual, and so is Push now."""
        there = (p.read_state(rid) or {}).get("status")
        if there not in ("reading", "read", "paused", "dnf"):
            return False
        words = self.STATUS_WORDS[there]
        self.log.info("%s: '%s' is already %s there, so it's left as it is (Want to Read on Hardcover)", p.label,
                      b.title, words)
        self.state.save_link(b.ub_id, p.key, status=b.status, error=None, error_at=0)
        self._history(b, p, [("status", f"already {words} there: left as it is")], now, False)
        return True

    def _sync(self, b, p, baseline, failed, dry=None, st=None, outcome=None, flag=False, twin_ok=False, wait=False):
        dry = self.dry if dry is None else dry
        now, c = time.time(), self.common
        st = st if st is not None else self.state.link(b.ub_id, p.key)
        rsig = self.review_sig(b) if c.get("sync_reviews") and p.supports_reviews else None
        if baseline:
            if not dry:
                self.state.save_link(b.ub_id, p.key, status=b.status, pages=b.position, unit=self.unit(b),
                                     rating=b.rating, pushed_at=now,
                                     dates=self.dates_sig(b), read_id=self.read_id(b),
                                     **({"review": rsig} if rsig else {}))
            return 0
        if st["skip"] or not b.status or not self._allowed(p, b.status):
            return 0
        status_changed = st["status"] != b.status
        if wait and status_changed and b.status == "read" and st["status"] and self._read_wait(b):
            # newly Read: everything about it waits (cycle only, never Push or Import)
            return 0
        progress_changed = p.tracks_progress and self._progress_due(b, st, status_changed, now)
        if progress_changed and not status_changed and self._held_back(b, p, st, dry):
            progress_changed = False
        rating_changed = bool(c["sync_ratings"] and b.status == "read" and b.rating and b.rating != st["rating"])
        # the rating was taken off on Hardcover (also: a book that was Read by mistake for a moment, then put back)
        rating_cleared = bool(c["sync_ratings"] and not b.rating and st["rating"] and st["remote_id"])
        review_changed = bool(rsig and st.get("review") not in (rsig, "kept:" + rsig))
        dsig = self.dates_sig(b) if b.status == "read" or p.sends_reading_start else None
        # dates changed on Hardcover since they were sent. Dates never recorded (links older than this) count as sent.
        dates_changed = bool(dsig and not status_changed and st.get("dates") and st["dates"] != dsig)
        if dsig and not st.get("dates") and not status_changed and not dry:
            self.state.save_link(b.ub_id, p.key, dates=dsig, read_id=self.read_id(b))
        if not (status_changed or progress_changed or rating_changed or rating_cleared or review_changed
                or dates_changed):
            self.log.debug("%s: '%s' unchanged (Hardcover: %s p.%s/%s, last synced: %s p.%s)", p.label, b.title,
                           b.status, b.position, b.total_pages or "?", st["status"], st["pages"])
            return 0
        resting = p.resting()
        try:
            hydrate = getattr(self.hc(), "hydrate", None)
            if hydrate:
                hydrate(b)                       # ISBNs + the user's edition page count
            rid, rpages = st["remote_id"], st["remote_pages"]
            if not rid:
                m = self._link(p, b, st, now, dry, outcome, flag)
                if not m:
                    return 0
                rid, rpages = m.id, m.pages
            tag = "[dry-run] would: " if dry else ""
            upd, done, events = {}, 0, []
            if status_changed and not dry and self._twin(b, p, st, rid, twin_ok):
                return 0
            if wait and not dry and b.status == "want" and not st["status"] and self._further_there(b, p, rid, now):
                return 0
            b.finished_was = self.finish_sent(b, st)
            if status_changed:
                missing = None if dry else self._set_status(p, rid, b)
                self.log.info("%s%s: '%s' -> %s", tag, p.label, b.title, b.status)
                done += 1
                upd["status"] = b.status
                events.append(("status", self.STATUS_WORDS.get(b.status, b.status)))
                if missing:
                    events.append(("dates", f"dates not sent: {missing}"))
            if dates_changed:
                s, f = dsig.split("|")
                missing = None if dry else self._set_status(p, rid, b)      # the same status: it carries the dates
                self.log.info("%s%s: '%s' read dates: %s", tag, p.label, b.title,
                              f"started {s}" if not f else f"{s} to {f}" if s else f"finished {f}")
                done += 1
                events.append(("dates", f"dates not sent: {missing}" if missing else
                               f"started {s}" if not f else f"{s} to {f}" if s else f"finished {f}"))
            if dsig and (status_changed or dates_changed):
                upd.update(dates=dsig, read_id=self.read_id(b))
            if progress_changed:
                by_pages = (c["progress_mode"] == "pages" and not b.timed) or b.percent is None
                if not dry:
                    p.set_progress(rid, b, by_pages, rpages)
                self.log.info("%s%s: '%s' progress %s", tag, p.label, b.title,
                              f"p.{b.pages}/{b.total_pages or '?'}" if by_pages else
                              f"{b.percent}% ({b.seconds // 60} of {b.total_seconds // 60} min)"
                              if b.timed else f"{b.percent}%")
                done += 1
                events.append(("progress", f"page {b.pages} of {b.total_pages or '?'}" if by_pages
                               else f"{b.percent}%"))
                upd.update(pages=b.position, unit=self.unit(b), held=None)
            if rating_changed:
                if not dry:
                    p.set_rating(rid, b.rating, b)
                self.log.info("%s%s: '%s' rated %s", tag, p.label, b.title, b.rating)
                done += 1
                upd["rating"] = b.rating
                events.append(("rating", f"{b.rating:g} stars"))
            if rating_cleared:
                self.log.info("%s%s: '%s' rating removed (it has none on Hardcover now)", tag, p.label, b.title)
                if not dry and not p.clear_rating(rid, b):
                    self.log.warning("%s: '%s' has no rating on Hardcover any more, but its rating on %s couldn't be "
                                     "removed from here: remove it there yourself", p.label, b.title, p.label)
                done += 1
                upd["rating"] = None
                events.append(("rating", "rating removed"))
            if review_changed:
                sent = self._sync_review(b, p, rid, st, rsig, upd, dry, tag)
                done += sent
                if sent:
                    events.append(("review", "review sent"))
            if b.status == "read":
                upd.update(pages=b.position, unit=self.unit(b), held=None)
            if done:
                upd["pushed_at"] = now
            upd.update(error=None, error_at=0, **({"suggest": None} if self._twin_shown(b.ub_id, p.key) else {}))
            if not dry:
                self.state.save_link(b.ub_id, p.key, **upd)
            self._history(b, p, events, now, dry)
            return done
        except AuthError as e:
            # said when a pause starts, not again every cycle while it lasts
            self.log.log(logging.DEBUG if resting else logging.ERROR,
                         "%s: %s - skipping this service until next cycle", p.label, e)
            self._note(b, p, e, now, dry)
            self._history(b, p, [("login", f"login failed: {e}")], now, dry)
            if not (self.dry if dry is None else dry):
                alerts.note_auth(self.state, p.key, e)
            failed.add(p.key)
            if outcome is not None:
                outcome.update(error=str(e)[:300], auth=True)
        except TryLater as e:
            self._problems += 1                          # keeps the Hardcover window open, so it's asked again
            if outcome is not None:
                outcome.update(error=str(e)[:300])
            self.log.info("%s: '%s' waits: %s", p.label, b.title, e)
        except Exception as e:
            self._problems += 1
            if outcome is not None:
                outcome.update(error=str(e)[:300])
            self.log.error("%s: failed to sync '%s': %s", p.label, b.title, e, exc_info=self.common["verbose_logging"])
            self._note(b, p, e, now, dry)
            self._history(b, p, [("error", f"failed: {e}")], now, dry)
        return 0

    def _set_status(self, p, rid, b):
        """Send the status, with its dates. -> why the dates were left out (the service has another read), or None."""
        try:
            p.set_status(rid, b.status, b)
        except ReadMissing as e:
            self.log.warning("%s: '%s' dates not sent: %s", p.label, b.title, e)
            return str(e)

    def _sync_review(self, b, p, rid, st, rsig, upd, dry, tag):
        """Send your Hardcover review, unless the service already has it, or has a different review of yours that
        Heliograph didn't write (left alone unless you allow overwriting). Never deletes a review."""
        if dry:
            self.log.info("%s%s: '%s' review (%d characters)", tag, p.label, b.title, len(b.review))
            return 1
        theirs = p.get_review(rid, b)
        if theirs and review_norm(theirs) == review_norm(b.review):
            upd["review"] = rsig                         # already there (e.g. imported from Goodreads long ago)
            return 0
        ours_before = st.get("review") and not str(st["review"]).startswith("kept:")
        if theirs and not ours_before and not self.common.get("overwrite_reviews"):
            self.log.info("%s: '%s' has a different review there that Heliograph didn't write: left alone "
                          "(Settings → overwrite reviews to replace it)", p.label, b.title)
            upd["review"] = "kept:" + rsig
            return 0
        p.set_review(rid, b.review, b.review_spoilers, b)
        self.log.info("%s: '%s' review sent (%d characters%s)", p.label, b.title, len(b.review),
                      ", spoilers" if b.review_spoilers else "")
        upd["review"] = rsig
        return 1

    # ---- smart matching: what it has learned from you
    def _learned_weights(self):
        try:
            w = json.loads(self.state.get("match_weights") or "{}")
            return w if isinstance(w, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _use_matcher(self, matcher):
        self.matcher = matcher
        for p in self.providers:
            p.matcher = matcher                 # find() uses it

    def matching_status(self):
        w = self.matcher.weights
        changed = {k: round(w[k] - smartmatch.DEFAULT_WEIGHTS[k], 2) for k in w
                   if abs(w[k] - smartmatch.DEFAULT_WEIGHTS[k]) > 0.005}
        return {"learned_from": int(self.state.get("match_learned") or 0), "adjusted": changed}

    def reset_matching(self):
        self._use_matcher(smartmatch.Matcher())
        self.state.set("match_weights", "{}")
        self.state.set("match_learned", "0")
        self.log.info("Smart matching: reset to its defaults")
        return self.matching_status()

    def _learn_from_pick(self, b, key, cand):
        """You linked a result from "Find edition…": let the matcher learn which kind of candidate you prefer."""
        found = self._searches.pop((b.ub_id, key), None)
        if not found or not cand:
            return
        ids = [str(c.get("id")) for c in found]
        if str(cand.get("id")) not in ids:
            return
        hints = [i for i in (b.isbn13, b.isbn10) if i]
        if self.matcher.learn(b.title, b.authors, found, ids.index(str(cand.get("id"))), hints, b.total_pages):
            self.state.set("match_weights", json.dumps(self.matcher.weights))
            self.state.set("match_learned", str(int(self.state.get("match_learned") or 0) + 1))

    def _link(self, p, b, st, now, dry=None, outcome=None, flag=False):
        """flag=True (imports/previews) records an unmatched book even in dry-run, so it shows up flagged in the Books
        tab."""
        dry = self.dry if dry is None else dry
        c = self.common
        if not (c["link_by_isbn"] or c["link_by_title"]) or now - st["link_failed_at"] < RELINK_AFTER:
            return None
        m = p.find(b, c["link_by_isbn"], c["link_by_title"])
        if m:
            self.log.info("%s%s: linked '%s' -> %s%s", "[dry-run] " if dry else "", p.label, b.title, m.id,
                          f" ({m.note})" if m.note else "")
            self._move_entry(p, b, m, dry)
            if not dry:
                self.state.save_link(b.ub_id, p.key, remote_id=m.id, remote_pages=m.pages, suggest=None)
            self._history(b, p, [("link", f"linked to {m.id}" + (f" ({m.note})" if m.note else ""))], now, dry)
        else:
            near = getattr(p, "last_suggestion", None)
            if flag or not dry:
                self.state.save_link(b.ub_id, p.key, link_failed_at=now, error=NO_MATCH,
                                     suggest=json.dumps(near) if near else None)
            if outcome is not None:
                outcome["nomatch"] = True
                outcome["suggestion"] = near
            self._history(b, p, [("nomatch", "no confident match found"
                                  + (f" (closest: '{near['title']}', {round(near['confidence'] * 100)}%)"
                                     if near else ""))], now, dry)
            self.log.warning("%s: no confident match for '%s'%s - will retry in 6h", p.label, b.title,
                             f" (suggested: '{near['title']}', {round(near['confidence'] * 100)}%)" if near else "")
        return m

    def _move_entry(self, p, b, m, dry):
        """Your entry sits on an audiobook / other-language edition of the same work: move it (status, dates,
        rating) to the edition being linked. Never in a preview; a failure leaves the old entry and links anyway."""
        if not m.switch_from or m.switch_from == m.id:
            return
        if dry:
            self.log.info("[dry-run] %s: would move your entry for '%s' from edition %s to %s",
                          p.label, b.title, m.switch_from, m.id)
            return
        try:
            p.switch_edition(m.switch_from, m.id)
            self.log.info("%s: moved your entry for '%s' from edition %s to %s", p.label, b.title, m.switch_from, m.id)
            self._history(b, p, [("edition", f"your entry moved from edition {m.switch_from} to {m.id}")],
                          time.time(), dry)
        except Exception as e:
            self.log.warning("%s: couldn't move your entry for '%s' from edition %s (%s); the old entry is still there",
                             p.label, b.title, m.switch_from, e)

    # ---- actions used by the web UI (each holds only the lock of the service it uses)
    def refresh_library(self):
        books = self.hc().fetch_library()                   # Hardcover only: no service lock needed
        now = time.time()
        for b in books:
            self.state.upsert_book(b, now)
        return len(books)

    def search_candidates(self, ub_id, key, query=None):
        b, p = self.state.get_book(ub_id), self.provider(key)
        if not b or not p:
            raise KeyError("unknown book or service")
        typed = " ".join((query or "").split())
        default = " ".join(" ".join([b.title] + b.authors).split())      # what the picker pre-fills
        with self.busy(key, why="an edition search"):
            out = []
            found = (p.search(typed) if typed and typed != default else p.search_book(b.title, b.authors))[:15]
            self._searches[(ub_id, key)] = found
            hints = [i for i in (b.isbn13, b.isbn10) if i]
            self._fill_formats(p, found)
            for r in self.matcher.evaluate(b.title, b.authors, found, hints, b.total_pages):
                c = r["cand"]
                out.append({"id": c["id"], "title": c.get("title") or "", "authors": c.get("authors") or [],
                            "pages": said(c.get("pages")), "cover": c.get("cover"), "url": p.book_url(c["id"]),
                            "raw": c,
                            "format": edition_format(c.get("format")),
                            "isbn": said(c.get("isbn")),
                            "language": said(c.get("language")),
                            "year": str(c.get("year") or c.get("published_date") or "")[:4] or None,
                            "match": {"ok": r["ok"], "blocked": r["blocked"], "confidence": round(r["confidence"], 2),
                                      "reasons": r["reasons"]}})
            return out

    def service_editions(self, ub_id, key):
        """Find edition… on a service: the book it's linked to and that book's editions, yours marked and first, then
        ones in your preferred language. {"book", "editions", "note"}: "editions" is None on a service that keeps no
        editions; "book" is None while the book isn't linked there."""
        b, p = self.state.get_book(ub_id), self.provider(key)
        if not b or not p:
            raise KeyError("unknown book or service")
        rid = self.state.link(ub_id, key).get("remote_id")
        if not rid:
            return {"book": None, "editions": [], "note": None}
        with self.busy(key, why="listing editions"):
            got = (self._mapped_editions(b, p, rid) if p.EDITIONS_ON_HARDCOVER else p.edition_list(rid)) or {
                "book": {"id": rid}, "editions": None, "note": f"{p.label} has no editions to pick from here."}
        book = dict(got.get("book") or {}, id=str(rid))
        book.update(title=book.get("title") or b.title, authors=book.get("authors") or b.authors,
                    url=book.get("url") or p.book_url(rid), format=edition_format(book.get("format")))
        eds = got.get("editions")
        if eds is not None:
            for e in eds:
                e.update(format=edition_format(e.get("format")), url=e.get("url") or p.book_url(e["id"]))
                for k in ("pages", "language", "isbn", "publisher", "year"):
                    e[k] = said(e.get(k))
            if not p.PICKS_EDITION and not any(e.get("yours") for e in eds):
                eds.insert(0, dict(book, yours=True))          # the linked edition, past the pages listed
            lang = (self.common.get("preferred_language") or "").strip().lower()
            eds.sort(key=lambda e: (not e.get("yours"), bool(lang) and (e.get("language") or "").lower() != lang))
            self._edition_lists[(ub_id, key)] = eds
        return {"book": book, "editions": eds, "note": got.get("note")}

    def _mapped_editions(self, b, p, rid):
        """A service whose editions are read from Hardcover's links to it (Goodreads): the editions of your
        Hardcover book that Hardcover links there."""
        from .bookorbit import HardcoverLookup
        eds, seen = [], set()
        for e in HardcoverLookup(self.hc()).mapped_editions(b.book_id, p.EDITIONS_ON_HARDCOVER):
            e = dict(e)
            ids = [x for x in e.pop("ids") if x not in seen]
            if ids:                                  # one row an edition: Hardcover can join several of theirs in one
                seen.update(ids)
                x = str(rid) if str(rid) in ids else ids[0]
                eds.append(dict(e, id=x, yours=x == str(rid)))
        book = next((e for e in eds if e["yours"]), None)
        return {"book": dict(book) if book else {"id": str(rid)}, "editions": eds}

    def service_set_edition(self, ub_id, key, edition_id):
        """You picked another edition on a service. Pagebound: your entry's edition is changed. Elsewhere that edition
        is linked (StoryGraph moves your entry onto it with its own "switch edition"). Then it's sent everything."""
        b, p = self.state.get_book(ub_id), self.provider(key)
        rid = self.state.link(ub_id, key).get("remote_id") if p else None
        if not b or not p or not rid:
            raise KeyError("unknown service or book not linked")
        if p.PICKS_EDITION:
            with self.busy(key, why="changing the edition"):
                p.set_edition(rid, edition_id)
            self.log.info("%s: '%s' is on edition %s now (your pick)", p.label, b.title, edition_id)
            self._history(b, p, [("edition", f"edition {edition_id} picked by you")], time.time(), dry=False)
            self._send_again(ub_id, {key})
            return {"edition_id": edition_id}
        eds = self._edition_lists.get((ub_id, key)) or self.service_editions(ub_id, key)["editions"] or []
        e = next((x for x in eds if str(x["id"]) == str(edition_id)), None)
        if not e:
            raise ValueError(f"That isn't one of this book's editions on {p.label}; press Find edition… again")
        entry = next((str(x["id"]) for x in eds if x.get("entry")), None)
        moves = entry and entry != str(e["id"]) and callable(getattr(p, "switch_edition", None))
        m = Match(e["id"], e.get("pages"), switch_from=entry if moves else None)
        with self.busy(key, why="changing the edition"):
            self._save_pick(b, p, m, "edition", f"edition {m.id} picked by you")
        self._edition_lists.pop((ub_id, key), None)
        return {"edition_id": m.id}

    HC_FORMATS = {1: "print", 2: "audio", 3: "print", 4: "ebook"}     # Hardcover reading_format_id

    def _fill_formats(self, p, found):
        """Results whose service doesn't say their format: Hardcover's, by Goodreads id or ISBN, so every picker
        can show and filter it."""
        need = [c for c in found if not c.get("format")]
        if not need:
            return
        gids = [c["id"] for c in need] if p.key == "goodreads" else []
        isbns = [c.get("isbn") for c in need if c.get("isbn")]
        try:
            known = self.hc().formats(gids, isbns)
        except Exception as e:
            self.log.debug("couldn't ask Hardcover for formats: %s", e)
            return
        for c in need:
            f = known.get(str(c["id"])) if gids else None
            f = f or known.get(str(c.get("isbn") or ""))
            if f in self.HC_FORMATS:
                c["format"] = self.HC_FORMATS[f]

    def link_candidate(self, ub_id, key, cand=None, ref=None):
        b, p = self.state.get_book(ub_id), self.provider(key)
        if not b or not p:
            raise KeyError("unknown book or service")
        with self.busy(key, why="linking an edition"):
            if ref is not None:
                rid = p.parse_ref(ref)
                if not rid:
                    raise ValueError(f"That doesn't look like a {p.label} book link or id")
                cand = {"id": rid, "title": b.title, "authors": b.authors, "pages": None}
            m = p.finalize(dict(cand, want_isbns=[i for i in (b.isbn13, b.isbn10) if i], want_audio=b.audio))
            if not m and ":" not in str(cand["id"])[:1]:
                # you picked it, though its edition is in another language or an audiobook (say the service
                # labels it wrongly): it's linked as it is
                m = Match(cand["id"], cand.get("pages"))
                self.log.info("%s: '%s' linked to the edition you picked, though it isn't one Heliograph would "
                              "choose (language or format)", p.label, b.title)
            if not m:
                raise ValueError(f"{p.label} has no usable edition of that book (e.g. only audiobook or "
                                 f"other-language editions; see Settings)")
            self._save_pick(b, p, m, "link", f"linked by you to {m.id}")
            if cand is not None and ref is None:
                self._learn_from_pick(b, key, cand)
            return m

    def _save_pick(self, b, p, m, kind, what):
        """Link the book or edition you picked (moving your entry first when the service can), and send it
        everything if it's another one."""
        ub_id, key = b.ub_id, p.key
        self._move_entry(p, b, m, dry=False)
        answered = None
        was = self.state.link(ub_id, key).get("remote_id")
        if self._twin_shown(ub_id, key):             # asked which entry is this book, you picked this one
            answered = json.dumps({"twin": True, "answered": True})
        self.state.save_link(ub_id, key, remote_id=m.id, remote_pages=m.pages, manual=1, skip=0,
                             link_failed_at=0, error=None, error_at=0, suggest=answered)
        self.log.info("%s: '%s' manually linked -> %s", p.label, b.title, m.id)
        if str(m.id) != str(was or ""):              # another edition: send it everything, now
            self._send_again(ub_id, {key})
        self._history(b, p, [(kind, what)], time.time(), dry=False)

    def unlink(self, ub_id, key):
        self.state.save_link(ub_id, key, remote_id=None, remote_pages=None, manual=0, link_failed_at=0,
                             error=None, error_at=0)
        self.state.add_history(ub_id, key, "link", "unlinked by you", time.time())

    def set_skip(self, ub_id, key, skip):
        self.state.save_link(ub_id, key, skip=1 if skip else 0)
        self.state.add_history(ub_id, key, "skip", "set to never sync" if skip else "syncing again", time.time())

    def push_now(self, ub_id, key):
        """Send this book's current Hardcover status/progress/rating to one service, ignoring what was recorded."""
        p = self.provider(key)
        if not p:
            raise KeyError("unknown service")
        with self.busy(key, why="a manual push"):
            if self.state.link(ub_id, key)["skip"]:
                raise ValueError("This service is set to skip this book")
            b = self.hc().fetch_one(ub_id)
            if not b:
                raise KeyError("book not found on Hardcover")
            self.state.upsert_book(b, time.time())
            if not b.status or not self._allowed(p, b.status):
                raise ValueError(f"Nothing to send: '{b.status}' books aren't synced to {p.label} (see Settings)")
            self.state.save_link(ub_id, key, status=None, pages=None, unit=None, held=None, rating=None, pushed_at=0,
                                 link_failed_at=0)
            self._problems = 0
            n = self._sync(b, p, False, set(), twin_ok=bool(self._twin_shown(ub_id, key)))
            st = self.state.link(ub_id, key)
            return {"pushed": n, "error": st["error"], "linked": bool(st["remote_id"])}

    def _twin_shown(self, ub_id, key, what="twin"):
        """You were already told this book is on your shelves as another entry: Push now means "add it anyway", and so
        does picking an entry yourself ("answered")."""
        try:
            s = json.loads(self.state.link(ub_id, key).get("suggest") or "null")
        except (TypeError, ValueError):
            return False
        return bool(s and s.get(what))

    # ---- your year in books, or one month of it (a Wrapped-style summary)
    def wrapped(self, year, month=None):
        """The summary of one year or month, fresh from Hardcover (kept, so it still opens when Hardcover can't be
        reached)."""
        from . import wrapped
        year, month = int(year), int(month) if month else None
        if not (2000 <= year <= date.today().year and (month is None or 1 <= month <= 12)
                and wrapped.days_of(year, month)[0] <= date.today()):
            raise ValueError(f"No summary for {wrapped.key_of(year, month)}")
        kept_as = f"wrapped:{wrapped.key_of(year, month)}"
        try:
            hc = self.hc()
            first, last = wrapped.days_of(*wrapped.before(year, month))[0], wrapped.days_of(year, month)[1]
            rows = hc._q(wrapped.READS_QUERY,                  # this one and the one before, to compare
                         {"u": hc.user_id, "a": first.isoformat(), "b": last.isoformat()})["user_book_reads"]
            reads = [wrapped.entry(r) for r in rows]
            try:                                       # your Hardcover Favorites settle a tie between top ratings
                loved = set(hc.list_books("favorites")[1])
            except Exception:
                loved = set()
            s = wrapped.summarize(year, reads, month, loved=loved)
            s.update(wrapped.so_far(year, month=month), last_year=wrapped.compare(year, reads, month=month))
        except Exception as e:
            kept = self.state.get(kept_as)
            if not kept:
                raise
            self.log.warning("%s in books: Hardcover not reached (%s); showing the copy kept on %s",
                             wrapped.name_of(year, month), e, json.loads(kept).get("made"))
            return json.loads(kept)
        self.state.set(kept_as, json.dumps(s))
        return s

    # ---- next in your series
    SERIES_TTL = 6 * 3600

    def _series_hidden(self):
        return set(json.loads(self.state.get("series_hidden") or "[]"))

    def series_next(self, force=False):
        """{"next": [...], "coming": [...], "at": when worked out}: kept 6 hours, as it takes two big queries."""
        from . import series
        kept = json.loads(self.state.get("series_next") or "null")
        if force or not kept or time.time() - kept["at"] > self.SERIES_TTL:
            hc = self.hc()
            mine = hc._q(series.MINE_QUERY, {"u": hc.user_id})["user_books"]
            ids = sorted(series.shelves(mine))
            rows = hc._q(series.SERIES_QUERY, {"ids": ids})["series"] if ids else []
            kept = dict(series.suggestions(mine, rows), at=time.time())
            self.state.set("series_next", json.dumps(kept))
        hidden = self._series_hidden()
        return {"next": [x for x in kept["next"] if x["series_id"] not in hidden],
                "coming": [x for x in kept["coming"] if x["series_id"] not in hidden],
                "hidden": len(hidden), "at": kept["at"]}

    def series_want(self, book_id):
        """Add a suggested book to your Hardcover Want to Read. It then syncs to your services like any other."""
        kept = json.loads(self.state.get("series_next") or "null") or {"next": [], "coming": []}
        hit = next((x for x in kept["next"] + kept["coming"] if x["book_id"] == int(book_id)), None)
        if not hit:
            raise ValueError("That book isn't one of your suggestions any more: refresh the list")
        self.hc().add_want_to_read(hit["book_id"])
        self.log.info("Next in series: '%s' (%s #%s) added to your Hardcover Want to Read", hit["title"],
                      hit["series"], hit["position"])
        for k in ("next", "coming"):
            kept[k] = [x for x in kept[k] if x["book_id"] != hit["book_id"]]
        self.state.set("series_next", json.dumps(kept))
        self.wake.set()                                  # the next cycle sends it on to your services
        return self.series_next()

    def series_hide(self, series_id, hide=True):
        hidden = self._series_hidden()
        (hidden.add if hide else hidden.discard)(int(series_id))
        self.state.set("series_hidden", json.dumps(sorted(hidden)))
        return self.series_next()

    def series_unhide_all(self):
        self.state.set("series_hidden", "[]")
        return self.series_next()

    # ---- Home: what to read next, and a rating for what you've just finished
    NEXT_TTL = 24 * 3600

    def next_read(self):
        """{"rounds": sets of three from your Want to Read (nextread.py)}, or none while you're reading something. Kept
        until the list changes, or a day."""
        from . import nextread
        if self.state.books(status="reading"):
            return {"rounds": []}
        want = {b.ub_id for b in self.state.books(status="want")}
        if not want:
            return {"rounds": []}
        kept = json.loads(self.state.get("next_read") or "null")
        if not kept or kept["want"] != sorted(want) or time.time() - kept["at"] > self.NEXT_TTL:
            hc = self.hc()
            rows = hc._q(nextread.QUERY, {"u": hc.user_id})
            kept = {"want": sorted(want), "at": time.time(), "rounds": nextread.rounds(rows["want"], rows["been"])}
            self.state.set("next_read", json.dumps(kept))
        # only books Heliograph knows can be opened; one just added arrives with the next sync
        return {"rounds": [r for r in ([b for b in three if b["id"] in want] for three in kept["rounds"]) if r]}

    UNRATED_DAYS, UNRATED_SHOWN = 14, 3

    def unrated(self):
        """Books you finished in the last two weeks without a rating, newest first, from the local copy."""
        c = self.config
        if not c["common"].get("ask_rating", True):
            return {"books": []}
        hidden = set(json.loads(self.state.get("rating_hidden") or "[]"))
        since = (date.today() - timedelta(days=self.UNRATED_DAYS)).isoformat()
        out = [b for b in self.state.books(status="read") if not b.rating and (b.finished_on or "")[:10] >= since
               and f"{b.ub_id}:{b.finished_on[:10]}" not in hidden]
        out = sorted(out, key=lambda b: b.finished_on, reverse=True)[:self.UNRATED_SHOWN]
        self.fill_covers(out)                            # one request, and only for a book without a known cover
        bo = c["bookorbit"]
        return {"books": [{"id": b.ub_id, "title": b.title, "authors": b.authors, "cover": b.cover or None,
                           "finished": b.finished_on[:10]} for b in out],
                "not_bookorbit": bool(bo.get("url") and bo.get("api_key") and not bo.get("from_hardcover"))}

    def unrated_hide(self, ub_id):
        """Don't ask about this book again (until you finish it again)."""
        b = self.state.get_book(int(ub_id))
        if b and b.finished_on:
            hidden = json.loads(self.state.get("rating_hidden") or "[]")
            self.state.set("rating_hidden", json.dumps((hidden + [f"{b.ub_id}:{b.finished_on[:10]}"])[-200:]))
        return self.unrated()

    def rate_book(self, ub_id, rating, was=None):
        """Your star rating (half stars) to Hardcover, because you tapped it; your services follow with the next sync.
        was: the rating you were shown. One Hardcover got meanwhile is never replaced."""
        rating = float(rating)
        if not 0.5 <= rating <= 5 or rating * 2 % 1:
            raise ValueError("A rating is half a star to five stars")
        if self.dry:
            raise ValueError("This is a dry run: nothing is written")
        hc = self.hc()
        b = hc.fetch_one(int(ub_id))
        if not b:
            raise KeyError("That book isn't in your Hardcover library any more")
        if b.rating and b.rating != rating and b.rating != was:
            self.state.upsert_book(b, time.time())
            raise ValueError(f"It already has {b.rating:g} stars on Hardcover, so that was kept")
        if b.rating != rating:
            hc.update_book(b.ub_id, {"rating": rating}, "the rating")
            b.rating = rating
            self.log.info("Hardcover: rated '%s' %g stars (from Home)", b.title, rating)
        self.state.upsert_book(b, time.time())
        self.wake.set()
        return {"id": b.ub_id, "rating": rating}

    # ---- when you'll finish what you're reading, and likely mistakes in your library
    PACE_TTL = 1800

    def reading_pace(self):
        """{user_book id: {"days", "by"}} (pace.py), kept half an hour or until your progress changes."""
        from . import pace
        reading = self.state.books(status="reading")
        sig = (date.today(), tuple(sorted((b.ub_id, b.position) for b in reading)))
        at, was, out = getattr(self, "_pace", (0, None, {}))
        if was != sig or time.time() - at > self.PACE_TTL:
            out = pace.for_books(self.hc(), reading)
            self._pace = (time.time(), sig, out)
        return out

    def _checkup_hidden(self):
        return set(json.loads(self.state.get("checkup_hidden") or "[]"))

    def library_checkup(self):
        from . import checkup
        books = backup._pages(self.hc(), backup.BOOKS, "user_books", 100)
        hidden = self._checkup_hidden()
        return {"books": len(books), "found": checkup.find(books, hidden), "hidden": len(hidden), "at": time.time()}

    def checkup_hide(self, key):
        """This one's fine: don't list it again. key None: list them all again."""
        hidden = sorted(self._checkup_hidden() | {str(key)[:300]})[-2000:] if key else []
        self.state.set("checkup_hidden", json.dumps(hidden))
        return {"hidden": len(hidden)}

    # ---- reading statistics for any range (the idea is HardcoverSync.koplugin's: see stats.py)
    def reading_stats(self, name="year", start=None, end=None):
        """Statistics for a named range (stats.RANGES) or your own start and end dates (YYYY-MM-DD)."""
        from . import stats, wrapped
        if start or end:
            try:
                a = date.fromisoformat(start) if start else stats.EARLIEST
                b = date.fromisoformat(end) if end else date.today()
            except ValueError:
                raise ValueError("Dates are YYYY-MM-DD")
            if a > b:
                raise ValueError("The start date is after the end date")
            label = f"{start or 'the start'} to {end or 'today'}"
        else:
            a, b, label = stats.span(name)
        key = (a, b)
        kept = getattr(self, "_stats_kept", {})
        if key in kept and time.time() - kept[key][0] < 600:       # ten minutes, so switching ranges is quick
            return kept[key][1]
        hc = self.hc()
        rows = hc._q(wrapped.READS_QUERY, {"u": hc.user_id, "a": a.isoformat(), "b": b.isoformat()})["user_book_reads"]
        out = stats.stats([wrapped.entry(r) for r in rows], a, b, label)
        self._stats_kept = {k: v for k, v in kept.items() if time.time() - v[0] < 600}
        self._stats_kept[key] = (time.time(), out)
        return out

    # ---- similar books, on a book's page (the idea is HardcoverSync.koplugin's: see similar.py)
    SIMILAR_TTL = 24 * 3600
    ABOUT_KEEP = 50                                    # books whose series and authors are kept
    SIMILAR_KEEP = 200                                 # books whose lists are kept

    def _own_book_ids(self):
        """Every Hardcover book on one of your shelves, any status. Asked again after 10 minutes."""
        kept = getattr(self, "_own_ids", None)
        if not kept or time.time() - kept[0] > 600:
            hc = self.hc()
            rows = hc._q("query($u: Int!) { user_books(where: {user_id: {_eq: $u}}) { book_id } }",
                         {"u": hc.user_id})["user_books"]
            kept = self._own_ids = (time.time(), {r["book_id"] for r in rows})
        return kept[1]

    def similar_books(self, ub_id, force=False):
        """{"books": [...], "at": when worked out} for one of your books: Hardcover's similar books you don't have."""
        from . import similar
        b = self.state.get_book(ub_id)
        if not b or not b.book_id:
            raise ValueError("This book isn't linked to a Hardcover book yet")
        kept = json.loads(self.state.get("similar_books") or "{}")
        hit = kept.get(str(b.book_id))
        if force or not hit or time.time() - hit["at"] > self.SIMILAR_TTL:
            hc = self.hc()
            book = hc._q(similar.BOOK_QUERY, {"id": b.book_id})["books_by_pk"] or {}
            ids = similar._ids(book.get("cached_similar_book_ids"))
            rows = hc._q(similar.BOOKS_QUERY, {"ids": ids})["books"] if ids else []
            hit = {"rows": similar.pick(book, rows, self._own_book_ids(), limit=similar.KEPT), "at": time.time()}
            kept[str(b.book_id)] = hit
            for k in sorted(kept, key=lambda k: kept[k]["at"])[:-self.SIMILAR_KEEP]:
                del kept[k]                            # the oldest go first
            self.state.set("similar_books", json.dumps(kept))
        own = self._own_book_ids()                     # applied on each look, so a book you add drops out
        return {"books": [x for x in hit["rows"] if x["book_id"] not in own][:similar.SHOWN], "at": hit["at"]}

    def book_about(self, ub_id):
        """The series (every book, in order, with your status) and the authors of one of your books: see about.py."""
        from . import about
        b = self.state.get_book(ub_id)
        if not b or not b.book_id:
            raise ValueError("This book isn't linked to a Hardcover book yet")
        kept = json.loads(self.state.get("book_about") or "{}")
        hit = kept.get(str(b.book_id))
        if not hit or time.time() - hit["at"] > self.SIMILAR_TTL:
            hc = self.hc()
            book = hc._q(about.BOOK_QUERY, {"id": b.book_id})["books_by_pk"] or {}
            ids = [bs["series"]["id"] for bs in about.memberships(book)[:1]]
            rows = hc._q(about.SERIES_QUERY, {"ids": ids})["series"] if ids else []
            hit = dict(about.keep(book, rows), at=time.time())
            kept[str(b.book_id)] = hit
            for k in sorted(kept, key=lambda k: kept[k]["at"])[:-self.ABOUT_KEEP]:
                del kept[k]
            self.state.set("book_about", json.dumps(kept))
        return about.view(hit, b, self.state.books())

    def similar_want(self, ub_id, book_id):
        """Add one of a book's similar books to your Hardcover Want to Read; it then syncs like any other."""
        shown = self.similar_books(ub_id)["books"]
        hit = next((x for x in shown if x["book_id"] == int(book_id)), None)
        if not hit:
            raise ValueError("That book isn't one of this book's suggestions any more: reopen the book")
        self.hc().add_want_to_read(hit["book_id"])
        self.log.info("Similar books: '%s' added to your Hardcover Want to Read", hit["title"])
        own = self._own_book_ids()
        own.add(hit["book_id"])
        self.wake.set()
        return self.similar_books(ub_id)

    SEARCH_QUERY = """query($q: String!) { search(query: $q, query_type: "Book", per_page: 12, page: 1) { results } }"""
    SLUG_QUERY = """query($s: String!) { books(where: {slug: {_eq: $s}}, limit: 1) { id title slug release_year
      cached_image contributions { contribution author { name } } } }"""
    HC_BOOK = re.compile(r"hardcover\.app/books/([a-z0-9][a-z0-9-]*)", re.I)

    def find_on_hardcover(self, text):
        """Books on Hardcover for the share sheet: a hardcover.app/books/... link finds that book; anything else
        (a page title, "Title by Author") is searched for. [{book_id, title, authors, cover, year, slug, yours}]."""
        from .hardcover import image_url
        text = " ".join(str(text or "").split())[:200]
        if not text:
            return []
        hc, out = self.hc(), []
        m = self.HC_BOOK.search(text)
        if m:
            for b in hc._q(self.SLUG_QUERY, {"s": m.group(1).lower()})["books"]:
                authors = [c["author"]["name"] for c in b.get("contributions") or []
                           if (c.get("author") or {}).get("name")
                           and (c.get("contribution") or "").strip().lower() in ("", "author")]
                out.append({"book_id": b["id"], "title": b.get("title") or "?", "authors": authors[:2],
                            "cover": image_url(b.get("cached_image")), "year": b.get("release_year"),
                            "slug": b.get("slug")})
        else:
            res = hc._q(self.SEARCH_QUERY, {"q": text})["search"]["results"] or {}
            if isinstance(res, str):
                res = json.loads(res)
            for hit in res.get("hits") or []:
                d = hit.get("document") or {}
                if not str(d.get("id") or "").isdigit():
                    continue
                img = d.get("image") or {}
                out.append({"book_id": int(d["id"]), "title": d.get("title") or "?",
                            "authors": (d.get("author_names") or [])[:2],
                            "cover": img.get("url") if isinstance(img, dict) else None,
                            "year": d.get("release_year"), "slug": d.get("slug"),
                            "readers": d.get("users_count") or 0})
            out.sort(key=lambda b: -b.pop("readers"))      # the book people read before a guide to it
        own = self._own_book_ids()
        for b in out:
            b["yours"] = b["book_id"] in own
        return out

    def want_to_read(self, book_id):
        """Add a book to your Hardcover Want to Read (the share sheet); it then syncs to your services like any
        other. A book already on one of your shelves is left as it is."""
        book_id = int(book_id)
        if book_id in self._own_book_ids():
            return {"added": False, "message": "Already on your Hardcover shelves"}
        self.hc().add_want_to_read(book_id)
        self._own_ids[1].add(book_id)
        kept = json.loads(self.state.get("series_next") or "null")
        if kept:                                         # Home stops suggesting it at once
            for k in ("next", "coming"):
                kept[k] = [x for x in kept[k] if x["book_id"] != book_id]
            self.state.set("series_next", json.dumps(kept))
        self.log.info("Added Hardcover book %s to your Want to Read (from the app)", book_id)
        self.wake.set()
        return {"added": True, "message": "Added to Want to Read"}

    def reading_goal(self):
        """Your Hardcover reading goal running now (else the latest), with its pace. None if you have none."""
        from . import wrapped
        hc = self.hc()
        g = wrapped.pick_goal(hc._q(wrapped.GOALS_QUERY, {"u": hc.user_id})["goals"])
        if not g:
            return None
        out, user = wrapped.goal_view(g), getattr(hc, "username", None)
        if user:                                         # your goals on your Hardcover profile
            out["url"] = f"https://hardcover.app/@{quote(str(user), safe='')}/goals"
        return out

    def wrapped_seen(self):
        return sorted({int(y) for y in json.loads(self.state.get("wrapped_seen") or "[]")}, reverse=True)

    def wrapped_status(self):
        """{"offer": the year to show now (once, in December/January) or None, "saved": the years you've seen}."""
        from . import wrapped
        seen, year, offer = self.wrapped_seen(), wrapped.season_year(), None
        if year and year not in seen:
            try:
                offer = year if self.wrapped(year).get("books") else None
            except Exception as e:
                self.log.warning("Year in books: not offered (%s)", e)
        return {"offer": offer, "saved": seen}

    def wrapped_dismiss(self, year):
        """Seen: it isn't offered again, and it's kept on your profile."""
        year = int(year)
        if not self.state.get(f"wrapped:{year}"):
            self.wrapped(year)
        self.state.set("wrapped_seen", json.dumps(sorted(set(self.wrapped_seen()) | {year})))
        return {"saved": self.wrapped_seen()}

    def wrapped_card(self, year, month=None, page=None, colour=0):
        """(PNG bytes, file name): the year or month as one picture for a Story, or one page of it (storycard.KINDS)
        in that page's colours."""
        from . import sharecard, storycard
        from concurrent.futures import ThreadPoolExecutor
        s = self.wrapped(year, month)
        def get(url):
            try:
                with requests.get(url, timeout=10, stream=True) as r:     # closed, so 150 covers don't hold 150 sockets
                    data = r.raw.read(4_000_001, decode_content=True) if r.status_code == 200 else None
                return data if data and len(data) <= 4_000_000 else None
            except Exception:                             # a cover that won't come is left out, never the picture
                return None
        name = s.get("name") or str(s["year"])
        slug = name.lower().replace(" ", "-")
        if page and page != "summary":
            blocks = dict(storycard.pages(s)).get(page)
            if blocks is None:
                raise ValueError(f"No page called {page!r} in {name} in books")
            urls = list(dict.fromkeys(u for u in storycard.urls(blocks) if web_image(u)))[:150]
            with ThreadPoolExecutor(8) as pool:
                images = dict(zip(urls, pool.map(get, urls)))
            return storycard.render(blocks, int(colour or 0), images), f"{slug}-in-books-{page}.png"
        urls = [u for u in (s.get("covers") or []) if web_image(u)][:150]     # every book's cover
        with ThreadPoolExecutor(8) as pool:
            covers = [c for c in pool.map(get, urls) if c]
        return sharecard.render_year(s, covers), f"{slug}-in-books.png"

    def share_card(self, ub_id):
        """(PNG bytes, file name) of a share card for one book, from Hardcover's current data and cover."""
        from . import sharecard
        b = None
        try:
            b = self.hc().fetch_one(ub_id)
        except Exception as e:                            # Hardcover away: the stored copy still makes a card
            self.log.warning("Share card: Hardcover not reached (%s); using the stored copy", e)
        b = b or self.state.get_book(ub_id)
        if not b:
            return None
        art = None
        try:
            url = self.book_cover(ub_id)
        except Exception as e:
            url = None
            self.log.warning("Share card: no cover for '%s' (%s)", b.title, e)
        if url and web_image(url):
            try:
                with requests.get(url, timeout=15, stream=True) as r:
                    data = r.raw.read(8_000_000 + 1, decode_content=True) if r.status_code == 200 else None
                art = data if data and len(data) <= 8_000_000 else None
            except Exception as e:                        # urllib3's read errors too: no cover, but still a card
                self.log.warning("Share card: cover not fetched for '%s': %s", b.title, e)
        png = sharecard.render(b.title, ", ".join(b.authors or []), b.rating, b.finished_on, b.reading_since,
                               b.status, b.review, b.review_spoilers, art)
        return png, sharecard.filename(b.title)

    def book_cover(self, ub_id):
        b = self.state.get_book(ub_id)
        if b and b.cover is not None and (not b.cover or web_image(b.cover)):
            return b.cover or None
        if ub_id not in self._covers:
            self._covers[ub_id] = self.hc().cover_url(b) if b else None
        return self._covers[ub_id]

    def fill_covers(self, books):
        """Look up the covers these books don't have yet (one Hardcover request) and remember them. Books
        refreshed from Hardcover since 0.7 already carry theirs, so this is for the ones stored before."""
        missing = [b for b in books if b.cover is None or (b.cover and not web_image(b.cover))]   # a stored TIFF: again
        if not missing or not hardcover_login.connected(self.config):
            return
        try:
            found = self.hc().covers(missing)
        except Exception as e:                    # covers are a nicety: never let them break the list
            self.log.debug("Cover lookup failed: %s", e)
            return
        self.state.set_covers(found)
        for b in missing:
            b.cover = found.get(b.ub_id, "")

    # ---- your Hardcover lists -> the services: Owned -> "owned", Favorites -> each service's favorites
    # kind: (Hardcover list slug, setting, provider flag, provider method, kv prefix, words for the log)
    LISTS = {
        "owned": ("owned", "sync_owned", "supports_owned", "set_owned", "owned",
                  ("marked as owned", "no longer marked as owned", "Owned")),
        "favorites": ("favorites", "sync_favorites", "supports_favorites", "set_favorite", "favorite",
                      ("added to favorites", "taken off favorites", "Favorites")),
    }

    def owned_providers(self):
        return self.list_providers("owned")

    def list_providers(self, kind):
        flag = self.LISTS[kind][2] if kind in self.LISTS else f"supports_{kind}"
        return [p for p in self.providers if p.enabled and getattr(p, flag, False)]

    def sync_owned(self):
        """After each cycle: books on your Hardcover Owned and Favorites lists are marked on the services (owned,
        favorites); a book you take off a list is unmarked where Heliograph marked it, never where you did. Runs in the
        background (a first run can be long). One Hardcover request per list."""
        if self.dry:
            return
        t = getattr(self, "_owned_thread", None)
        if t and t.is_alive():
            return
        work = []
        for kind, (slug, setting, _flag, _m, prefix, _w) in self.LISTS.items():
            provs = self.list_providers(kind)
            if not provs or not self.common.get(setting, True):
                continue
            list_id, have = self.hc().list_books(slug)
            if not list_id:
                continue
            try:
                prev = json.loads(self.state.get(f"hc_{slug}") or "null")
            except ValueError:
                prev = None
            work.append((kind, set(have), prev, provs))
        provs = self.list_providers("lists")
        if self.common.get("lists") and provs:
            lists = self.hc().lists_with_books()
            picked = self.picked_lists(lists)
            for lst in lists:
                if lst["slug"] not in picked:
                    continue
                try:
                    prev = json.loads(self.state.get(f"hc_list:{lst['slug']}") or "null")
                except ValueError:
                    prev = None
                work.append((f"list:{lst['slug']}", lst["books"], prev, provs, lst["name"]))
        # books that couldn't be marked, kept for the alerts: only of the lists still sent
        wrong, on = self._list_errors(), {self.LISTS[w[0]][4] if w[0] in self.LISTS else w[0] for w in work}
        if set(wrong) - on:
            self.state.set("list_errors", json.dumps({k: v for k, v in wrong.items() if k in on}))
        if work:
            self._owned_thread = threading.Thread(target=lambda: [self._sync_list(*w) for w in work], daemon=True,
                                                  name="lists-sync")
            self._owned_thread.start()

    # A list named like a reading status (or Owned, Favorites) isn't sent as a list: Heliograph already puts those
    # books on each service's own shelf for it, and a second shelf of the same name would fight it.
    BUILTIN_LISTS = {"wanttoread": "Want to Read", "toread": "Want to Read", "currentlyreading": "Currently Reading",
                     "reading": "Currently Reading", "read": "Read", "finished": "Read", "paused": "Paused",
                     "dnf": "Did Not Finish", "didnotfinish": "Did Not Finish", "owned": "Owned",
                     "favorites": "Favorites", "favourites": "Favorites"}

    @classmethod
    def builtin_list(cls, name):
        """The reading status (or Owned, Favorites) a list called `name` stands for, or None."""
        return cls.BUILTIN_LISTS.get(re.sub(r"[^a-z]", "", (name or "").lower()))

    def picked_lists(self, lists=None):
        """The slugs of the other Hardcover lists to send on (Settings → Sync): the ones you ticked, or with "*" all of
        them, including any you make later. A list named like a reading status is never among them."""
        raw = (self.common.get("lists") or "").strip()
        if raw == "*":
            lists = self.hc().lists_with_books() if lists is None else lists
            return {x["slug"] for x in lists
                    if x["slug"] not in ("owned", "favorites") and not self.builtin_list(x["name"])}
        picked = {s.strip() for s in raw.split(",") if s.strip()}
        if lists is not None:
            picked -= {x["slug"] for x in lists if self.builtin_list(x["name"])}
        return picked

    def other_lists(self):
        """Your Hardcover lists apart from Owned and Favorites, for picking them in Settings."""
        lists = [x for x in self.hc().lists_with_books() if x["slug"] not in ("owned", "favorites")]
        picked = self.picked_lists(lists)
        return {"lists": [{"slug": x["slug"], "name": x["name"], "books": len(x["books"]), "on": x["slug"] in picked,
                           "builtin": self.builtin_list(x["name"])} for x in lists],
                "all": (self.common.get("lists") or "").strip() == "*",
                "services": [p.label for p in self.list_providers("lists")]}

    def pick_lists(self, slugs, every=False):
        """Send on the lists `slugs`; every=True: all of them, now and later."""
        if every:
            self.common["lists"] = "*"
        else:
            known = {x["slug"] for x in self.other_lists()["lists"] if not x["builtin"]}
            self.common["lists"] = ",".join(s for s in dict.fromkeys(slugs) if s in known)
        self.config.save()
        return self.other_lists()

    def _list_errors(self):
        try:
            return json.loads(self.state.get("list_errors") or "{}")
        except ValueError:
            return {}

    def _sync_list(self, kind, on_list, prev, provs, list_name=None):
        if list_name:
            slug = prefix = kind
            did, undid, name = f"put on '{list_name}'", f"taken off '{list_name}'", list_name
            def mark(p, rid, b, want):
                return p.set_on_list(rid, b, want, list_name)
        else:
            slug, _setting, _flag, method, prefix, (did, undid, name) = self.LISTS[kind]
            def mark(p, rid, b, want):
                return getattr(p, method)(rid, b, want)
        books = {b.book_id: b for b in self.state.books() if b.book_id}
        done, ours = self._owned_done(f"{prefix}_marked"), self._owned_done(f"{prefix}_ours")
        try:
            failed = {k: v for k, v in json.loads(self.state.get(f"{prefix}_failed") or "{}").items()
                      if time.time() - v < LIST_RETRY_AFTER}
        except (ValueError, AttributeError):
            failed = {}
        dead, retry = set(), set()
        old, wrong = self._list_errors().get(prefix) or {}, {}
        gone = (set(prev) - on_list) if prev is not None else set()      # first run: nothing counts as taken off

        def save():
            self.state.set(f"{prefix}_marked", json.dumps(sorted(done)))
            self.state.set(f"{prefix}_ours", json.dumps(sorted(ours)))
            self.state.set(f"{prefix}_failed", json.dumps(failed))

        def note(key, b, want, e):
            wrong[key] = {"title": b.title, "what": did if want else undid, "error": str(e)[:300],
                          "n": (old.get(key) or {}).get("n", 0) + 1}

        def each(b, want):
            for p in provs:
                if p.key in dead:
                    retry.add(b.book_id)
                    continue
                link = self.state.link(b.ub_id, p.key)
                if link["skip"] or not link["remote_id"]:
                    continue
                key = f"{p.key}|{link['remote_id']}"
                if (key in done) == want:
                    continue
                # failed lately, and nothing was sent since (which may have put it on your shelves there)
                if key in failed and (link["pushed_at"] or 0) <= failed[key]:   # left alone for a while (by edition,
                    retry.add(b.book_id)
                    if key in old:
                        wrong[key] = old[key]
                    continue  # so relinking the book tries again at once)
                if not want and key not in ours:           # you marked it there yourself, not Heliograph: left alone
                    done.discard(key)
                    save()
                    continue
                was_resting = p.resting()
                try:
                    with self.busy(p.key, timeout=120, why=f"syncing your {name} list"):
                        changed = mark(p, link["remote_id"], b, want)
                    if want:
                        done.add(key)
                        if changed:
                            ours.add(key)
                    else:
                        done.discard(key)
                        ours.discard(key)
                    save()
                    if changed:
                        self.log.info("%s: '%s' %s (%s your Hardcover %s list)", p.label, b.title,
                                      did if want else undid,
                                      "it's on" if want else "taken off", name)
                except Busy:
                    retry.add(b.book_id)                   # the service is busy: next cycle, no 6-hour wait
                except AuthError as e:
                    dead.add(p.key)
                    retry.add(b.book_id)
                    if p.resting():
                        alerts.note_auth(self.state, p.key, e)
                    else:
                        note(key, b, want, e)
                    self.log.log(logging.DEBUG if was_resting else logging.ERROR,
                                 "%s: %s - your %s list will be retried next cycle", p.label, e, name)
                except Exception as e:
                    retry.add(b.book_id)
                    failed[key] = time.time()
                    note(key, b, want, e)
                    save()
                    self.log.warning("%s: '%s' not %s: %s (trying again in %d h)", p.label, b.title,
                                     did if want else undid, e, LIST_RETRY_AFTER // 3600)

        try:
            for i in on_list:
                if i in books:
                    each(books[i], True)
            for i in gone:
                if i in books:
                    each(books[i], False)
            # a book whose unmarking failed stays "seen on the list", so the next run tries again
            self.state.set(f"hc_{slug}", json.dumps(sorted(on_list | (gone & retry))))
            if old or wrong:
                self.state.set("list_errors", json.dumps(dict(self._list_errors(), **{prefix: wrong})))
        except Exception as e:
            self.log.error("Syncing your Hardcover %s list failed: %s", name, e)

    def held_back(self):
        """{ub_id: {service: held}}: progress that went backwards, waiting for you (not the ones you said to keep)."""
        out = {}
        for ub, links in self.state.links_by_book().items():
            for key, link in links.items():
                try:
                    h = json.loads(link.get("held") or "null")
                except ValueError:
                    h = None
                if h and not h.get("keep") and not h.get("ok"):
                    out.setdefault(ub, {})[key] = h
        return out

    def resolve_back(self, ub_id, send):
        """Progress went back for this book: send=True sends it to the services now; False keeps theirs (until
        Hardcover's progress changes again)."""
        held = self.held_back().get(ub_id)
        if not held:
            raise ValueError("Nothing is waiting for this book")
        for key, h in held.items():
            self.state.save_link(ub_id, key, held=json.dumps(dict(h, **({"ok": True} if send else {"keep": True}))))
        if not send:
            b = self.state.get_book(ub_id)
            self.log.info("'%s': kept your services' progress; the lower one on Hardcover wasn't sent",
                          b.title if b else ub_id)
            return []
        b = self.hc().fetch_one(ub_id)
        if not b:
            raise KeyError("book not found on Hardcover")
        self.state.upsert_book(b, time.time())
        results = []
        for key in held:
            p = self.provider(key)
            if not p or not p.enabled:
                continue
            r = {"service": key, "label": p.label}
            try:
                with self.busy(key, why="sending progress you confirmed"):
                    self._problems = 0
                    r["pushed"] = self._sync(b, p, False, set())
                st = self.state.link(ub_id, key)
                r.update(ok=not st["error"], error=st["error"])
            except Busy as e:
                r.update(ok=False, error=str(e))
            results.append(r)
        return results

    def push_all(self, ub_id):
        """Push one book's current status/progress/rating to every enabled service."""
        results = []
        for p in [p for p in self.providers if p.enabled]:
            r = {"service": p.key, "label": p.label}
            try:
                out = self.push_now(ub_id, p.key)
                r.update(ok=not out["error"], pushed=out["pushed"], linked=out["linked"], error=out["error"])
            except Busy as e:
                r.update(ok=False, error=str(e))
            except (ValueError, KeyError) as e:
                r.update(ok=False, skipped=True, error=str(e.args[0]) if e.args else str(e))
            except Exception as e:
                r.update(ok=False, error=str(e)[:300])
            results.append(r)
        return results

    # ---- on-demand import of the whole Hardcover library
    def start_import(self, services=None, statuses=None, dry=False, skip_existing=False, only=None):
        """only: optional [(ub_id, service_key), ...] - used by 'retry failed' to redo just those pairs."""
        if self.job.get("running"):
            raise ValueError("An import is already running")
        only = {(int(u), k) for u, k in only} if only else None
        keys = {k for _, k in only} if only else services
        provs = [p for p in self.providers if p.enabled and (not keys or p.key in keys)]
        if not provs:
            raise ValueError("Select at least one enabled service")
        statuses = set(statuses or ("reading", "read", "want", "paused", "dnf"))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.job_entries, self.job_results = [], []
        self.job = {"running": True, "cancel": False, "dry": bool(dry), "done": 0, "total": 0, "pushed": 0,
                    "errors": 0, "nomatch": 0, "skipped": 0, "skip_existing": bool(skip_existing),
                    "started": time.time(),
                    "finished": 0, "message": "Loading library…", "services": [p.label for p in provs],
                    "retry_only": bool(only), "failed_items": [], "unmatched": [],
                    "log_name": f"import-{stamp}{'-preview' if dry else ''}"}
        t = threading.Thread(target=self._import_worker, args=(provs, statuses, bool(dry), bool(skip_existing), only),
                             daemon=True, name="import")
        t.start()
        return self.job

    def retry_failed(self):
        if self.job.get("running"):
            raise ValueError("An import is already running")
        items = [(i["id"], i["service"]) for i in self.job.get("failed_items") or []]
        if not items:
            raise ValueError("Nothing to retry")
        return self.start_import(dry=self.job.get("dry", False), skip_existing=self.job.get("skip_existing", False),
                                 only=items)

    # ---- dashboard icon links: your own profile on each service
    def refresh_profile_links(self, keys=None, force=False):
        """Find your profile page on each enabled service (about once a week, one request each) so its dashboard
        icon opens your profile. A link you set yourself in Settings always wins; failures are just retried later."""
        for p in self.providers:
            if not p.enabled or (keys and p.key not in keys) or (p.cfg.get("home_url") or "").strip():
                continue
            if not force and time.time() - float(self.state.get(f"profile_checked:{p.key}") or 0) < PROFILE_EVERY:
                continue
            try:
                with self.busy(p.key, timeout=5, why="looking up your profile link"):
                    url = p.profile_url()
            except Busy:
                continue                                         # busy right now: next cycle
            except Exception as e:
                self.log.debug("%s: couldn't look up your profile link: %s", p.label, e)
                url = None
            self.state.set(f"profile_checked:{p.key}", str(time.time()))
            if url and p.is_own_url(url) and url != self.state.get(f"profile_url:{p.key}"):
                self.state.set(f"profile_url:{p.key}", url)
                self.log.info("%s: the dashboard icon now opens your profile (%s)", p.label, url)

    # ---- books removed from your Hardcover library
    def check_removed(self, force=False):
        """Compare your whole Hardcover library with our copy (every REMOVAL_CHECK_EVERY) and handle removed books.
        Off: nothing at all, not even forgetting them here, so turning it on later still catches earlier removals."""
        if self.common.get("remove_from_services", "off") not in ("want", "all"):
            return
        if self.job.get("running") or (not force and time.time() - float(self.state.get("removal_checked_at") or 0)
                                       < REMOVAL_CHECK_EVERY):
            return
        current = self.hc().fetch_library()
        if not current:
            self.log.warning("Hardcover returned an empty library; not treating that as every book removed")
            return
        self.state.set("removal_checked_at", str(time.time()))
        now_ids = {b.ub_id for b in current}
        gone = [b for b in self.state.books() if b.ub_id not in now_ids]
        if not gone:
            self.state.set("removal_pending", "")
            return
        if len(gone) > REMOVAL_BREAKER:                      # only your confirmation (resolve_removals) gets past this
            self.state.set("removal_pending", json.dumps([b.ub_id for b in gone]))
            self.log.error("%d books are no longer in your Hardcover library at once. Nothing was removed: confirm or "
                           "dismiss on the Import tab (Removed from Hardcover)", len(gone))
            return
        self._handle_removed(gone, now_ids)

    def pending_removals(self):
        ids = json.loads(self.state.get("removal_pending") or "[]")
        mode = self.common.get("remove_from_services", "off")
        links = self.state.links_by_book()
        out = []
        for ub in ids:
            b = self.state.get_book(ub)
            if b:
                svcs = [self.provider(k).label for k,
                        link in links.get(ub, {}).items() if link["remote_id"] and self.provider(k)]
                out.append({"id": ub, "title": b.title, "authors": ", ".join(b.authors), "status": b.status,
                            "services": svcs})
        return {"mode": mode, "books": out}

    def resolve_removals(self, remove):
        """The pending batch: remove=True handles them per the setting; False only forgets them here."""
        ids = set(json.loads(self.state.get("removal_pending") or "[]"))
        if not ids:
            raise ValueError("Nothing is waiting")
        current = self.hc().fetch_library()
        if not current:
            raise ValueError("Hardcover returned an empty library; try again later")
        now_ids = {b.ub_id for b in current}
        gone = [b for b in self.state.books() if b.ub_id in ids and b.ub_id not in now_ids]
        if remove:
            done = self._handle_removed(gone, now_ids)
        else:
            for b in gone:
                self.state.delete_book(b.ub_id)
            done = {"forgotten": len(gone), "removed": 0, "kept": 0, "failed": 0}
        self.state.set("removal_pending", "")
        return done

    def _handle_removed(self, gone, now_ids):
        """Each book gone from Hardcover: take it off the services it's linked on (per the setting), then forget it.
        Never touches a service entry another book still in your library is linked to (e.g. you swapped a volume
        for an omnibus that matched the same Goodreads book). A failed removal keeps the book for the next check."""
        mode = self.common.get("remove_from_services", "off")
        links = self.state.links_by_book()
        in_use = {(svc, link["remote_id"]) for ub, ls in links.items() if ub in now_ids for svc,
                  link in ls.items() if link["remote_id"]}
        out = {"removed": 0, "kept": 0, "failed": 0, "forgotten": 0}
        for b in gone:
            eligible = mode == "all" or (mode == "want" and b.status == "want")
            failed = False
            for key, link in links.get(b.ub_id, {}).items():
                p, rid = self.provider(key), link["remote_id"]
                if not rid or not p:
                    continue
                if (key, rid) in in_use:
                    self.log.info("%s: '%s' left in place: another book in your library uses the same entry", p.label,
                                  b.title)
                    out["kept"] += 1
                    continue
                if not eligible or not p.enabled or not p.CAN_REMOVE or link["skip"]:
                    out["kept"] += 1
                    continue
                if self.dry:
                    self.log.info("[dry-run] %s: would remove '%s' (%s)", p.label, b.title, rid)
                    continue
                try:
                    with self.busy(key, timeout=CYCLE_WAIT, why="removing a book"):
                        removed = p.remove_book(rid)
                    self.log.info("%s: '%s' %s", p.label, b.title,
                                  "removed (no longer in your Hardcover library)"
                                  if removed else "was already off your shelves")
                    out["removed"] += int(bool(removed))
                except Exception as e:
                    failed = True
                    out["failed"] += 1
                    self.log.error("%s: couldn't remove '%s' (%s); will try again later", p.label, b.title, e)
            if not failed and not self.dry:
                self.state.delete_book(b.ub_id)
                out["forgotten"] += 1
        return out

    # ---- Hardcover edition cleanup (the only writes to Hardcover; each one is a button press in the web UI)
    # ---- reading dates: Goodreads -> Hardcover (scan, then you pick what to apply)
    def start_dates_scan(self):
        if self.dates_job.get("running"):
            raise ValueError("A reading dates scan or update is already running")
        gr = self.provider("goodreads")
        if not gr:
            raise ValueError("Goodreads isn't available")
        self.dates_job = {"running": True, "phase": "scan", "items": [], "done": 0, "total": 0, "started": time.time(),
                          "finished": 0, "message": "Reading your Goodreads shelves…"}
        threading.Thread(target=self._dates_scan, args=(gr,), daemon=True, name="dates-scan").start()
        return self.dates_job

    def _dates_scan(self, gr):
        job = self.dates_job
        try:
            with self.busy("goodreads", timeout=CYCLE_WAIT, why="reading your Goodreads dates"):
                rows = gr.reading_dates(lambda n: job.update(message=f"Reading your Goodreads shelves… {n} books"))
            job["message"] = "Reading your Hardcover library…"
            hc_books = self.hc().reading_dates()
            linked = {str(link["remote_id"]): ub for ub,
                      link in self.state.links_for_service("goodreads") if link["remote_id"]}
            pairs = dates.pair_books(rows, hc_books, linked)
            items, partial = [], 0
            for b, g in sorted(pairs, key=lambda t: t[0]["title"].lower()):
                partial += sum(1 for r in g["reads"] for v in (r["started"], r["finished"]) if v and not dates.full(v))
                for n, ch in enumerate(dates.plan(b["reads"], g["reads"])):
                    items.append(dict(ch, key=f"{b['id']}:{n}", id=b["id"], title=b["title"],
                                      authors=", ".join(b["authors"]),
                                      gr_url=gr.book_url(g["id"]), result=""))
            job.update(items=items, gr_books=len(rows), hc_books=len(hc_books), matched=len(pairs), partial=partial,
                       message=f"{len(rows)} Goodreads books, {len(pairs)} matched in Hardcover: "
                               + (f"{len(items)} date change(s) to review" if items else "the dates already agree"))
            self.log.info("Reading dates: %s", job["message"])
        except Exception as e:
            self.log.error("Reading dates scan failed: %s", e)
            job["message"] = f"Failed: {e}"
        finally:
            job.update(running=False, finished=time.time())

    def hardcover_url(self, ub_id):
        """The book on Hardcover, at the edition your library entry uses (one lookup, then remembered)."""
        b = self.state.get_book(ub_id)
        if not b:
            raise KeyError("no such book")
        cache = self.__dict__.setdefault("_hc_urls", {})
        key = (b.book_id, b.edition_id)
        if key not in cache:
            hc = self.hc()
            slug = None
            if b.book_id:
                rows = hc._q("query($b: Int!) { books(where: {id: {_eq: $b}}, limit: 1) { slug } }",
                             {"b": int(b.book_id)})["books"]
                slug = rows[0]["slug"] if rows else None
            if not slug:
                from urllib.parse import quote
                return "https://hardcover.app/search?q=" + quote(b.title)
            cache[key] = f"https://hardcover.app/books/{slug}" + (f"/editions/{b.edition_id}" if b.edition_id else "")
        return cache[key]

    def apply_dates(self, keys):
        job = self.dates_job
        if job.get("running"):
            raise ValueError("A reading dates scan or update is already running")
        keys = set(keys or ())
        todo = [i for i in job.get("items") or [] if i["key"] in keys and not i["result"].startswith("✓")]
        if not todo:
            raise ValueError("Select at least one change")
        job.update(running=True, phase="apply", done=0, total=len(todo), message="Updating Hardcover…")
        threading.Thread(target=self._dates_apply, args=(todo,), daemon=True, name="dates-apply").start()
        return job

    def _dates_apply(self, todo):
        job, ok = self.dates_job, 0
        try:
            hc = self.hc()
            for it in todo:
                job["message"] = f"Updating '{it['title']}'…"
                try:
                    hc.set_read_dates(it["id"], it["read_id"], it["started"], it["finished"], it["was"])
                    it["result"] = "✓ updated in Hardcover"
                    ok += 1
                    self.log.info("Hardcover: '%s' %s: started %s, finished %s (from Goodreads)", it["title"],
                                  "read added" if it["op"] == "add" else "dates set", it["started"] or "-",
                                  it["finished"] or "-")
                except Exception as e:
                    it["result"] = f"error: {str(e)[:200]}"
                job["done"] += 1
            for ub in {it["id"] for it in todo if it["result"].startswith("✓")}:
                b = hc.fetch_one(ub)                             # the local copy keeps the latest finish date
                if b:
                    self.state.upsert_book(b, time.time())
            bad = len(todo) - ok
            job["message"] = f"Done: {ok} change(s) made in Hardcover" + (f", {bad} failed" if bad else "")
        except Exception as e:
            self.log.error("Reading dates update failed: %s", e)
            job["message"] = f"Failed: {e}"
        finally:
            job.update(running=False, finished=time.time())

    # ---- health check: what each service holds for every linked book, next to Hardcover (then you pick what to fix)
    def health_services(self):
        """The enabled services whose shelves can be read back, so they can be checked."""
        return [p for p in self.providers
                if p.enabled and (type(p).read_state is not Provider.read_state or "read_state" in vars(p))]

    def start_health_check(self, keys=None):
        if self.health_job.get("running"):
            raise ValueError("A health check or fix is already running")
        provs = [p for p in self.health_services() if not keys or p.key in keys]
        if not provs:
            raise ValueError("Pick at least one service to check")
        self.health_job = {"running": True, "phase": "check", "items": [], "done": 0, "total": 0,
                           "started": time.time(),
                           "finished": 0, "stop": False, "services": [p.label for p in provs],
                           "message": "Reading your Hardcover library…"}
        threading.Thread(target=self._health_worker, args=(provs,), daemon=True, name="health-check").start()
        return self.health_job

    def stop_health_check(self):
        self.health_job["stop"] = True
        return self.health_job

    @staticmethod
    def health_issues(b, p, remote):
        """What differs between Hardcover's book and what a service holds (read_state()). Each issue is
        {"what", "hc", "there", "fix"}: fix is "push" (send the book again: status and dates), "rating", "clear"
        (take the rating off) or None (nothing Heliograph can send: put it right on the service)."""
        out, known = [], remote.get("known") or set()
        if remote["status"] != b.status:
            out.append({"what": "status", "hc": b.status, "there": remote["status"] or "not on your shelves",
                        "fix": "push"})
            return out                                            # the rest follows the status
        if "rating" in known:
            want = p.normalize_rating(b.rating) if b.rating else None
            have = remote.get("rating")
            if (want is not None and (have is None or abs(have - want) > 1e-6)
                and (b.status == "read" or have is not None)):
                out.append({"what": "rating", "hc": b.rating, "there": have, "fix": "rating"})
            elif want is None and have is not None:
                out.append({"what": "rating", "hc": None, "there": have, "fix": "clear"})
        if b.status == "reading" and "reading_since" in known and b.reading_since:
            since = b.reading_since[:10]
            if remote.get("reading_since") != since:
                out.append({"what": "start date", "hc": since, "there": remote.get("reading_since"), "fix": "push"})
        if b.status == "read":
            fin, start = (b.finished_on or "")[:10], (b.started_on or "")[:10]
            fins, starts = sorted(remote.get("finished_dates") or ()), sorted(remote.get("started_dates") or ())
            if "finished_on" in known and fin and fin not in fins:
                out.append({"what": "finish date", "hc": fin, "there": ", ".join(fins) or None, "fix": "push"})
            elif "finished_on" in known and not fin and fins:
                out.append({"what": "finish date", "hc": None, "there": ", ".join(fins), "fix": None})
            if "started_on" in known and fin and start and start <= fin and start not in starts:
                out.append({"what": "start date", "hc": start, "there": ", ".join(starts) or None, "fix": "push"})
        return out

    def _health_worker(self, provs):
        job = self.health_job
        try:
            books = sorted(self.hc().fetch_library(), key=lambda b: (b.title or "").lower())
            todo, unlinked = [], {}
            for p in provs:
                links = dict(self.state.links_for_service(p.key))
                for b in books:
                    link = links.get(b.ub_id)
                    if not b.status or not self._allowed(p, b.status) or (link and link["skip"]):
                        continue
                    if not link or not link["remote_id"]:
                        unlinked[p.label] = unlinked.get(p.label, 0) + 1
                        continue
                    todo.append((b, p, link["remote_id"]))
            job.update(total=len(todo), unlinked=unlinked, errors=0)
            # a service that can read many books at once does so now
            for p in provs:
                if hasattr(p, "prefetch_read_states") and any(t[1] is p for t in todo) and not job.get("stop"):
                    job["message"] = f"{p.label}: reading your shelves…"
                    try:
                        with self.busy(p.key, timeout=CYCLE_WAIT, why="the health check"):
                            p.prefetch_read_states()
                    except Exception as x:
                        self.log.warning("Health check: %s: couldn't read your shelves up front (%s); "
                                         "book by book instead", p.label, x)
            for b, p, rid in todo:
                if job.get("stop"):
                    break
                job["message"] = f"{p.label}: '{b.title}'…"
                item = {"key": f"{b.ub_id}:{p.key}", "id": b.ub_id, "title": b.title,
                        "authors": ", ".join(b.authors or []),
                        "service": p.key, "label": p.label, "url": p.book_url(rid) if hasattr(p, "book_url") else None,
                        "issues": [], "result": ""}
                try:
                    with self.busy(p.key, timeout=CYCLE_WAIT, why="the health check"):
                        remote = p.read_state(rid)
                    if remote is not None:
                        item["issues"] = self.health_issues(b, p, remote)
                except Exception as x:
                    item["result"] = f"couldn't be read: {str(x)[:200]}"
                    job["errors"] += 1
                if item["issues"] or item["result"]:
                    job["items"].append(item)
                job["done"] += 1
            n = len([i for i in job["items"] if i["issues"]])
            job["message"] = ("Stopped: " if job.get("stop") else "") + (
                f"{job['done']} of {job['total']} checked: " + (f"{n} book(s) differ from Hardcover"
                                                                if n else "everything matches Hardcover")
                + (f", {job['errors']} couldn't be read" if job["errors"] else ""))
            self.log.info("Health check: %s", job["message"])
        except Exception as x:
            self.log.error("Health check failed: %s", x)
            job["message"] = f"Failed: {x}"
        finally:
            job.update(running=False, finished=time.time())

    def fix_health(self, keys):
        job = self.health_job
        if job.get("running"):
            raise ValueError("A health check or fix is already running")
        keys = set(keys or ())
        todo = [i for i in job.get("items") or [] if i["key"] in keys and any(x["fix"] for x in i["issues"])
                and not i["result"].startswith("✓")]
        if not todo:
            raise ValueError("Select at least one book to fix")
        job.update(running=True, phase="fix", done=0, total=len(todo), stop=False, message="Fixing…")
        threading.Thread(target=self._health_fix, args=(todo,), daemon=True, name="health-fix").start()
        return job

    def _health_fix(self, todo):
        job, ok = self.health_job, 0
        try:
            for it in todo:
                if job.get("stop"):
                    break
                p, ub = self.provider(it["service"]), it["id"]
                job["message"] = f"{it['label']}: '{it['title']}'…"
                try:
                    fixes = {x["fix"] for x in it["issues"] if x["fix"]}
                    if "push" in fixes:
                        # status, dates (they go with it), progress and rating
                        out = self.push_now(ub, p.key)
                        if out.get("error"):
                            raise ValueError(out["error"])
                    with self.busy(p.key, timeout=CYCLE_WAIT, why="the health check"):
                        b, rid = self.hc().fetch_one(ub), self.state.link(ub, p.key)["remote_id"]
                        if not b or not rid:
                            raise ValueError("the book is no longer linked, or no longer on Hardcover")
                        if "rating" in fixes and "push" not in fixes and b.rating:
                            p.set_rating(rid, b.rating, b)
                            self.state.save_link(ub, p.key, rating=b.rating)
                        if "clear" in fixes and not b.rating:
                            if not p.clear_rating(rid, b):
                                raise ValueError(f"{p.label} can't take a rating off from here: "
                                                 "remove it there yourself")
                            self.state.save_link(ub, p.key, rating=None)
                        left = self.health_issues(b, p, p.read_state(rid) or {"status": b.status})
                    fixable = [x for x in left if x["fix"]]
                    it["issues"] = left
                    if fixable:
                        it["result"] = "still differs: " + ", ".join(x["what"] for x in fixable)
                    else:
                        it["result"] = "✓ fixed" + (" (one thing left to do by hand)" if left else "")
                        ok += 1
                        self.log.info("Health check: '%s' put right on %s", it["title"], it["label"])
                except Exception as x:
                    it["result"] = f"error: {str(x)[:200]}"
                job["done"] += 1
            bad = len(todo) - ok
            job["message"] = f"Done: {ok} fixed" + (f", {bad} not" if bad else "")
        except Exception as x:
            self.log.error("Health check fix failed: %s", x)
            job["message"] = f"Failed: {x}"
        finally:
            job.update(running=False, finished=time.time())

    def hardcover_cleanup(self):
        lang = (self.common.get("preferred_language") or "").strip()
        if not lang:
            raise ValueError("Set a Preferred edition language in Settings first")
        return {"language": lang, "books": self.hc().edition_cleanup(lang)}

    def hardcover_editions(self, ub_id):
        """The editions of one of your Hardcover books to choose from (the most-read of each format), yours first,
        then ones in your preferred language."""
        from .bookorbit import HardcoverLookup
        b = self.state.get_book(int(ub_id)) or self.hc().fetch_one(int(ub_id))
        if not b:
            raise ValueError("That book isn't in your Hardcover library")
        look = HardcoverLookup(self.hc())
        eds = [dict(e) for e in look.editions(b.book_id)]
        slug = (look.book(b.book_id) or {}).get("slug")
        lang = (self.common.get("preferred_language") or "").strip().lower()
        for e in eds:
            e["yours"] = e["id"] == b.edition_id
        eds.sort(key=lambda e: (not e["yours"], bool(lang) and (e.get("language") or "").lower() != lang,
                                -(e.get("users") or 0)))
        for e in eds:
            e["url"] = f"https://hardcover.app/books/{slug}/editions/{e['id']}" if slug else None
        mine = next((e for e in eds if e["yours"]), {})
        book = {"id": str(b.book_id), "title": b.title, "authors": b.authors, "cover": b.cover or mine.get("cover"),
                "url": f"https://hardcover.app/books/{slug}" if slug else None}
        return {"current": b.edition_id, "book": book, "editions": eds}

    def hardcover_set_edition(self, ub_id, edition_id, any_language=False):
        lang = None if any_language else (self.common.get("preferred_language") or "").strip() or None
        res = self.hc().set_edition(int(ub_id), int(edition_id), lang)
        b = self.hc().fetch_one(int(ub_id))                     # refresh the local copy (title, ISBNs, pages)
        if b:
            self.state.upsert_book(b, time.time())
            self._edition_changed(b)
        self.log.info("Hardcover: '%s' now uses edition %s (was %s)%s", b.title if b else ub_id, res["new"], res["old"],
                      f"; {res['reads_moved']} reading session(s) moved too" if res["reads_moved"] else "")
        return res

    # ---- editions check: linked audiobook / other-language editions, and moving them to the right one
    def _edition_changed(self, b, wait=True):
        """Your Hardcover edition of a book changed (here or on Hardcover): BookOrbit takes it too, and each service
        is sent the book again, so what goes out fits the edition you have now."""
        def follow():
            try:
                self.bookorbit_follow_edition(b)
            except Exception as e:
                self.log.warning("BookOrbit: couldn't give '%s' your new Hardcover edition (%s)", b.title, e)
        if wait:
            follow()
        else:
            threading.Thread(target=follow, daemon=True, name="bookorbit-edition").start()
        self._send_again(b.ub_id)

    def _send_again(self, ub_id, keys=None):
        """Forget what was last sent for a book (to these services, or all), so the next sync sends it all, and run
        one now. It's remembered until it has gone out: a sync only looks at books that changed on Hardcover."""
        with self._again_lock:
            again = self._again()
            for p in self.providers:
                if keys is None or p.key in keys:
                    self.state.save_link(ub_id, p.key, status=None, pages=None, unit=None, held=None, rating=None,
                                         pushed_at=0)
                    again[f"{p.key}|{ub_id}"] = time.time()
            self.state.set("send_again", json.dumps(again))
        self.request_sync()

    def _again(self):
        try:
            again = json.loads(self.state.get("send_again") or "{}")
        except ValueError:
            again = {}
        return again if isinstance(again, dict) else {}

    def _sending_again(self, hc, seen):
        """The books of _send_again that haven't gone out yet, as they are on Hardcover now. One is done with once it's
        sent, unlinked or skipped, when its status isn't synced, or when you've been asked about it."""
        with self._again_lock:
            again, left, due = self._again(), {}, set()
            for k, since in again.items():
                key, _, ub = k.partition("|")
                p, b, link = self.provider(key), self.state.get_book(int(ub)), self.state.link(int(ub), key)
                asked = self._twin_shown(int(ub), key) and not self._twin_shown(int(ub), key, "answered")
                if (p and b and link["remote_id"] and not link["skip"] and not link["status"] and not asked
                        and self._allowed(p, b.status) and time.time() - since < MAX_SERVICE_HOLD):
                    left[k] = since
                    if p.enabled and not p.resting() and int(ub) not in seen:
                        due.add(int(ub))
            if left != again and not self.dry:
                self.state.set("send_again", json.dumps(left))
        return hc.fetch_some(sorted(due)) if due else []

    def start_edition_check(self, fix=False):
        if self.ed_job.get("running"):
            raise ValueError("An editions check is already running")
        provs = [p for p in self.providers if p.enabled and p.CHECKS_EDITIONS]
        if not provs:
            raise ValueError("None of the enabled services say which language or format an edition is")
        self.ed_job = {"running": True, "fix": bool(fix), "done": 0, "total": 0, "items": [], "started": time.time(),
                       "finished": 0, "message": "Checking…" if not fix else "Checking and fixing…",
                       "services": [p.label for p in provs]}
        threading.Thread(target=self._edition_worker, args=(provs, bool(fix)), daemon=True, name="editions").start()
        return self.ed_job

    def start_link_all(self):
        """Tools → Link everything: every book not linked on an enabled service gets linked (your shelves there first,
        then a search per book). Links only: nothing is sent to the services."""
        if self.link_job.get("running"):
            raise ValueError("Linking is already running")
        provs = [p for p in self.providers if p.enabled]
        if not provs:
            raise ValueError("No services are enabled")
        self.link_job = {"running": True, "done": 0, "total": 0, "message": "Starting…", "started": time.time(),
                         "linked": {}, "nomatch": {}, "unchecked": {}}
        threading.Thread(target=self._link_all_worker, args=(provs,), daemon=True, name="link-all").start()
        return self.link_job

    def _link_all_worker(self, provs):
        job = self.link_job
        try:
            linked = {k: v for k, v in self.link_from_libraries(provs, job).items() if v}
            todo, books = [], self.state.books()
            self.hydrate_books(books)                      # searches by ISBN need them; stored books have none
            for p in provs:
                for b in books:
                    link = self.state.link(b.ub_id, p.key)
                    if b.status and not link["remote_id"] and not link["skip"]:
                        todo.append((b, p, link))
            job["total"] = len(todo)
            nomatch, unchecked, streak, stopped = {}, {}, {}, set()
            for b, p, link in todo:
                job["done"] += 1
                if p.key in stopped:
                    unchecked[p.label] = unchecked.get(p.label, 0) + 1
                    continue
                job["message"] = f"{p.label}: searching for '{b.title}'"
                try:
                    with self.busy(p.key, timeout=600, why="linking everything"):
                        m = self._link(p, b, dict(link, link_failed_at=0), time.time())    # asked for: no 6-hour wait
                    streak[p.key] = 0
                    bucket = linked if m else nomatch
                    bucket[p.label] = bucket.get(p.label, 0) + 1
                except Exception as e:
                    unchecked[p.label] = unchecked.get(p.label, 0) + 1
                    streak[p.key] = streak.get(p.key, 0) + 1
                    self.log.warning("Link everything: %s, '%s': %s", p.label, b.title, str(e)[:150])
                    if streak[p.key] >= 3:
                        stopped.add(p.key)
                        self.log.warning("Link everything: %s failed 3 books in a row; "
                                         "skipping its other books this run", p.label)
                job.update(linked=dict(linked), nomatch=dict(nomatch), unchecked=dict(unchecked))
            job.update(linked=linked, nomatch=nomatch, unchecked=unchecked)
            n = sum(linked.values())
            job["message"] = ((f"Done: linked {n} book(s)" if n else "Done: nothing new to link")
                              + "".join(f" · {k}: {v} not found" for k, v in nomatch.items())
                              + "".join(f" · {k}: {v} not tried" for k, v in unchecked.items())
                              + (" (run it again later)" if unchecked else ""))
            self.log.info("Link everything: %s", job["message"])
        except Exception as e:
            self.log.error("Link everything failed: %s", e)
            job["message"] = f"Failed: {e}"
        finally:
            job.update(running=False, finished=time.time())

    def link_from_libraries(self, providers=None, job=None):
        """Books recorded at the first run have no link: read your shelves on each service and link every such book
        to the entry you already have there (ISBN, else the smart matcher's strict checks). One pass over your
        shelves per service, instead of a search per book. Also re-matched, unless you linked them by hand:
        - a book linked to an edition that isn't on your shelves, while an entry that is fits it (a search can pick
          another edition of a book you'd already shelved);
        - books linked to the same entry ("Batman: Dark Victory" on "Batman: The Long Halloween").
        A book's ISBN includes the ones of the entries it's linked to on your other services' shelves, as Hardcover
        often has none. -> {service label: books linked or moved}"""
        books, linked, shelves = self.state.books(), {}, {}
        provs = providers or [p for p in self.providers if p.enabled]
        self.hydrate_books(books)                          # stored books carry no ISBNs
        for p in provs:
            links = {b.ub_id: self.state.link(b.ub_id, p.key) for b in books}
            if not any(link["remote_id"] or not link["skip"] for link in links.values()):
                continue
            if job is not None:
                job["message"] = f"{p.label}: reading your shelves to link books to the entries you have there…"
            try:
                with self.busy(p.key, timeout=600, why="reading your shelves"):
                    entries = p.library()
            except Exception as e:
                self.log.warning("%s: couldn't read your shelves (%s); unlinked books there aren't checked", p.label, e)
                continue
            if entries is not None:
                shelves[p.key] = (entries, links)

        def forms(i):                                      # both ISBN forms; anything else (an ASIN) as it is
            return isbn_forms(i) or ({str(i).strip()} if i and str(i).strip() else set())

        def entry_isbns(x):
            return set().union(*(forms(i) for i in [x.get("isbn"), *(x.get("isbns") or ())]))
        isbn_of = {key: {str(x["id"]): entry_isbns(x) for x in entries} for key, (entries, _l) in shelves.items()}

        def hints(b, key):
            out = set().union(*(forms(i) for i in (b.isbn13, b.isbn10)))
            for other, (_e, links) in shelves.items():
                if other != key and links[b.ub_id]["remote_id"]:
                    out |= isbn_of[other].get(str(links[b.ub_id]["remote_id"]), set())
            return out

        for p in provs:
            if p.key not in shelves:
                continue
            entries, links = shelves[p.key]
            mine = {ub: str(link["remote_id"]) for ub, link in links.items() if link["remote_id"] and not link["skip"]}
            need = [b for b in books if not links[b.ub_id]["remote_id"] and not links[b.ub_id]["skip"]]
            shelved = {str(x["id"]) for x in entries}
            strays = {b.ub_id for b in books if b.status and b.ub_id in mine and not links[b.ub_id]["manual"]
                      and mine[b.ub_id] not in shelved}
            claims = {}
            for ub, rid in mine.items():
                claims.setdefault(rid, []).append(ub)
            shared, freed = set(), set()
            for rid, ubs in claims.items():
                if len(ubs) > 1:
                    movers = [ub for ub in ubs if not links[ub]["manual"]]
                    shared |= set(movers)
                    if len(movers) == len(ubs):            # nobody picked it by hand: whoever fits it best gets it back
                        freed.add(rid)
            taken = {str(link["remote_id"]) for _,
                     link in self.state.links_for_service(p.key) if link["remote_id"]} - freed
            free = [x for x in entries if str(x["id"]) not in taken]
            if (strays or shared) and free:
                need = need + [b for b in books if b.ub_id in strays | shared]
            n, loose = 0, {}
            for b in need:
                hint = hints(b, p.key)
                by_isbn = [x for x in free if hint & entry_isbns(x)]
                evals = ([] if len(by_isbn) == 1
                         else self.matcher.evaluate(b.title, b.authors, free, sorted(hint), b.total_pages))
                pick = by_isbn[0] if len(by_isbn) == 1 else next((r["cand"] for r in evals if r["ok"]), None)
                if pick:
                    n += self._shelf_link(p, b, links[b.ub_id], pick, self._why_moved(b, strays, shared))
                    free.remove(pick)
                else:
                    loose[b.ub_id] = (b, [str(r["cand"]["id"]) for r in evals if shelf_match(r)])
            # Your own shelves, not search results: the same author and the same title apart from a subtitle or series
            # tag ("The Sunlit Man (Cosmere)") is the book, as long as it's the only such entry and no other book wants
            # it.
            free_ids = {str(x["id"]): x for x in free}
            wanted = {}
            for _, ids in loose.values():
                for i in ids:
                    wanted[i] = wanted.get(i, 0) + 1
            for b, ids in loose.values():
                ids = [i for i in ids if i in free_ids]
                if len(ids) == 1 and wanted[ids[0]] == 1:
                    n += self._shelf_link(p, b, links[b.ub_id], free_ids[ids[0]], self._why_moved(b, strays, shared),
                                          why="same author; same title apart from a subtitle")
                    del free_ids[ids[0]]
            still = {}
            for b in books:
                link = self.state.link(b.ub_id, p.key)
                if link["remote_id"] and not link["skip"]:
                    still.setdefault(str(link["remote_id"]), []).append(b.title)
            for rid, titles in still.items():
                if len(titles) > 1:
                    self.log.warning("%s: %s are all linked to the same entry (%s); "
                                     "use Find edition… on the wrong ones",
                                     p.label, ", ".join(f"'{t}'" for t in titles), rid)
            linked[p.label] = n
            self.log.info("%s: linked %d book(s) to the entries already on your shelves (%d unlinked, %d on an edition "
                          "not on your shelves, %d sharing an entry)", p.label, n,
                          len([b for b in need if b.ub_id not in strays | shared]), len(strays), len(shared))
        return linked

    @staticmethod
    def _why_moved(b, strays, shared):
        return ("which isn't on them" if b.ub_id in strays else
                "which another book is linked to as well" if b.ub_id in shared else None)

    def _shelf_link(self, p, b, link, entry, moved, why=None):
        """Links b to entry; moved: why its old link was wrong (None for an unlinked book). -> 1 if it changed, else
        0."""
        rid = str(entry["id"])
        if moved and str(link["remote_id"]) == rid:
            return 0                                       # the book was where it belongs
        fields = dict(remote_id=rid, link_failed_at=0, suggest=None, error=None, error_at=0)
        if moved:
            fields["remote_pages"] = None                  # the old edition's page count
        self.state.save_link(b.ub_id, p.key, **fields)
        if moved:
            self.log.info("%s: '%s' moved to '%s' on your shelves (it was linked to %s, %s)",
                          p.label, b.title, entry.get("title") or rid, link["remote_id"], moved)
        elif why:
            self.log.info("%s: linked '%s' to '%s' on your shelves (%s)", p.label, b.title, entry.get("title") or rid,
                          why)
        return 1

    def _edition_worker(self, provs, fix):
        job, c = self.ed_job, self.common
        try:
            job["linked"] = self.link_from_libraries(provs, job)
            job["message"] = "Checking…" if not fix else "Checking and fixing…"
            todo = []
            for p in provs:
                for ub_id, link in self.state.links_for_service(p.key):
                    b = self.state.get_book(ub_id)
                    if b and link["remote_id"] and not link["skip"]:
                        todo.append((b, p, link))
            job["total"] = len(todo)
            # a service that fails three books in a row (say Goodreads' bot check) is left for this run: the rest of
            # its books are counted as not checked instead of each failing in turn
            streak, stopped, unchecked = {}, set(), {}
            for b, p, link in todo:
                rid = link["remote_id"]
                job["done"] += 1
                if p.key in stopped:
                    unchecked[p.label] = unchecked.get(p.label, 0) + 1
                    continue
                job["message"] = f"{p.label}: '{b.title}'"
                try:
                    item = self._check_one_edition(b, p, rid, fix)
                    streak[p.key] = 0
                except Exception as e:
                    item = {"problem": "couldn't check", "error": True, "result": f"error: {str(e)[:200]}"}
                    unchecked[p.label] = unchecked.get(p.label, 0) + 1
                    streak[p.key] = streak.get(p.key, 0) + 1
                    if streak[p.key] >= 3:
                        stopped.add(p.key)
                        self.log.warning("Editions check: %s failed 3 books in a row (%s); "
                                         "skipping its other books this run",
                                         p.label, str(e)[:150])
                if item:
                    item.update(id=b.ub_id, title=b.title, authors=", ".join(b.authors), service=p.key, label=p.label,
                                old=rid, old_url=p.book_url(rid))
                    job["items"].append(item)
            job["unchecked"] = unchecked
            bad = sum(1 for i in job["items"] if not i.get("error"))
            job["message"] = ((f"Done: {bad} book(s) on the wrong edition"
                               if bad else "Done: every checked edition is fine")
                              + (" (fixed where possible)" if fix and bad else "")
                              + "".join(f" · {label}: {n} not checked" for label, n in unchecked.items())
                              + (" (run it again later)" if unchecked else ""))
        except Exception as e:
            self.log.error("Editions check failed: %s", e)
            job["message"] = f"Failed: {e}"
        finally:
            job.update(running=False, finished=time.time())

    def _check_one_edition(self, b, p, rid, fix):
        """None if the linked edition is fine; else what's wrong and what was (or would be) done about it."""
        with self.busy(p.key, timeout=600, why="the editions check"):
            meta = p.check_edition(rid)
            problem = p.edition_problem(*meta, want_audio=b.audio) if meta else None
            soft = False
            if not problem and meta and b.audio and not is_audio(meta[1]):
                # you listened but the link is print/ebook: only a problem if the service has an audiobook edition
                problem, soft = f"{meta[1] or 'print'} edition, but you listened to it", True
            if not problem:
                return None
            hints = [i for i in (b.isbn13, b.isbn10) if i]
            # another edition of the same work first (keeps your entry, can move it); else a fresh search
            m = None
            if hasattr(p, "switch_edition"):
                m = p.finalize({"id": rid, "title": b.title, "authors": b.authors, "want_isbns": hints,
                                "want_audio": b.audio})
            if (not m or m.id == rid) and soft:
                return None                                      # no audiobook edition there: print is the right call
            if not m or m.id == rid:
                self.hydrate_book(b)
                m = p.find(b, self.common["link_by_isbn"], self.common["link_by_title"])
            if not m or m.id == rid:
                return {"problem": problem, "result": "no better edition found: link one by hand"}
            item = {"problem": problem, "new": m.id, "new_url": p.book_url(m.id), "moves_entry": bool(m.switch_from)}
            if not fix:
                item["result"] = ("would move your entry to the right edition" if m.switch_from
                                  else "would relink and send the current status to the right edition")
                return item
            self._move_entry(p, b, m, dry=False)
            self.state.save_link(b.ub_id, p.key, remote_id=m.id, remote_pages=m.pages, error=None, error_at=0)
            self.log.info("%s: '%s' relinked from %s (%s) to %s", p.label, b.title, rid, problem, m.id)
        if m.switch_from:
            item["result"] = "fixed: your entry was moved to the right edition"
        else:
            out = self.push_now(b.ub_id, p.key)                  # nothing to move: write the status there
            item["result"] = ("fixed: relinked and sent the current status"
                              + (f" ({out['error']})" if out["error"] else "")
                              + "; the old entry, if any, is still on the service")
        return item
    def _sleep(self, seconds):
        """Sleep, but wake early (returning False) if the import is cancelled."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.job.get("cancel"):
                return False
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))
        return not self.job.get("cancel")

    def _attach_log(self, job):
        """Capture everything the import thread logs, for the downloadable log."""
        engine = self
        try:
            self.import_dir.mkdir(parents=True, exist_ok=True)
            fh = open(self.import_dir / (job["log_name"] + ".log"), "a", encoding="utf-8")
        except OSError:
            fh = None
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

        class Capture(logging.Handler):
            def emit(self, rec):
                if rec.threadName != "import":
                    return
                line = fmt.format(rec).split("\n")[0]
                engine.job_entries.append(line)
                if len(engine.job_entries) > 50000:
                    del engine.job_entries[:5000]
                if fh:
                    try:
                        fh.write(line + "\n")
                        fh.flush()
                    except OSError:
                        pass
        h = Capture(level=logging.INFO)
        self.log.addHandler(h)
        return h, fh

    def _detach_log(self, h, fh):
        self.log.removeHandler(h)
        if fh:
            try:
                fh.close()
            except OSError:
                pass

    def _latest_log_file(self):
        try:
            files = sorted(self.import_dir.glob("import-*.log"), key=lambda f: f.stat().st_mtime)
        except OSError:
            return None
        return files[-1] if files else None

    def log_available(self):
        return bool(self.job_entries) or self._latest_log_file() is not None

    def export_log(self, fmt="txt"):
        """-> (bytes, filename, content-type)."""
        name = self.job.get("log_name") or "import"
        if fmt == "csv":
            if not self.job_results:
                raise KeyError("No import results to export yet")
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["time", "service", "book", "authors", "hardcover_id", "outcome", "detail"])
            for r in self.job_results:
                w.writerow([r["time"], r["service"], r["title"], r["authors"], r["id"], r["outcome"], r["detail"]])
            return out.getvalue().encode("utf-8-sig"), name + ".csv", "text/csv; charset=utf-8"
        if self.job_entries:
            text = "\n".join(self.job_entries) + "\n"
        else:
            f = self._latest_log_file()
            if not f:
                raise KeyError("No import log yet")
            text, name = f.read_text(encoding="utf-8", errors="replace"), f.stem
        return text.encode("utf-8"), name + ".txt", "text/plain; charset=utf-8"

    # --- one book on one service
    def _attempt(self, b, p, dry, skip_existing):
        """One try at syncing book b to provider p. Returns {pushed, skipped, error, auth, nomatch}."""
        out = {"pushed": 0, "skipped": False, "error": None, "auth": False, "nomatch": False}
        with self.busy(p.key, timeout=1800, why="the import"):
            st = dict(self.state.link(b.ub_id, p.key), status=None, pages=None, rating=None, pushed_at=0,
                      link_failed_at=0)
            if skip_existing:
                try:
                    st = self._compare_with_remote(b, p, st, dry, out)
                except AuthError as e:
                    out.update(error=str(e), auth=True)
                    return out
                except Exception as e:
                    out["error"] = f"couldn't read it from the service: {e}"[:300]
                    return out
                if st is None:                                      # no match on that service
                    out["nomatch"] = True
                    return out
            before = dict(out)
            n = self._sync(b, p, False, set(), dry=dry, st=st, outcome=out, flag=True)
            out["pushed"] = n
            if out["nomatch"]:
                out["error"] = None
            if skip_existing and n == 0 and not out["error"] and not out["nomatch"]:
                out["skipped"] = True
        return out

    def _import_item(self, b, p, dry, skip_existing):
        """_attempt with backoff: transient failures (timeouts, a Goodreads WAF page, a refresher that is busy) get
        retried."""
        tries = 0
        while True:
            out = self._attempt(b, p, dry, skip_existing)
            if not out["error"] or self.job.get("cancel"):
                return out
            delays = IMPORT_AUTH_DELAYS if out["auth"] else IMPORT_RETRY_DELAYS
            if tries >= len(delays):
                return out
            wait = delays[tries]
            tries += 1
            self.log.warning("%s: '%s' failed (%s) - retrying in %ds (%d/%d)", p.label, b.title, out["error"], wait,
                             tries, len(delays))
            self.job["message"] = f"{p.label}: retrying '{b.title}' in {wait}s…"
            if not self._sleep(wait):
                return out

    def _compare_with_remote(self, b, p, st, dry, outcome=None):
        """Read what the service already holds for this book and shape the 'last pushed' snapshot to match it, so the
        normal sync logic only writes what differs. Returns None if the book can't be matched on that service."""
        if not st["remote_id"]:
            self.hydrate_book(b)
            m = self._link(p, b, st, time.time(), dry, outcome=outcome, flag=True)
            if not m:
                return None
            st = dict(st, remote_id=m.id, remote_pages=m.pages)
        remote = p.read_state(st["remote_id"])
        if remote is None:                                       # service can't be read back: write as usual
            return st
        out = dict(st, status=remote["status"])
        if remote["status"] != b.status:
            return out                                           # missing or on another shelf: write everything
        known = remote.get("known") or set()
        if b.status == "reading":
            out["pages"] = b.position                            # on the right shelf: progress follows later updates
        elif b.status == "read":
            if b.rating:
                same = ("rating" not in known or remote.get("rating") is not None and
                        abs(remote["rating"] - p.normalize_rating(b.rating)) < 1e-6)
                out["rating"] = b.rating if same else None       # unreadable ratings are assumed right
            if b.finished_on and "finished_on" in known and b.finished_on[:10] not in remote.get("finished_dates", ()):
                # date differs: re-send the status (it carries the date)
                out["status"] = None
            start = (b.started_on or "")[:10]
            if (b.finished_on and start and start <= b.finished_on[:10] and "started_on" in known
                    and start not in remote.get("started_dates", ())):
                # the same for the start date, where a service keeps one
                out["status"] = None
        return out

    def hydrate_book(self, b):
        hydrate = getattr(self.hc(), "hydrate", None)
        if hydrate:
            hydrate(b)

    def hydrate_books(self, books):
        """ISBNs and page counts for many books (stored books have none): a query per 100 books, not per book."""
        hc = self.hc()
        try:
            if hasattr(hc, "hydrate_many"):
                hc.hydrate_many(books)
            else:
                for b in books:
                    self.hydrate_book(b)
        except HardcoverDailyLimit:
            raise
        except Exception as e:
            self.log.warning("Couldn't read the ISBNs of your Hardcover editions: %s", e)

    def cancel_import(self):
        if self.job.get("running"):
            self.job["cancel"] = True
            self.job["message"] = "Cancelling after the current book…"

    def _import_worker(self, provs, statuses, dry, skip_existing=False, only=None):
        job = self.job
        h, fh = self._attach_log(job)
        failed, unmatched, tripped, streak, by_id = {}, {}, set(), {}, {}

        def publish():
            job["failed_items"] = list(failed.values())
            job["unmatched"] = list(unmatched.values())
            job["errors"], job["nomatch"] = len(failed), len(unmatched)

        def record(b, p, out):
            k = (b.ub_id, p.key)
            base = {"id": b.ub_id, "title": b.title, "authors": ", ".join(b.authors), "service": p.key,
                    "label": p.label}
            job["pushed"] += out["pushed"]
            if out["error"]:
                kind, detail = "error", out["error"]
                failed[k] = dict(base, error=out["error"], auth=out["auth"])
            else:
                failed.pop(k, None)
                if out["nomatch"]:
                    kind, detail = "no match", "no confident match found - link it manually in the Books tab"
                    unmatched[k] = dict(base, suggestion=out.get("suggestion"))
                else:
                    unmatched.pop(k, None)
                    if out["skipped"]:
                        kind, detail = "skipped", "already up to date"
                        job["skipped"] += 1
                    elif out["pushed"]:
                        kind, detail = ("would update" if dry else "updated"), f"{out['pushed']} change(s)"
                    else:
                        kind, detail = "unchanged", ""
            self.job_results.append({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "service": p.label, "title": b.title,
                                     "authors": base["authors"], "id": b.ub_id, "outcome": kind, "detail": detail})
            publish()

        try:
            books = self.hc().fetch_library()
            books = [b for b in books if b.status in statuses]
            if only:
                ids = {u for u, _ in only}
                books = [b for b in books if b.ub_id in ids]
            by_id = {b.ub_id: b for b in books}
            job["total"] = len(books)
            job["message"] = "Previewing…" if dry else "Importing…"
            self.log.info("%s started for %s: %d book(s)%s", "Retry" if only else "Import", ", ".join(job["services"]),
                          len(books), " (preview only)" if dry else "")
            for b in books:
                if job["cancel"]:
                    break
                self.state.upsert_book(b, time.time())          # so flagged books always show up in the Books tab
                for p in provs:
                    if only and (b.ub_id, p.key) not in only:
                        continue
                    if p.key in tripped:
                        failed[(b.ub_id, p.key)] = {"id": b.ub_id, "title": b.title, "authors": ", ".join(b.authors),
                                                    "service": p.key, "label": p.label, "auth": True,
                                                    "error": "not attempted: login kept failing"}
                        publish()
                        continue
                    st0 = self.state.link(b.ub_id, p.key)
                    if st0["skip"] or not self._allowed(p, b.status):
                        continue
                    job["message"] = f"{'Previewing' if dry else 'Importing'} '{b.title}' → {p.label}"
                    out = self._import_item(b, p, dry, skip_existing)
                    record(b, p, out)
                    if out["auth"] and out["error"]:
                        streak[p.key] = streak.get(p.key, 0) + 1
                        if streak[p.key] >= IMPORT_BREAKER and p.key not in tripped:
                            tripped.add(p.key)
                            self.log.error("%s: %d logins in a row failed - pausing it for now, will retry at the end",
                                           p.label, streak[p.key])
                    else:
                        streak[p.key] = 0
                job["done"] += 1
                time.sleep(0.2)
            # ---- retry rounds for whatever failed (after a pause, and only once the service answers a login check)
            rounds = 0
            while failed and not job["cancel"] and rounds < IMPORT_ROUNDS:
                rounds += 1
                self.log.info("%d item(s) failed - retry round %d/%d in %ds", len(failed), rounds, IMPORT_ROUNDS,
                              IMPORT_ROUND_WAIT)
                job["message"] = f"Retry round {rounds}/{IMPORT_ROUNDS}: waiting {IMPORT_ROUND_WAIT}s…"
                if not self._sleep(IMPORT_ROUND_WAIT):
                    break
                for p in provs:
                    todo = [k for k in list(failed) if k[1] == p.key]
                    if not todo or job["cancel"]:
                        continue
                    try:
                        with self.busy(p.key, timeout=600, why="the import"):
                            p.check_auth()
                    except Exception as e:
                        self.log.warning("%s: still not ready (%s) - leaving %d item(s) for the next round", p.label, e,
                                         len(todo))
                        continue
                    tripped.discard(p.key)
                    for k in todo:
                        if job["cancel"]:
                            break
                        b = by_id.get(k[0])
                        if not b:
                            continue
                        job["message"] = f"Retry round {rounds}: '{b.title}' → {p.label}"
                        record(b, p, self._import_item(b, p, dry, skip_existing))
            if not dry and not job["cancel"]:
                for p in provs:
                    if not any(k[1] == p.key and v.get("auth") for k, v in failed.items()):
                        self.state.set(f"baselined:{p.key}", "1")
            left = len(failed)
            job["message"] = (("Cancelled" if job["cancel"] else "Preview finished" if dry else "Import finished")
                              + (f"; {left} item(s) still failing - see the list below" if left else ""))
        except Exception as e:
            self.log.error("Import failed: %s", e)
            job["message"] = f"Failed: {e}"
        finally:
            job.update(running=False, finished=time.time())
            publish()
            self.log.info("Import ended: %s (%d/%d books, %d update(s), %d error(s), %d unmatched)", job["message"],
                          job["done"], job["total"], job["pushed"], job["errors"], job["nomatch"])
            self._detach_log(h, fh)

    # ---- loop
    def request_sync(self):
        self.wake.set()

    def loop(self, stop: threading.Event):
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as e:
                self.log.error("Sync cycle failed: %s", e)
            wait = max(1, int(self.common["poll_interval_minutes"])) * 60
            self.status["next_run"] = time.time() + wait
            end = time.monotonic() + wait
            while not stop.is_set() and not self.wake.is_set() and time.monotonic() < end:
                stop.wait(1)
            self.wake.clear()
