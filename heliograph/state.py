import json
import sqlite3
import threading
from pathlib import Path
from .hardcover import Book


class State:
    """What we last pushed to each service per Hardcover user_book, plus a local copy of the library for the web UI."""
    LINK_COLS = ("remote_id", "remote_pages", "status", "pages", "rating", "pushed_at", "link_failed_at",
                 "manual", "skip", "error", "error_at", "suggest", "review", "unit", "held", "dates", "read_id")
    DEFAULT = dict(remote_id=None, remote_pages=None, status=None, pages=None, rating=None, pushed_at=0,
                   link_failed_at=0, manual=0, skip=0, error=None, error_at=0, suggest=None, review=None,
                   # dates: the read dates last sent; unit: what `pages` counts ("page" or "percent"); held: progress
                   # waiting for you
                   # read_id: the Hardcover read those dates belong to
                   unit=None, held=None, dates=None, read_id=None)

    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.RLock()
        self.db.executescript("""
          create table if not exists kv(k text primary key, v text);
          create table if not exists links(
            ub_id integer, service text, remote_id text, remote_pages integer, status text, pages integer,
            rating real, pushed_at real default 0, link_failed_at real default 0,
            manual integer default 0, skip integer default 0, error text, error_at real default 0, suggest text,
            primary key(ub_id, service));
          create table if not exists books(
            ub_id integer primary key, title text, authors text, status text, pages integer, total_pages integer,
            rating real, isbn13 text, isbn10 text, book_id integer, edition_id integer, finished_on text, seen_at real,
            audio integer default 0, seconds integer, total_seconds integer);
          create table if not exists history(
            id integer primary key autoincrement, ub_id integer, service text, at real, kind text, detail text,
            n integer default 1, last_at real);
          create index if not exists history_book on history(ub_id, id);""")
        have = {r[1] for r in self.db.execute("pragma table_info(links)")}      # upgrade databases from older versions
        for name, ddl in (("manual", "integer default 0"), ("skip", "integer default 0"),
                          ("error", "text"), ("error_at", "real default 0"), ("suggest", "text"),
                          ("review", "text"), ("unit", "text"), ("held", "text"), ("dates", "text"),
                          ("read_id", "integer")):
            if name not in have:
                self.db.execute(f"alter table links add column {name} {ddl}")
        have = {r[1] for r in self.db.execute("pragma table_info(books)")}
        for name, ddl in (("audio", "integer default 0"), ("seconds", "integer"), ("total_seconds", "integer"),
                          ("cover", "text"), ("reads", "text"), ("hc_updated", "text")):
            if name not in have:
                self.db.execute(f"alter table books add column {name} {ddl}")
        self.db.commit()

    # ---- kv
    def get(self, k, default=None):
        with self.lock:
            r = self.db.execute("select v from kv where k=?", (k,)).fetchone()
        return r[0] if r else default

    def set(self, k, v):
        with self.lock:
            self.db.execute("insert or replace into kv values(?,?)", (k, v))
            self.db.commit()

    def forget(self, k):
        with self.lock:
            self.db.execute("delete from kv where k=?", (k,))
            self.db.commit()

    # ---- links
    def _row(self, r):
        d = dict(zip(self.LINK_COLS, r))
        for k in ("manual", "skip", "pushed_at", "link_failed_at", "error_at"):
            d[k] = d[k] or 0
        return d

    def link(self, ub_id, service):
        with self.lock:
            r = self.db.execute(f"select {','.join(self.LINK_COLS)} from links where ub_id=? and service=?",
                                (ub_id, service)).fetchone()
        return self._row(r) if r else dict(self.DEFAULT)

    def save_link(self, ub_id, service, **fields):
        with self.lock:                                     # read and write together: two threads can't undo each other
            cur = self.link(ub_id, service)
            cur.update(fields)
            self.db.execute(
                f"insert or replace into links(ub_id,service,{','.join(self.LINK_COLS)}) "
                f"values(?,?,{','.join('?' * len(self.LINK_COLS))})",
                (ub_id, service, *[cur[c] for c in self.LINK_COLS]))
            self.db.commit()

    def links_for_service(self, service):
        """[(ub_id, link)] for every book linked (or recorded) on one service."""
        with self.lock:
            rows = self.db.execute(f"select ub_id,{','.join(self.LINK_COLS)} from links where service=? order by ub_id",
                                   (service,)).fetchall()
        return [(r[0], self._row(r[1:])) for r in rows]

    def links_by_book(self):
        with self.lock:
            rows = self.db.execute(f"select ub_id,service,{','.join(self.LINK_COLS)} from links").fetchall()
        out = {}
        for r in rows:
            out.setdefault(r[0], {})[r[1]] = self._row(r[2:])
        return out

    # ---- books (local copy of what Hardcover last told us)
    def upsert_book(self, b, now):
        with self.lock:
            changed = b.updated_at
            if not changed:                              # a copy that didn't come from Hardcover keeps the time it had
                r = self.db.execute("select hc_updated from books where ub_id=?", (b.ub_id,)).fetchone()
                changed = r[0] if r else None
            self.db.execute(f"insert or replace into books({','.join(self.BOOK_COLS)}) "
                            f"values({','.join('?' * len(self.BOOK_COLS))})", (
                b.ub_id, b.title, json.dumps(b.authors), b.status, b.pages, b.total_pages, b.rating,
                b.isbn13, b.isbn10, b.book_id, b.edition_id, b.finished_on, now, int(bool(b.audio)),
                b.seconds, b.total_seconds, b.cover, json.dumps(b.reads), changed))
            self.db.commit()

    def set_reads(self, books):
        """Your finished reads of each book, as Hardcover has them now (read dates can change on their own)."""
        with self.lock:
            self.db.executemany("update books set reads=? where ub_id=?",
                                [(json.dumps(b.reads), b.ub_id) for b in books])
            self.db.commit()

    def set_covers(self, covers):
        """Store looked-up covers: {ub_id: URL, or "" when Hardcover has none}."""
        with self.lock:
            self.db.executemany("update books set cover=? where ub_id=?", [(v or "", k) for k, v in covers.items()])
            self.db.commit()

    BOOK_COLS = ("ub_id", "title", "authors", "status", "pages", "total_pages", "rating", "isbn13", "isbn10",
                 "book_id", "edition_id", "finished_on", "seen_at", "audio",
                 "seconds", "total_seconds", "cover", "reads", "hc_updated")
    _SELECT_BOOKS = f"select {','.join(BOOK_COLS)} from books"

    @staticmethod
    def _book(r):
        return Book(ub_id=r[0], title=r[1] or "", authors=json.loads(r[2] or "[]"), status=r[3], pages=r[4],
                    total_pages=r[5], rating=r[6], isbn13=r[7], isbn10=r[8], book_id=r[9], edition_id=r[10],
                    finished_on=r[11], audio=bool(r[13]), seconds=r[14], total_seconds=r[15], cover=r[16],
                    reads=json.loads(r[17] or "[]"), updated_at=r[18])

    def get_book(self, ub_id):
        with self.lock:
            r = self.db.execute(self._SELECT_BOOKS + " where ub_id=?", (ub_id,)).fetchone()
        return self._book(r) if r else None

    def books(self, q=None, status=None):
        sql, args = self._SELECT_BOOKS + " where 1=1", []
        if q:
            sql += " and (lower(title) like ? or lower(authors) like ?)"
            args += [f"%{q.lower()}%"] * 2
        if status:
            sql += " and status=?"
            args.append(status)
        with self.lock:
            return [self._book(r) for r in self.db.execute(sql, args).fetchall()]

    # ---- history: what happened to each book on each service, newest first on the book's page
    HISTORY_KEEP = 100                                  # entries kept per book
    REPEATS = ("error", "login", "nomatch")             # the same one again just counts up, it's retried every cycle

    def add_history(self, ub_id, service, kind, detail, now):
        with self.lock:
            last = self.db.execute("select id, kind, detail from history where ub_id=? and service=? "
                                   "order by id desc limit 1", (ub_id, service)).fetchone()
            if last and kind in self.REPEATS and last[1] == kind and last[2] == detail:
                self.db.execute("update history set n=n+1, last_at=? where id=?", (now, last[0]))
            else:
                self.db.execute("insert into history(ub_id, service, at, kind, detail, last_at) values(?,?,?,?,?,?)",
                                (ub_id, service, now, kind, detail, now))
                self.db.execute("delete from history where ub_id=? and id not in "
                                "(select id from history where ub_id=? order by id desc limit ?)",
                                (ub_id, ub_id, self.HISTORY_KEEP))
            self.db.commit()

    def history_since(self, t):
        """Every book's history since time t: [{ub_id, service, at, kind, detail, n, last_at}], oldest first."""
        with self.lock:
            rows = self.db.execute("select ub_id, service, at, kind, detail, n, last_at from history "
                                   "where last_at >= ? order by id", (t,)).fetchall()
        return [dict(zip(("ub_id", "service", "at", "kind", "detail", "n", "last_at"), r)) for r in rows]

    def history(self, ub_id, limit=HISTORY_KEEP):
        with self.lock:
            rows = self.db.execute("select service, at, kind, detail, n, last_at from history where ub_id=? "
                                   "order by id desc limit ?", (ub_id, limit)).fetchall()
        return [dict(zip(("service", "at", "kind", "detail", "n", "last_at"), r)) for r in rows]

    def delete_book(self, ub_id):
        """Forget a book (and its links): it's no longer in your Hardcover library."""
        with self.lock:
            self.db.execute("delete from history where ub_id=?", (ub_id,))
            self.db.execute("delete from links where ub_id=?", (ub_id,))
            self.db.execute("delete from books where ub_id=?", (ub_id,))
            self.db.commit()

    def book_count(self):
        with self.lock:
            return self.db.execute("select count(*) from books").fetchone()[0]
