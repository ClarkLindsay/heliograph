"""The BookOrbit integration: getting a BookOrbit library's Hardcover links right (the BookOrbit tool), the
6-hourly ebook switch, copying Hardcover ratings and reviews into BookOrbit, and marking your BookOrbit books as
owned on the services that can (Goodreads, StoryGraph, Pagebound).

Optional: nothing here runs unless BookOrbit is set up in Settings. The engine inherits these methods; they use its
state, config, log, Hardcover client and matcher. The only thing they send to your services is "owned".
"""
import hashlib
import re
import json
import threading
import time

from . import alerts, bookorbit, covershape, smartmatch, wantlist
from .hardcover import HardcoverDailyLimit
from .providers.base import AuthError

# the tool's groups, as both Tools and Settings name them
ISSUE_LABELS = {"want": "Left off Want to Read", "relink": "Wrong Hardcover book", "link": "Not linked yet",
                "edition": "Edition", "language": "Language", "ok": "Needs a look", "error": "Error"}

# a Goodreads book page: the host itself, not a link that merely mentions it
GOODREADS_BOOK = re.compile(r"\s*(?:https?://)?(?:www\.|m\.)?goodreads\.com/(?:\w+/)?book/show/(\d+)")

OWNED_EVERY = 6 * 3600           # with "mark as owned" on, BookOrbit books added since are marked this often
EBOOKS_EVERY = 6 * 3600          # how often audiobooks are checked for an ebook you've added since
STUCK_EVERY = 3600               # how often BookOrbit's progress sync to Hardcover is checked
STUCK_GAP = 2.0                  # percentage points Hardcover may trail BookOrbit by after BookOrbit says it synced
REVIEWS_EVERY = 3600             # how often BookOrbit's Personal Reviews are checked for Hardcover
LIBRARIES_FOR = 300              # the list of your BookOrbit libraries is looked at again after this long
SHELVES_EVERY = 3600             # a full copy of your picked BookOrbit shelves at least this often (each sync checks
                                 # BookOrbit for changed shelves and sends those straight away)
SHELF_ADDS = 300                 # at most this many books put on lists a run (Hardcover allows 5,000 calls a day)
HALF_STARS = (3, 12, 0)          # first BookOrbit whose Hardcover sync keeps half stars (bookorbit#2451)


def review_norm(text):
    from .engine import review_norm as norm         # shared with review syncing (imported late: no import cycle)
    return norm(text)


class BookOrbitJobs:
    cover_pause = 0.3                                    # seconds between cover uploads

    def _bo_init(self):
        self.bo_job = {"running": False}
        self.bo_stuck = None                             # books whose progress BookOrbit fails to get to Hardcover
        self.own_job = {"running": False}
        self.want_lock = threading.RLock()               # wantlist.py: the sync and the settings page share its list
        self.cover_job = {"running": False}
        # BookOrbit book key -> the last Hardcover search you ran for it
        self._bo_found = {}
        try:                                             # the last scan's list survives a restart
            saved = json.loads(self.state.get("bookorbit_job") or "null")
            if isinstance(saved, dict) and saved.get("items") is not None:
                self.bo_job = dict(saved, running=False)
        except (TypeError, ValueError, AttributeError):
            pass

    # ---- your BookOrbit books are copies you own: say so on every service that can
    def _owned_done(self, which="owned_marked"):
        """"service|remote id" sets: owned_marked = known to be marked owned there; owned_ours = marked by
        Heliograph (only those are ever unmarked: one you marked yourself is never touched)."""
        try:
            return set(json.loads(self.state.get(which) or "[]"))
        except ValueError:
            return set()

    def _owned_mark(self, key, changed):
        done, ours = self._owned_done(), self._owned_done("owned_ours")
        done.add(key)
        if changed:
            ours.add(key)
        self.state.set("owned_marked", json.dumps(sorted(done)))
        self.state.set("owned_ours", json.dumps(sorted(ours)))

    # when a job that only runs now and then last ran: name -> (state key, how often it runs)
    JOB_CLOCKS = {"bo_reviews": ("bookorbit_reviews_at", REVIEWS_EVERY),
                  "bo_progress": ("bookorbit_stuck_at", STUCK_EVERY),
                  "bo_ebooks": ("bookorbit_ebooks_at", EBOOKS_EVERY),
                  "bo_owned": ("owned_checked_at", OWNED_EVERY),
                  "bo_shelves": ("bo_shelves_at", SHELVES_EVERY)}

    def _job_ran(self, name, error=None):
        """A job beside the sync worked, or failed (error): kept for the alerts. One that failed runs again in
        alerts.JOB_RETRY instead of hours later."""
        if self.dry or not name:
            return
        if error is not None and name in self.JOB_CLOCKS:
            key, every = self.JOB_CLOCKS[name]
            self.state.set(key, str(time.time() - max(0, every - alerts.JOB_RETRY)))
        alerts.note_job(self.state, name, error)

    def _owned_ran(self, error):
        """After a run. One that failed is tried again in alerts.JOB_RETRY, not OWNED_EVERY."""
        if error is not None:
            self.log.error("Marking BookOrbit books as owned failed: %s (trying again in %d min)", error,
                           alerts.JOB_RETRY // 60)
        self._job_ran("bo_owned", error)

    def start_bookorbit_owned(self):
        if self.own_job.get("running"):
            raise ValueError("Already marking your BookOrbit books as owned")
        client = self.bookorbit()
        self.own_job = {"running": True, "started": time.time(), "finished": 0, "total": 0, "done": 0, "marked": 0,
                        "already": 0, "failed": 0, "not_linked": 0, "not_in_hardcover": 0, "errors": [],
                        "services": [], "message": "Reading your BookOrbit and Hardcover libraries..."}
        threading.Thread(target=self._bo_owned, args=(client,), daemon=True, name="bookorbit-owned").start()
        return self.own_job

    # ---- your BookOrbit shelves as Hardcover lists (and from there to the services, like any list)
    def picked_shelves(self, shelves):
        """The shelves to send: the ones you ticked, or with "*" all of them (smart ones too), including later ones."""
        raw = str(self.config["bookorbit"].get("shelves") or "").strip()
        if raw == "*":
            return [s for s in shelves if s.get("id") is not None]
        keys = {x.strip() for x in raw.split(",") if x.strip()}
        return [s for s in shelves if s.get("key") in keys]

    def bookorbit_shelves(self):
        """For Settings: your shelves, which are sent, and how the last run went."""
        shelves = self.bookorbit().shelves()
        on = {s["key"] for s in self.picked_shelves(shelves)}
        return {"shelves": [{"id": s["key"], "name": s.get("name") or "", "books": s.get("bookCount") or 0,
                             "smart": s["smart"], "on": s["key"] in on} for s in shelves],
                "all": str(self.config["bookorbit"].get("shelves") or "").strip() == "*",
                "last": json.loads(self.state.get("bo_shelves_last") or "null"), "running": self._shelves_running()}

    def pick_shelves(self, ids, every=False):
        if every:
            self.config["bookorbit"]["shelves"] = "*"
        else:
            known = {s["key"] for s in self.bookorbit().shelves()}
            self.config["bookorbit"]["shelves"] = ",".join(dict.fromkeys(str(i) for i in ids if str(i) in known))
        self.config.save()
        self.state.set("bo_shelves_at", "0")                     # the next cycle sends them, not in an hour
        return self.bookorbit_shelves()

    def _shelves_running(self):
        t = getattr(self, "_shelves_thread", None)
        return bool(t and t.is_alive())

    @staticmethod
    def _shelves_sig(picked):
        """What BookOrbit's shelf list says about the picked shelves: a shelf whose name, count or last change
        differs from last time has changed. (A smart shelf that swaps one book for another keeps its count: the
        full copy every SHELVES_EVERY catches that.)"""
        return json.dumps(sorted([s.get("key"), s.get("name"), s.get("bookCount"), s.get("workCount"),
                                  s.get("updatedAt")] for s in picked))

    def bookorbit_shelves_auto(self):
        """Each sync: one look at BookOrbit's shelf list, and a copy to Hardcover (in the background) only when a
        picked shelf changed, a big shelf has books left to send, or the hourly full copy is due. Nothing is asked of
        Hardcover otherwise."""
        c = self.config["bookorbit"]
        if self.dry:
            return
        if not (c.get("url") and c.get("api_key") and str(c.get("shelves") or "").strip()):
            alerts.forget_job(self.state, "bo_shelves")
            return
        if self._shelves_running():
            return
        try:
            picked = self.picked_shelves(self.bookorbit().shelves())
        except Exception as e:
            self.log.debug("BookOrbit: couldn't read your shelves: %s", e)
            self._job_ran("bo_shelves", e)
            return
        if not picked:
            return
        sig, last = self._shelves_sig(picked), json.loads(self.state.get("bo_shelves_last") or "{}") or {}
        due = time.time() - float(self.state.get("bo_shelves_at") or 0) >= SHELVES_EVERY
        if not (due or sig != self.state.get("bo_shelves_sig") or last.get("later")):
            return
        self.state.set("bo_shelves_at", str(time.time()))
        self.state.set("bo_shelves_sig", sig)
        self._shelves_thread = threading.Thread(target=self.copy_shelves, daemon=True, name="bookorbit-shelves")
        self._shelves_thread.start()

    def copy_shelves(self):
        """Each picked shelf -> the Hardcover list of the same name (made the first time, only you can see it).
        A book that comes onto the shelf goes on the list; one that leaves the shelf comes off, but only if Heliograph
        put it there. Books BookOrbit hasn't matched to Hardcover are skipped. Changes nothing on BookOrbit.
        Smart shelves work the same way: BookOrbit works out their books, and a book that stops matching comes off.
        A big first run is spread out: SHELF_ADDS books a run, the rest at the next syncs."""
        last = {"at": time.time(), "added": 0, "removed": 0, "skipped": 0, "made": [], "errors": []}
        try:
            client, hc = self.bookorbit(), self.hc()
            picked = self.picked_shelves(client.shelves())
            if not picked:
                return
            lists = hc.my_lists()
            ids = json.loads(self.state.get("bo_slug_ids") or "{}")
            for sh in picked:
                name = (sh.get("name") or "").strip()
                key = f"bo_shelf:{sh['key']}"
                st = json.loads(self.state.get(key) or "{}")
                slugs = [str(b.get("hardcoverId") or "") for b in client.shelf_books(sh["key"])]
                last["skipped"] += sum(1 for s in slugs if not s)
                unknown = [s for s in slugs if s and s not in ids]
                if unknown:
                    ids.update(hc.book_ids(unknown))
                    self.state.set("bo_slug_ids", json.dumps(ids))
                books = {int(ids[s]) for s in slugs if s in ids}
                last["skipped"] += sum(1 for s in slugs if s and s not in ids)
                lst = (next((x for x in lists if x["id"] == st.get("list")), None)
                       or next((x for x in lists if x["name"].strip().lower() == name.lower()), None))
                if not lst:
                    if not name or not books:            # nothing to put on it (say, only books of libraries you
                        continue                         # don't sync): no empty list made on Hardcover
                    lst = {"id": hc.create_list(name), "name": name, "books": {}}
                    lists.append(lst)
                    last["made"].append(name)
                    self.log.info("Hardcover: made the list '%s' for your BookOrbit shelf", name)
                prev = set(st["prev"]) if "prev" in st else None
                ours, failed = set(st.get("ours") or []), set()
                to_add, to_off = sorted(books - (prev or set()) - set(lst["books"])), sorted((prev or set()) - books)
                done = set()                                     # reached, whatever happened
                try:
                    for b in to_add:
                        done.add(b)
                        if last["added"] >= SHELF_ADDS:
                            failed.add(b)                            # not tried: counts as not seen, so it's next time
                            last["later"] = last.get("later", 0) + 1
                            continue
                        try:
                            lst["books"][b] = hc.add_to_list(lst["id"], b)
                            ours.add(b)
                            last["added"] += 1
                        except HardcoverDailyLimit:
                            failed.add(b)                        # not done: tried again next time
                            raise
                        except Exception as e:
                            failed.add(b)
                            last["errors"].append(f"{name}: {e}"[:200])
                    for b in to_off:
                        done.add(b)
                        if b not in ours or b not in lst["books"]:
                            ours.discard(b)
                            continue
                        try:
                            hc.take_off_list(lst["books"].pop(b))
                            ours.discard(b)
                            last["removed"] += 1
                        except HardcoverDailyLimit:
                            failed.add(b)                        # not done: tried again next time
                            raise
                        except Exception as e:
                            failed.add(b)
                            last["errors"].append(f"{name}: {e}"[:200])
                finally:
                    # a book that failed or wasn't reached counts as not seen yet (to add) or still seen (to take
                    # off): tried again next time. Saved even when Hardcover's daily limit stops the run midway.
                    again = failed | (set(to_add) | set(to_off)) - done
                    seen = (books - (again & set(to_add))) | (again & set(to_off))
                    self.state.set(key, json.dumps({"list": lst["id"], "prev": sorted(seen),
                                                    "ours": sorted(ours)}))
            if last["added"] or last["removed"]:
                self.log.info("BookOrbit shelves: %d book(s) put on your Hardcover lists, %d taken off",
                              last["added"], last["removed"])
        except Exception as e:
            last["errors"].append(str(e)[:200])
            self._job_ran("bo_shelves", e)
            self.log.warning("BookOrbit: couldn't copy your shelves to Hardcover: %s", e)
        else:                                                # a book it doesn't take: the usual wait, not 15 minutes
            alerts.note_job(self.state, "bo_shelves", "; ".join(last["errors"][:3]) or None)
        finally:
            last["errors"] = last["errors"][:20]
            self.state.set("bo_shelves_last", json.dumps(last))

    def bookorbit_follow_edition(self, b):
        """Your Hardcover edition of a book changed: BookOrbit's copy of it takes that edition too. BookOrbit sends
        its own edition with your progress, so otherwise the next page you read there puts the old one back.
        -> how many BookOrbit books were changed."""
        c = self.config["bookorbit"]
        if self.dry or not (c.get("url") and c.get("api_key")) or not (b.book_id and b.edition_id):
            return 0
        slug = (bookorbit.HardcoverLookup(self.hc()).book(b.book_id) or {}).get("slug")
        client, n = self.bookorbit(), 0
        for x in client.books():
            if str(x.get("hardcoverId") or "") not in {str(b.book_id), str(slug or "")} - {""}:
                continue
            if str(x.get("hardcoverEditionId") or "") == str(b.edition_id):
                continue
            if "hardcoverEditionId" in (x.get("lockedFields") or []):
                self.log.info("BookOrbit: '%s' keeps edition %s: its Hardcover edition is locked there",
                              x.get("title") or b.title, x.get("hardcoverEditionId"))
                continue
            client.update(x["id"], {"hardcoverEditionId": str(b.edition_id)})
            self.log.info("BookOrbit: '%s' now uses Hardcover edition %s (was %s), as on Hardcover",
                          x.get("title") or b.title, b.edition_id, x.get("hardcoverEditionId"))
            n += 1
        return n

    def bookorbit_owned_auto(self):
        """With the setting on: every OWNED_EVERY, mark the BookOrbit books added since (the rest are remembered)."""
        c = self.config["bookorbit"]
        if not (c.get("url") and c.get("api_key") and c.get("mark_owned")):
            alerts.forget_job(self.state, "bo_owned")
            self.state.set("bo_owned_errors", "{}")
            return
        if self.own_job.get("running"):
            return
        if time.time() - float(self.state.get("owned_checked_at") or 0) < OWNED_EVERY:
            return
        self.state.set("owned_checked_at", str(time.time()))
        self.start_bookorbit_owned()

    def _bo_owned(self, client):
        job, done = self.own_job, self._owned_done()
        try:
            by, lib = {}, {}
            for b in self.hc().fetch_library():
                lib[b.ub_id] = b
                for k in (b.slug, b.book_id):
                    if k:
                        by[str(k)] = b.ub_id
            ubs, missing = {}, 0
            for bo in client.books():
                ub = by.get(str(bo.get("hardcoverId") or ""))
                if ub:
                    ubs[ub] = bo.get("title") or ""
                else:
                    missing += 1                     # not in your Hardcover library, so not on your services either
            job["not_in_hardcover"] = missing
            provs = self.owned_providers()
            job["services"] = ["Hardcover"] + [p.label for p in provs]
            # Hardcover's Owned list first: it's what Hardcover shows, and the source "Sync owned books" follows
            _, on_list = self.hc().owned_list()
            for ub, title in ubs.items():
                b = lib[ub]
                if not b.book_id:
                    continue
                if b.book_id in on_list:
                    job["already"] += 1
                    continue
                try:
                    if self.hc().add_owned(b.book_id, b.edition_id):
                        job["marked"] += 1
                        self.log.info("Hardcover: '%s' added to your Owned list (it's in your BookOrbit library)",
                                      title)
                except Exception as e:
                    job["failed"] += 1
                    job["errors"].append({"title": title, "service": "Hardcover", "error": str(e)[:200]})
            work = []
            for ub, title in ubs.items():
                for p in provs:
                    link = self.state.link(ub, p.key)
                    if link["skip"]:
                        continue
                    if not link["remote_id"]:
                        job["not_linked"] += 1
                    elif f"{p.key}|{link['remote_id']}" in done:
                        job["already"] += 1
                    else:
                        work.append((ub, title, p, link["remote_id"]))
            job["total"], dead, wrong = len(work), set(), {}
            try:
                old = json.loads(self.state.get("bo_owned_errors") or "{}")
            except ValueError:
                old = {}
            job["message"] = f"Marking {len(work)} book(s) as owned..." if work else "Nothing new to mark"
            for ub, title, p, rid in work:
                if p.key in dead:
                    job["done"] += 1
                    continue
                b = self.state.get_book(ub)
                try:
                    with self.busy(p.key, timeout=120, why="marking your BookOrbit books as owned"):
                        changed = p.set_owned(rid, b)
                    if changed:
                        job["marked"] += 1
                        self.log.info("%s: '%s' marked as owned (it's in your BookOrbit library)", p.label, title)
                    else:
                        job["already"] += 1
                    done.add(f"{p.key}|{rid}")
                    self._owned_mark(f"{p.key}|{rid}", changed)
                except AuthError as e:
                    dead.add(p.key)
                    job["failed"] += 1
                    job["errors"].append({"title": title, "service": p.label, "error": str(e)[:200]})
                    self.log.error("%s: %s - stopped marking books as owned there", p.label, e)
                except Exception as e:
                    job["failed"] += 1
                    job["errors"].append({"title": title, "service": p.label, "error": str(e)[:200]})
                    self.log.warning("%s: couldn't mark '%s' as owned: %s", p.label, title, e)
                    key = f"{p.key}|{rid}"
                    wrong[key] = {"title": title, "what": "marked as owned", "error": str(e)[:300],
                                  "n": (old.get(key) or {}).get("n", 0) + 1}
                job["done"] += 1
            job["message"] = (f"Done: {job['marked']} marked as owned, {job['already']} already were"
                              + (f", {job['failed']} failed" if job["failed"] else ""))
            if job["marked"] or job["failed"]:
                self.log.info("Mark as owned: %s", job["message"])
            self.state.set("bo_owned_errors", json.dumps(wrong))
            hc_bad = [x for x in job["errors"] if x["service"] == "Hardcover"]
            if hc_bad:                                       # a book it doesn't take: the usual wait, not 15 minutes
                alerts.note_job(self.state, "bo_owned",
                                f"Hardcover didn't take '{hc_bad[0]['title']}': {hc_bad[0]['error']}")
            else:
                self._owned_ran(None)
        except Exception as e:
            job["message"] = f"Stopped: {e}"
            self._owned_ran(e)
        finally:
            job.update(running=False, finished=time.time())

    # ---- BookOrbit: right Hardcover book + edition for every book, English, language normalised
    def bookorbit(self):
        """A BookOrbit client that sees only the books of the libraries you sync (Settings -> BookOrbit)."""
        c = self.config["bookorbit"]
        client = bookorbit.BookOrbitClient(c.get("url"), c.get("api_key"))
        client.only = self._bo_libraries_on(client)
        return client

    # ---- which BookOrbit libraries are synced
    def _bo_library_list(self, client, fresh=False):
        """[{"id", "name", "books"}] of your BookOrbit libraries, looked at every LIBRARIES_FOR seconds. When
        BookOrbit can't be asked, the last list it gave; None if it never gave one (an older BookOrbit, or a key
        without access)."""
        now, kept = time.time(), getattr(self, "_bo_libs", None)
        if not fresh and kept and kept[0] == client.url and now - kept[1] < LIBRARIES_FOR:
            return kept[2]
        try:
            libs = [{"id": int(x["id"]), "name": str(x.get("name") or ""), "books": x.get("bookCount")}
                    for x in client.libraries() if x.get("id") is not None]
            self.state.set("bo_libraries", json.dumps(libs))
        except Exception as e:
            self.log.debug("BookOrbit: couldn't read your libraries: %s", e)
            libs = json.loads(self.state.get("bo_libraries") or "null")
            if libs is None:
                return None
        self._bo_libs = (client.url, now, libs)
        return libs

    def _bo_libraries_seen(self, libs):
        """The libraries you have chosen about. The first time, the ones there are then: they keep syncing as before."""
        seen = json.loads(self.state.get("bo_libraries_seen") or "null")
        if seen is None:
            seen = [x["id"] for x in libs]
            self.state.set("bo_libraries_seen", json.dumps(seen))
        return {int(i) for i in seen}

    def _bo_libraries_off(self):
        raw = str(self.config["bookorbit"].get("libraries_off") or "")
        return {int(x) for x in raw.split(",") if x.strip().isdigit()}

    def _bo_libraries_on(self, client):
        """The ids of the libraries whose books Heliograph works with, or None for all (BookOrbit never said which there
        are). A library made after you chose is left out until you tick it: a new library never sends its books to
        Hardcover by itself."""
        libs = self._bo_library_list(client)
        if libs is None:
            return None
        seen, off = self._bo_libraries_seen(libs), self._bo_libraries_off()
        return {x["id"] for x in libs if x["id"] in seen and x["id"] not in off}

    def bookorbit_libraries(self):
        """For Settings: your libraries, which are synced, and which are new (not synced until you tick them)."""
        c = self.config["bookorbit"]
        client = bookorbit.BookOrbitClient(c.get("url"), c.get("api_key"))
        libs = self._bo_library_list(client, fresh=True)
        if libs is None:
            raise bookorbit.BookOrbitError("BookOrbit didn't list your libraries (it may be too old, or the API key "
                                           "can't see them): every library is synced")
        seen, off = self._bo_libraries_seen(libs), self._bo_libraries_off()
        return {"libraries": [dict(x, on=x["id"] in seen and x["id"] not in off, new=x["id"] not in seen)
                              for x in libs]}

    def pick_libraries(self, ids):
        """Sync the libraries ticked (ids), and none of the others, now or later, until ticked."""
        c = self.config["bookorbit"]
        libs = self._bo_library_list(bookorbit.BookOrbitClient(c.get("url"), c.get("api_key")), fresh=True)
        if libs is None:
            raise bookorbit.BookOrbitError("BookOrbit didn't list your libraries")
        known, on = {x["id"] for x in libs}, {int(i) for i in ids}
        c["libraries_off"] = ",".join(str(i) for i in sorted(known - on))
        self.config.save()
        self.state.set("bo_libraries_seen", json.dumps(sorted(known | self._bo_libraries_seen(libs))))
        return self.bookorbit_libraries()

    def _bo_seen(self):
        try:
            return json.loads(self.state.get("bookorbit_seen") or "{}")
        except (TypeError, ValueError):
            return {}

    def start_bookorbit_scan(self, full=False):
        if self.bo_job.get("running"):
            raise ValueError("A BookOrbit scan or update is already running")
        client = self.bookorbit()
        self.bo_job = {"running": True, "phase": "scan", "items": [], "done": 0, "total": 0, "skipped": 0,
                       "started": time.time(), "finished": 0, "message": "Reading your BookOrbit library…"}
        threading.Thread(target=self._bo_scan, args=(client, bool(full)), daemon=True, name="bookorbit").start()
        return self.bo_job

    def _bo_scan(self, client, full):
        job, seen = self.bo_job, None
        try:
            books = client.books()
            job["total"] = len(books)
            look, seen, items = bookorbit.HardcoverLookup(self.hc()), self._bo_seen(), []
            job["items"] = items                         # the page sees the list grow as the scan goes
            library = self._bo_library()
            aside = self._bo_aside()

            def right(b):                                # already right: listed under Done, from BookOrbit's own data
                hid, eid = b.get("hardcoverId"), b.get("hardcoverEditionId")
                items.append({"id": b["id"], "key": str(b["id"]), "title": b.get("title") or "",
                              "authors": b.get("authors") or [],
                              "kind": bookorbit.kind(b), "changes": {}, "problem": None, "fix": "right", "pick": False,
                              "result": "✓ already right",
                              "why": [f"Hardcover “{hid}”" + (f", edition {eid}" if eid else "")],
                              "book": {"id": hid, "slug": hid, "title": ""}, "edition": {"id": eid} if eid else None,
                              "isbn13": b.get("isbn13"), "isbn10": b.get("isbn10"),
                              "source": {k: b.get(k)
                                         for k in ("files", "hardcoverId", "hardcoverEditionId", "language")}})

            for b in books:
                sig = bookorbit.signature(b)
                if str(b["id"]) in aside:                # you set it aside (not on Hardcover): listed, never looked up
                    items.append({"id": b["id"], "key": str(b["id"]), "title": b.get("title") or "",
                                  "authors": b.get("authors") or [],
                                  "kind": bookorbit.kind(b), "changes": {}, "why": [], "problem": None, "fix": "aside",
                                  "result": "", "pick": False, "isbn13": b.get("isbn13"), "isbn10": b.get("isbn10"),
                                  "source": {k: b.get(k)
                                             for k in ("files", "hardcoverId", "hardcoverEditionId", "language")}})
                    job["items"] = items
                elif not full and seen.get(str(b["id"])) == sig and not self._bo_reads_differ(b, library):
                    job["skipped"] += 1
                    right(b)
                else:
                    job["message"] = f"Checking '{b.get('title')}' on Hardcover…"
                    try:
                        p = bookorbit.plan_book(b, look, self.matcher, library, wantlist.chosen(self))
                    except HardcoverDailyLimit:
                        raise
                    except Exception as e:
                        p = {"id": b["id"], "title": b.get("title") or "", "authors": b.get("authors") or [],
                             "changes": {},
                             "kind": bookorbit.kind(b), "isbn13": b.get("isbn13"), "isbn10": b.get("isbn10"),
                             "source": {k: b.get(k)
                                        for k in ("files", "hardcoverId", "hardcoverEditionId", "language")},
                             "why": [], "fix": "error", "problem": f"couldn't check: {str(e)[:150]}"}
                    if p["fix"] == "ok" and not p.get("problem"):
                        seen[str(b["id"])] = sig
                        right(b)
                    else:
                        p.update(key=str(b["id"]), result="", pick=bool(p["changes"]))
                        items.append(p)
                        job["items"] = items
                job["done"] += 1
            counts = {}
            for p in items:
                counts[p["fix"]] = counts.get(p["fix"], 0) + 1
            job["counts"] = counts
            work = [p for p in items if p["fix"] != "right"]
            fixable = sum(1 for p in work if p["changes"])
            aside_n = sum(1 for p in work if p["fix"] == "aside")
            look_n = len(work) - fixable - aside_n
            right_n = counts.get("right", 0)
            if work:
                job["message"] = (f"{len(books)} books: {fixable} to fix" + (f", {look_n} to look at" if look_n else "")
                                  + (f", {aside_n} set aside" if aside_n else "")
                                  + (f", {right_n} already right" if right_n else ""))
            else:
                job["message"] = f"All {len(books)} books have the right Hardcover book, edition and language"
            self.log.info("BookOrbit: %s", job["message"])
        except HardcoverDailyLimit as e:
            # stop cleanly: what's checked is kept (and skipped next time), the rest waits for the reset
            job["message"] = (f"Paused after {job['done']} of {job['total']} books: {e}. Scan again then to carry on; "
                              "books already checked are skipped")
            self.log.warning("BookOrbit scan: %s", job["message"])
        except Exception as e:
            self.log.error("BookOrbit scan failed: %s", e)
            job["message"] = f"Failed: {e}"
        finally:
            if seen is not None:
                self.state.set("bookorbit_seen", json.dumps(seen))
            job.update(running=False, finished=time.time())
            if seen is not None:
                self.bookorbit_show_left(books)
            self._bo_save()

    def bookorbit_show_left(self, books):
        """List the books left off Want to Read (wantlist.py) with the tool's other issues, so they can be fixed there.
        One the scan already has something to say about keeps that."""
        if self.bo_job.get("running"):
            return                                       # done again when the scan ends
        left, items = wantlist.left_out(self), list(self.bo_job.get("items") or [])
        at = {p["id"]: n for n, p in enumerate(items)}
        for b in books:
            old = items[at[b["id"]]] if b["id"] in at else None
            if b["id"] not in left:
                if old and old["fix"] == "want":         # settled since
                    old.update(fix="right", problem=None, same=None, result=old["result"] or "✓ settled")
                if old:
                    old.pop("want_left", None)
                continue
            if old and old["fix"] not in ("right", "want") and not old["result"]:
                old["want_left"] = True                  # listed once, under its own problem
                continue
            why, same = left[b["id"]]
            p = {"id": b["id"], "key": str(b["id"]), "title": b.get("title") or "", "authors": b.get("authors") or [],
                 "kind": bookorbit.kind(b), "changes": {}, "why": [], "fix": "want", "result": "", "pick": False,
                 "problem": why, "same": same, "isbn13": b.get("isbn13"), "isbn10": b.get("isbn10"),
                 "cover": str(b.get("coverVersion") or "1") if b.get("hasCover") else "",
                 "source": {k: b.get(k) for k in ("files", "hardcoverId", "hardcoverEditionId", "language")},
                 "current": {k: b.get(k) for k in ("hardcoverId", "hardcoverEditionId", "language")}}
            if old:
                items[at[b["id"]]] = p
            else:
                items.append(p)
        self.bo_job["items"] = items
        self._bo_save()

    def bookorbit_open_issues(self):
        """The tool's books still to fix, as Settings shows them: the same list, so fixing one clears it from both."""
        out = []
        for p in self.bo_job.get("items") or []:
            if (p.get("result") or "").startswith("✓") or p.get("fix") in ("right", "aside"):
                continue
            out.append({"key": p["key"], "id": p["id"], "title": p["title"], "fix": p["fix"],
                        "label": ISSUE_LABELS.get(p["fix"], p["fix"]), "problem": p.get("problem"),
                        "same": p.get("same"), "want_left": p["fix"] == "want" or bool(p.get("want_left"))})
        return out

    def bookorbit_left_settled(self, book_id):
        """You said a left-out book's match is right."""
        for p in self.bo_job.get("items") or []:
            if p["id"] == book_id and p["fix"] == "want":
                p.update(result="✓ goes on your Want to Read", problem=None, same=None)
                self._bo_save()

    def apply_bookorbit(self, keys):
        job = self.bo_job
        if job.get("running"):
            raise ValueError("A BookOrbit scan or update is already running")
        keys = set(keys or ())
        todo = [p for p in job.get("items") or [] if p["key"] in keys and (p["changes"] or p.get("suggestion"))
                and not p["result"].startswith("✓")]
        if not todo:
            raise ValueError("Select at least one change")
        client = self.bookorbit()
        job.update(running=True, phase="apply", done=0, total=len(todo), message="Updating BookOrbit…")
        threading.Thread(target=self._bo_apply, args=(client, todo), daemon=True, name="bookorbit-apply").start()
        return job

    def _bo_apply(self, client, todo):
        job, ok = self.bo_job, 0
        seen = self._bo_seen()
        try:
            look = None
            for p in todo:
                try:
                    # ticked with only a suggestion: use it
                    if p.get("suggestion") and "hardcoverId" not in p["changes"]:
                        look = look or bookorbit.HardcoverLookup(self.hc())
                        s = p["suggestion"]
                        book = {"id": s["id"], "slug": s.get("slug"), "title": s["title"],
                                "authors": s.get("authors") or []}
                        self._bo_link(p, book, self._bo_edition_for(p, look, book), "the suggestion", client)
                        seen = self._bo_seen()
                        ok += 1
                        job["done"] += 1
                        continue
                    client.update(p["id"], p["changes"])
                    p["result"] = "✓ updated"
                    ok += 1
                    self.log.info("BookOrbit: '%s' %s", p["title"],
                                  ", ".join(f"{k}={v}" for k, v in p["changes"].items()))
                    if not p.get("problem"):
                        seen[str(p["id"])] = bookorbit.signature(dict(p.get("source") or {}, **p["changes"]))
                except Exception as e:
                    p["result"] = f"error: {str(e)[:200]}"
                job["done"] += 1
            self.state.set("bookorbit_seen", json.dumps(seen))
            job["message"] = (f"Done: {ok} book(s) updated in BookOrbit"
                              + (f", {len(todo) - ok} failed" if ok < len(todo) else ""))
        except Exception as e:
            job["message"] = f"Failed: {e}"
        finally:
            job.update(running=False, finished=time.time())
            self._bo_save()

    def _bo_save(self):
        """Keep the list (not the running flag) so a restart doesn't cost another scan."""
        try:
            self.state.set("bookorbit_job",
                           json.dumps({k: v for k, v in self.bo_job.items() if k != "running"}, default=str))
        except Exception as e:
            self.log.debug("BookOrbit: couldn't save the list: %s", e)

    def _bo_library(self):
        """{Hardcover slug or book id: the edition in your Hardcover library}: a book you've read keeps that edition
        in BookOrbit. A few Hardcover requests (the library comes in pages of 100)."""
        lib = bookorbit.Library()
        for b in self.hc().fetch_library():
            if b.book_id:
                lib.owned.append({"id": b.book_id, "slug": b.slug, "title": b.title, "authors": list(b.authors)})
            if b.edition_id:
                if b.slug:
                    lib[b.slug] = b.edition_id
                if b.book_id:
                    lib[str(b.book_id)] = b.edition_id
        self._bo_lib = lib
        return lib

    def _bo_reads_differ(self, bo, library):
        """A book checked before whose BookOrbit edition isn't your Hardcover library's, or that your library has
        under another Hardcover record: check it again."""
        hid = str(bo.get("hardcoverId") or "")
        mine = library.get(hid) if hid else None
        if mine:
            return (str(mine) != str(bo.get("hardcoverEditionId") or "")
                    and "hardcoverEditionId" not in (bo.get("lockedFields") or []))
        if not hid or "hardcoverId" in (bo.get("lockedFields") or []):
            return False
        found, _ = bookorbit.owned_match(library, bo.get("title") or "", list(bo.get("authors") or []), self.matcher,
                                         near=True)
        return bool(found) and hid not in (str(found["cand"]["id"]), str(found["cand"].get("slug") or ""))

    def _bo_aside(self):
        try:
            return json.loads(self.state.get("bookorbit_aside") or "{}")
        except (TypeError, ValueError):
            return {}

    def bookorbit_set_aside(self, key, aside=True):
        """A book that isn't on Hardcover (and won't be): scans list it under "Set aside" and never look it up.
        aside=False puts it back, to be checked on the next scan."""
        p = self._bo_item(key)
        saved = self._bo_aside()
        if aside:
            saved[str(p["id"])] = p["title"]
            p.update(fix_was=p.get("fix") if p.get("fix") != "aside" else p.get("fix_was"), fix="aside", changes={},
                     suggestion=None, problem=None, result="", why=[])
        else:
            saved.pop(str(p["id"]), None)
            seen = self._bo_seen()
            seen.pop(str(p["id"]), None)                 # make sure the next scan looks at it
            self.state.set("bookorbit_seen", json.dumps(seen))
            p.update(fix=p.get("fix_was") or "ok", problem="will be checked on the next scan", result="")
        self.state.set("bookorbit_aside", json.dumps(saved))
        self._bo_save()
        self.log.info("BookOrbit: '%s' %s", p["title"],
                      "set aside (not on Hardcover)" if aside else "back in the checks")
        return p

    def _bo_item(self, key):
        p = next((x for x in self.bo_job.get("items") or [] if x["key"] == key), None)
        if not p:
            raise KeyError("that book isn't in the BookOrbit list (scan again)")
        if self.bo_job.get("running"):
            raise ValueError("Wait for the BookOrbit scan or update to finish")
        return p

    def _bo_link(self, p, book, ed, how, client=None):
        """Write the Hardcover book + edition you chose (and the language fix, if any) to BookOrbit."""
        changes = {"hardcoverId": book.get("slug") or str(book["id"]), "hardcoverEditionId": str(ed["id"])}
        if p["changes"].get("language"):
            changes["language"] = p["changes"]["language"]
        (client or self.bookorbit()).update(p["id"], changes)
        p.update(changes=changes, result="✓ updated", problem=None, suggestion=None, same=None, book=book, edition=ed,
                 why=[f"{how}: “{book['title']}”, "
                      f"{ed.get('edition_format') or ed.get('format') or 'edition'} {ed['id']}"])
        seen = self._bo_seen()
        seen[str(p["id"])] = bookorbit.signature(dict(p.get("source") or {}, **changes))
        self.state.set("bookorbit_seen", json.dumps(seen))
        self._bo_save()
        wantlist.you_matched(self, p["title"], int(book["id"]))
        self.log.info("BookOrbit: '%s' linked to Hardcover '%s' (%s), edition %s", p["title"], book["title"], how,
                      ed["id"])
        return p

    def _bo_edition_for(self, p, look, book):
        lib = getattr(self, "_bo_lib", None)
        if lib is None:
            try:
                lib = self._bo_library()
            except Exception:
                lib = {}
        mine = bookorbit.library_edition(lib, book)
        if mine:
            return {"id": mine, "edition_format": "your Hardcover library's edition", "format": None}
        ed = bookorbit.pick_edition(look.editions(book["id"]), p["kind"],
                                    [i for i in (p.get("isbn13"), p.get("isbn10")) if i])
        if not ed:
            raise ValueError(f"Hardcover has no English edition of “{book['title']}”: "
                             "paste the edition's URL to use it anyway")
        return ed

    def bookorbit_use_suggestion(self, key):
        """You accepted a suggested Hardcover book: work out its edition and write both."""
        p = self._bo_item(key)
        if not p.get("suggestion"):
            raise KeyError("no suggestion for that book")
        look = bookorbit.HardcoverLookup(self.hc())
        s = p["suggestion"]
        book = {"id": s["id"], "slug": s.get("slug"), "title": s["title"], "authors": s.get("authors") or []}
        return self._bo_link(p, book, self._bo_edition_for(p, look, book), "the suggestion")

    def bookorbit_search(self, key, query=None):
        """Hardcover's search results for one book in the list, each with the matcher's verdict (one Hardcover
        request)."""
        p = self._bo_item(key)
        look = bookorbit.HardcoverLookup(self.hc())
        query = (query or "").strip()
        cands = look.search(query, []) if query else look.search(smartmatch.clean_title(p["title"]), p["authors"])
        isbns = [i for i in (p.get("isbn13"), p.get("isbn10")) if i]
        for c in cands:
            c["isbn"] = next((i for i in isbns if i in c.get("isbns", ())), None)
        self._bo_found[key] = cands
        out = []
        for r in self.matcher.evaluate(p["title"], p["authors"], cands, isbns):
            c = r["cand"]
            out.append({"id": c["id"], "slug": c.get("slug"), "title": c["title"], "authors": c["authors"][:3],
                        "users": c.get("users"), "pages": c.get("pages"), "cover": c.get("cover"),
                        "url": f"https://hardcover.app/books/{c.get('slug') or c['id']}",
                        "match": {"ok": r["ok"], "blocked": r["blocked"], "confidence": round(r["confidence"], 2),
                                  "reasons": r["reasons"]}})
        return {"results": out}

    def bookorbit_add_to_hardcover(self, key, ref):
        """A book Hardcover doesn't have: added to Hardcover from its Goodreads page (a link or its number), then
        linked here."""
        p = self._bo_item(key)
        m = GOODREADS_BOOK.match(ref or "") or re.fullmatch(r"\s*(\d+)\s*", ref or "")
        if not m:
            raise ValueError("Paste the book's Goodreads link, like https://www.goodreads.com/book/show/12345")
        hc = self.hc()
        book_id, ed_id = hc.add_to_catalog(m.group(1))
        book, ed = None, None
        for wait in (0, 2, 8):                        # a new book can take a moment to be readable
            time.sleep(wait)
            look = bookorbit.HardcoverLookup(hc)
            book = look.book(book_id)
            if book:
                break
        if not book:
            raise ValueError(f"Hardcover added it (book {book_id}) but hasn't shown it yet: try Find on Hardcover in "
                             "a minute")
        if ed_id:
            ed, _ = look.edition(ed_id)
        self.log.info("BookOrbit: '%s' added to Hardcover from Goodreads (%s) as book %s", p["title"], m.group(1),
                      book_id)
        return self._bo_link(p, book, ed or self._bo_edition_for(p, look, book), "added to Hardcover from Goodreads")

    def bookorbit_link(self, key, ref):
        """You picked a search result, or pasted a Hardcover book / edition: link it (the edition picked for your
        files unless you pasted one)."""
        if GOODREADS_BOOK.match(str(ref)):              # not on Hardcover: added from its Goodreads page
            return self.bookorbit_add_to_hardcover(key, ref)
        p = self._bo_item(key)
        what, ident = bookorbit.parse_ref(str(ref))
        look = bookorbit.HardcoverLookup(self.hc())
        if what == "edition":
            ed, book = look.edition(ident)
            if not ed:
                raise ValueError(f"Hardcover has no edition {ident}")
            return self._bo_link(p, book, ed, "your edition")
        book = look.book(ident)
        if not book:
            raise ValueError(f"Hardcover has no book “{ident}”")
        found = self._bo_found.get(key) or []
        idx = next((n for n, c in enumerate(found) if str(c["id"]) == str(book["id"]) or c.get("slug") == ident), None)
        if idx is not None:                              # chosen from the search: the matcher learns from it
            isbns = [i for i in (p.get("isbn13"), p.get("isbn10")) if i]
            try:
                if self.matcher.learn(p["title"], p["authors"], found, idx, isbns):
                    self.state.set("match_weights", json.dumps(self.matcher.weights))
                    self.state.set("match_learned", str(int(self.state.get("match_learned") or 0) + 1))
            except Exception as e:
                self.log.debug("matcher didn't learn from the BookOrbit pick: %s", e)
        return self._bo_link(p, book, self._bo_edition_for(p, look, book), "your choice")

    def _bo_sent(self):
        try:
            return json.loads(self.state.get("bookorbit_sent") or "{}")
        except (TypeError, ValueError):
            return {}

    def bookorbit_from_hardcover(self, books=None):
        """Hardcover leads: your star rating and review there are copied to the BookOrbit book linked to it.
        - Ratings: BookOrbit 3.12.0+ takes half stars; a quarter star (or a half star on an older BookOrbit, whose
          Hardcover sync would send the rounded value back over yours) leaves BookOrbit's rating blank rather than
          rounding it. A rating is also skipped while BookOrbit's reading status disagrees with Hardcover's: a rating
          change makes BookOrbit re-sync the book, status included.
        - Reviews: into the Personal Review. A different note you wrote in BookOrbit isn't replaced unless
          "overwrite reviews" is on; deleting a review on Hardcover doesn't delete the note.
        books: the books this cycle looked at; the first run (or books=None) goes through your whole library."""
        c = self.config["bookorbit"]
        if self.dry:
            return 0
        if not (c.get("url") and c.get("api_key") and c.get("from_hardcover")):
            self.state.set("bookorbit_from_hc_missed", "")
            return 0
        sent = self._bo_sent()
        first = books is None or self.state.get("bookorbit_from_hc_done") != "1"
        missed = self.state.get("bookorbit_from_hc_missed") == "1"      # a run failed: its books are looked at again
        # ratings held back (BookOrbit out of step with Hardcover) are retried hourly: you may have fixed BookOrbit
        retry = ((missed or any(v.get("rating_skip") for v in sent.values()))
                 and time.time() - float(self.state.get("bookorbit_retry_at") or 0) > 3600)
        if first or retry:
            books = self.hc().fetch_library()
            self.state.set("bookorbit_retry_at", str(time.time()))
        books = [b for b in books if b.rating or b.review or str(b.ub_id) in sent]
        if not books and not first:
            return 0
        self.state.set("bookorbit_from_hc_missed", "1")      # until this run is through
        client = self.bookorbit()
        try:                                                 # does a rating change make BookOrbit sync the book?
            hs = client.hardcover_settings()
            guarded = bool(hs.get("effectiveEnabled", hs.get("enabled", True))
                           and hs.get("autoSyncOnRatingChange", True))
        except Exception:
            guarded = True
        try:
            halves = (client.version() or (0,)) >= HALF_STARS
        except Exception:
            halves = False                                   # unsure: whole stars only, as before
        held = 0
        by_hc = {}
        for bo in client.books():
            if bo.get("hardcoverId"):
                by_hc.setdefault(str(bo["hardcoverId"]), []).append(bo)
        n, bad = 0, []
        for b in books:
            matches = by_hc.get(b.slug or "") or by_hc.get(str(b.book_id or "")) or []
            mine = sent.setdefault(str(b.ub_id), {})
            for bo in matches:
                try:
                    n += self._bo_copy(client, b, bo, mine, guarded, halves)
                    held += bool(mine.get("rating_skip"))
                except Exception as e:
                    self.log.warning("BookOrbit: couldn't update '%s': %s", bo.get("title") or b.title, e)
                    bad.append(f"'{bo.get('title') or b.title}': {e}")
            if not mine:
                sent.pop(str(b.ub_id), None)
        self.state.set("bookorbit_sent", json.dumps(sent))
        if held and self.state.get("bookorbit_held_hint") != str(held):
            self.state.set("bookorbit_held_hint", str(held))
            self.log.info("BookOrbit: %d rating(s) held back because BookOrbit's status, dates or edition differ from "
                          "Hardcover's. Turning off \"sync on rating change\" in BookOrbit's Hardcover settings lets "
                          "Heliograph copy them all safely", held)
        if first:
            self.state.set("bookorbit_from_hc_done", "1")
            self.log.info("BookOrbit: ratings and reviews copied from Hardcover (%d change(s))", n)
        if bad:
            raise RuntimeError(f"{len(bad)} book(s) not updated: {bad[0]}")
        if first or retry or not missed:
            self.state.set("bookorbit_from_hc_missed", "")
        return n

    def _bo_copy(self, client, b, bo, mine, guarded=True, halves=False):
        n, title, locked = 0, bo.get("title") or b.title, set(bo.get("lockedFields") or [])
        # rating: whole stars on any BookOrbit; half stars from 3.12.0, whose Hardcover sync sends them back unrounded
        r = float(b.rating) if b.rating else None
        step = 2 if halves else 1                            # 2: half stars, 1: whole stars only
        fits = r is not None and (r * step).is_integer() and 1 / step <= r <= 5
        want = (int(r) if r.is_integer() else r) if fits else None
        if r and not fits and mine.get("rating_note") != b.rating:
            self.log.info("BookOrbit: '%s' is rated %s on Hardcover; BookOrbit only takes %s, so its rating is left "
                          "blank", title, b.rating, "half stars" if halves else
                          "whole stars before 3.12.0 (update BookOrbit to copy half stars)")
            mine["rating_note"] = b.rating
        have = bo.get("ratingExact") if bo.get("ratingExact") is not None else bo.get("rating")
        clear_ok = b.rating or mine.get("rating") is not None        # only clear a rating Heliograph put there,
        # or one Hardcover no longer has whole
        if want != have and (want is not None or (clear_ok and have is not None)) and "rating" not in locked:
            why = bookorbit.out_of_step(bo, b) if guarded else None
            if why:
                if mine.get("rating_skip") != why:          # said once, not every cycle
                    self.log.info("BookOrbit: '%s' rating not copied: %s. A rating change makes BookOrbit sync "
                                  "the book to Hardcover (status, dates and edition included)", title, why)
                    mine["rating_skip"] = why
            else:
                mine.pop("rating_skip", None)
                if halves:
                    client.set_rating(bo["id"], want)
                    bo["ratingExact"] = want
                else:
                    client.update(bo["id"], {"rating": want})
                bo["rating"] = want
                self.log.info("BookOrbit: '%s' rating %s", title, want if want is not None else "cleared")
                n += 1
        else:
            mine.pop("rating_skip", None)                    # nothing to copy (any more)
        now = bo.get("ratingExact") if bo.get("ratingExact") is not None else bo.get("rating")
        mine["rating"] = want if now == want else mine.get("rating")
        # review (not while BookOrbit's Personal Reviews go the other way, to Hardcover)
        sig = None if self.config["bookorbit"].get("reviews_to_hardcover") else self.review_sig(b)
        if sig and mine.get("review") not in (sig, "kept:" + sig):
            note = (client.book(bo["id"]) or {}).get("personalNote") or ""
            if note and review_norm(note) == review_norm(b.review):
                mine["review"] = sig
            elif (note and not (mine.get("review") and not str(mine["review"]).startswith("kept:"))
                  and not self.common.get("overwrite_reviews")):
                self.log.info("BookOrbit: '%s' has a different Personal Review that Heliograph didn't write: "
                              "left alone (Settings → overwrite reviews to replace it)", title)
                mine["review"] = "kept:" + sig
            else:
                client.set_note(bo["id"], b.review)
                mine["review"] = sig
                self.log.info("BookOrbit: '%s' review copied from Hardcover (%d characters)", title, len(b.review))
                n += 1
        return n

    def bookorbit_reviews_to_hardcover(self, force=False):
        """BookOrbit leads for reviews: a Personal Review you write or change in BookOrbit becomes your Hardcover
        review, and from there goes to the other services like any Hardcover review. Checked hourly: BookOrbit's book
        list doesn't include the review, so each book linked to Hardcover is read. Clearing a Personal Review never
        deletes the Hardcover review. A different Hardcover review that Heliograph didn't write is replaced only when
        "overwrite reviews" is on.
        With cawpile_in_reviews, your CAWPILE scores are the review's last line. A book you scored but didn't review
        gets just that line, and only where Hardcover has no review of yours: the line never replaces one.
        -> the number of reviews written."""
        c = self.config["bookorbit"]
        if self.dry or not (c.get("url") and c.get("api_key") and c.get("reviews_to_hardcover")):
            return 0
        if not force and time.time() - float(self.state.get("bookorbit_reviews_at") or 0) < REVIEWS_EVERY:
            return 0
        self.state.set("bookorbit_reviews_at", str(time.time()))
        def sig(text):
            return hashlib.sha1(review_norm(text).encode()).hexdigest()[:16]
        try:
            seen = json.loads(self.state.get("bookorbit_reviews_seen") or "{}")   # BookOrbit id -> review handled
        except (TypeError, ValueError):
            seen = {}
        client, lib, done, n = self.bookorbit(), None, set(), 0
        try:
            for bo in client.books():
                if not bo.get("hardcoverId"):
                    continue
                key, title = str(bo["id"]), bo.get("title") or "?"
                try:
                    d = client.book(bo["id"]) or {}
                except Exception as e:
                    self.log.debug("BookOrbit: couldn't read the Personal Review of '%s': %s", title, e)
                    continue
                note = (d.get("personalNote") or "").strip()
                line = bookorbit.cawpile_line(d.get("cawpile")) if c.get("cawpile_in_reviews") else None
                text = "\n\n".join(t for t in (bookorbit.without_cawpile(note), line) if t) if line else note
                if not text or seen.get(key) == sig(text) or (not note and seen.get("scores:" + key) == sig(text)):
                    continue                                 # nothing to send, or already handled
                if lib is None:                              # Hardcover is only read once there's something to send
                    lib = {}
                    for b in self.hc().fetch_library():
                        for k in (b.slug, b.book_id):
                            if k:
                                lib.setdefault(str(k), b)
                b = lib.get(str(bo["hardcoverId"]))
                if not b or b.ub_id in done:                 # not in your Hardcover library (yet), or written this pass
                    continue
                theirs = sig(b.review) if b.review else None
                if theirs == sig(text):
                    seen[key] = theirs
                elif not note and theirs and bookorbit.without_cawpile(b.review):
                    self.log.info("BookOrbit: '%s' has a review on Hardcover and none in BookOrbit: CAWPILE scores not "
                                  "added", title)
                    seen["scores:" + key] = sig(text)        # said once; new scores ask again
                elif (note and theirs and theirs not in (seen.get(key), sig(note))
                      and not self.common.get("overwrite_reviews")):
                    self.log.info("BookOrbit: '%s' has a different review on Hardcover that Heliograph didn't write: "
                                  "left alone (Settings → overwrite reviews to replace it)", title)
                    seen[key] = sig(text)                    # said once; a new edit in BookOrbit asks again
                else:
                    self.hc().set_review(b.ub_id, text)
                    b.review, seen[key] = text, sig(text)
                    done.add(b.ub_id)
                    self.log.info("BookOrbit: '%s' review copied to Hardcover (%d characters%s)", title, len(text),
                                  ", with CAWPILE scores" if line else "")
                    n += 1
        finally:
            self.state.set("bookorbit_reviews_seen", json.dumps(seen))
        return n

    def bookorbit_check_progress(self, force=False):
        """Books you're reading whose progress BookOrbit says it sent to Hardcover, but Hardcover doesn't have:
        BookOrbit
        is writing to a Hardcover read that was deleted (BookOrbit bug #2362: Hardcover accepts the write and changes
        nothing, and BookOrbit logs it as synced). Checked hourly; -> [{title, bookorbit, hardcover}], also kept in
        self.bo_stuck for the dashboard. Only books whose main file is an ebook: an audiobook's position isn't
        readable."""
        c = self.config["bookorbit"]
        if not (c.get("url") and c.get("api_key")):
            self.bo_stuck = []
            return []
        if (not force and getattr(self, "bo_stuck", None) is not None
                and time.time() - float(self.state.get("bookorbit_stuck_at") or 0) < STUCK_EVERY):
            return self.bo_stuck
        self.state.set("bookorbit_stuck_at", str(time.time()))
        client = self.bookorbit()
        hs = client.hardcover_settings()
        if not (hs.get("effectiveEnabled", hs.get("enabled")) and hs.get("autoSyncOnProgressUpdate", True)):
            self.bo_stuck = []
            return []
        lib = {}
        for b in self.hc().fetch_library():
            if b.status == "reading":
                for k in (b.slug, b.book_id):
                    if k:
                        lib[str(k)] = b
        cands = []
        for bo in client.books():
            hb = lib.get(str(bo.get("hardcoverId") or ""))
            if not hb or (bo.get("readStatus") or {}).get("status") != "reading":
                continue
            primary = next((f for f in bo.get("files") or [] if f.get("role") == "primary"), None)
            if primary and (primary.get("format") or "").lower() in bookorbit.AUDIO:
                continue
            ss = client.sync_state(bo["id"])
            if ss.get("syncError") or not ss.get("lastSyncedAt"):
                continue                                 # a failure BookOrbit shows itself, or never synced
            prog = [p for p in client.progress(bo["id"]) if p.get("updatedAt") and p.get("percentage") is not None]
            if not prog or max(p["updatedAt"] for p in prog) > ss["lastSyncedAt"]:
                continue                                 # read further since: BookOrbit hasn't sent that yet
            cands.append((bo, hb, max(float(p["percentage"]) for p in prog)))
        have = self.hc().read_progress([hb.ub_id for _, hb, _ in cands])
        stuck, before = [], {s["title"] for s in getattr(self, "bo_stuck", None) or []}
        for bo, hb, pct in cands:
            on_hc = have.get(hb.ub_id)
            if on_hc is not None and pct - on_hc >= STUCK_GAP:
                title = bo.get("title") or hb.title
                stuck.append({"title": title, "bookorbit": round(pct), "hardcover": round(on_hc)})
                if title not in before:
                    self.log.warning("BookOrbit: '%s' is at %d%% in BookOrbit, which says it sent that to "
                                     "Hardcover, but Hardcover has %d%%. BookOrbit is probably writing to a "
                                     "Hardcover read that was deleted (BookOrbit bug #2362)",
                                     title, round(pct), round(on_hc))
        self.bo_stuck = stuck
        return stuck

    # ---- one shape for every cover: audiobook covers square, ebook covers one portrait shape
    def start_bookorbit_covers(self, apply=False, ratio=""):
        """List the BookOrbit covers that are off-shape; with apply, reshape them and upload them back."""
        if self.cover_job.get("running"):
            raise ValueError("Already working on your BookOrbit covers")
        try:
            want = covershape.parse_ratio(ratio)
        except covershape.CoverError as e:
            raise ValueError(str(e))
        client = self.bookorbit()
        self.cover_job = {"running": True, "started": time.time(), "finished": 0, "apply": bool(apply), "total": 0,
                          "done": 0, "changed": 0, "failed": 0, "seen": 0, "ratio": 0, "items": [],
                          "message": "Reading your BookOrbit covers..."}
        threading.Thread(target=self._bo_covers, args=(client, bool(apply), want), daemon=True,
                         name="bookorbit-covers").start()
        return self.cover_job

    def _bo_covers(self, client, apply, want):
        j = self.cover_job
        try:
            def reading(n, total):
                j["done"], j["total"] = n, total
            ratio, items, seen = covershape.find(client, want, progress=reading)
            j.update(ratio=round(ratio, 4), seen=seen, items=items, done=0, total=len(items) if apply else 0)
            if apply and items:
                j["message"] = "Reshaping covers..."
                backups = self.import_dir.parent / "cover-backup"
                for i in items:
                    if i["locked"]:
                        i["result"] = "skipped: cover locked in BookOrbit"
                    else:
                        try:
                            covershape.fix(client, i, ratio, backup_dir=backups)
                            i["result"] = "changed"
                            j["changed"] += 1
                            time.sleep(self.cover_pause)     # BookOrbit may rewrite the book's files after each one
                        except Exception as e:
                            i["result"] = f"failed: {e}"[:200]
                            j["failed"] += 1
                    j["done"] += 1
                self.log.info("BookOrbit covers: %d reshaped, %d failed (originals in %s)", j["changed"], j["failed"],
                              backups)
            n = len(items)
            j["message"] = ((f"Changed {j['changed']} cover(s)" + (f", {j['failed']} failed" if j["failed"] else ""))
                            if apply and items else
                            f"{n} of {seen} covers are a different shape"
                            if n else f"All {seen} covers are the same shape")
        except Exception as e:
            j["message"] = f"Stopped: {e}"
            self.log.warning("BookOrbit covers: %s", e)
        finally:
            j.update(running=False, finished=time.time())

    def bookorbit_ebooks(self, force=False):
        """An audiobook you've since added an ebook to: switch its Hardcover edition to the ebook (if you allow it)."""
        c = self.config["bookorbit"]
        if not (c.get("url") and c.get("api_key") and c.get("auto_ebook")):
            return 0
        last = float(self.state.get("bookorbit_ebooks_at") or 0)
        if not force and time.time() - last < EBOOKS_EVERY:
            return 0
        self.state.set("bookorbit_ebooks_at", str(time.time()))
        seen, n = self._bo_seen(), 0
        try:
            client = self.bookorbit()
            look, lib = None, None
            for b in client.books():
                was = (seen.get(str(b["id"])) or "").split("|")[0]
                if was != "audio" or bookorbit.kind(b) != "ebook" or not b.get("hardcoverId"):
                    continue
                look = look or bookorbit.HardcoverLookup(self.hc())
                if lib is None:
                    lib = self._bo_library()
                p = bookorbit.plan_book(b, look, self.matcher, lib, wantlist.chosen(self))
                edit = {k: v for k, v in p["changes"].items() if k in ("hardcoverEditionId", "language")}
                if "hardcoverEditionId" in edit and "hardcoverId" not in p["changes"]:
                    client.update(b["id"], edit)
                    n += 1
                    self.log.info("BookOrbit: '%s' now has an ebook: Hardcover edition switched to %s", b.get("title"),
                                  edit["hardcoverEditionId"])
                seen[str(b["id"])] = bookorbit.signature(dict(b, **edit))
            self.state.set("bookorbit_seen", json.dumps(seen))
            self._job_ran("bo_ebooks")
        except Exception as e:
            self._job_ran("bo_ebooks", e)
            self.log.warning("BookOrbit ebook check failed: %s", e)
        return n

