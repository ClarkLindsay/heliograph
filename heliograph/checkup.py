"""Library checkup: likely mistakes in your Hardcover library, each with a link to put it right there. It only looks;
nothing is changed. Books you say are fine aren't listed again."""
import re
from datetime import date
from .backup import STATUS, authors_of

KINDS = {                        # in the order shown
    "backwards": "Finished before it was started",
    "future": "Date in the future",
    "twice": "The same read twice",
    "overlap": "Two reads at the same time",
    "duplicate": "The same book twice",
    "nodate": "Read, but no finish date",
}


def _key(title):
    t = re.split(r"[:(]", (title or "").lower())[0]
    return re.sub(r"[^\w]+", " ", re.sub(r"^(the|a|an)\s+", "", t)).strip()


def _when(a, b=None):
    return f"{a or '?'} to {b}" if b else a


def book_problems(ub, today):
    """[(kind, words)] for one book's reads."""
    reads = [(r, (r.get("started_at") or "")[:10], (r.get("finished_at") or "")[:10])
             for r in ub.get("user_book_reads") or []]
    done = sorted((r for r in reads if r[2]), key=lambda r: r[2])
    out = []
    for _r, s, f in reads:
        if s and f and f < s:
            out.append(("backwards", f"started {s}, finished {f}"))
        for d in (s, f):
            if d > today:
                out.append(("future", d))
    for (_a, s1, f1), (_b, s2, f2) in zip(done, done[1:]):
        if f1 == f2 or s1 and s1 == s2:
            out.append(("twice", f"{_when(s1, f1)} and {_when(s2, f2)}"))
        elif s2 and s2 < f1:
            out.append(("overlap", f"{_when(s1, f1)} and {_when(s2, f2)}"))
    if STATUS.get(ub.get("status_id")) == "read" and not done:
        out.append(("nodate", "no finish date, so it isn't in any year"))
    return out


def find(books, hidden=(), today=None):
    """Every likely mistake: [{key, kind, label, id, title, authors, slug, detail}]. `books`: backup.fetch()'s."""
    today, out, same = today or date.today().isoformat(), [], {}
    def add(ub, kind, detail):
        b = ub.get("book") or {}
        key = f"{kind}|{ub['id']}|{detail}"               # new dates make it a new one, even if the old was hidden
        if key not in hidden:
            out.append({"key": key, "kind": kind, "label": KINDS[kind], "id": ub["id"], "title": b.get("title") or "?",
                        "authors": authors_of(b)[:2], "slug": b.get("slug") or str(ub.get("book_id")),
                        "detail": detail})
    for ub in books:
        for kind, detail in book_problems(ub, today):
            add(ub, kind, detail)
        b = ub.get("book") or {}
        names = authors_of(b)
        if _key(b.get("title")) and names:
            same.setdefault((_key(b["title"]), re.sub(r"\W+", "", names[0].lower())), []).append(ub)
    for group in same.values():
        # volumes that share a main title ("Saga: Volume 1", "Saga: Volume 2") are different books
        full = {}
        for ub in group:
            full.setdefault(re.sub(r"\W+", " ", ub["book"]["title"].lower()).strip(), []).append(ub)
        numbers = {tuple(re.findall(r"\d+", t)) for t in full}
        if len(group) < 2 or len(numbers) > 1:
            continue
        add(group[0], "duplicate", " and ".join(f"“{ub['book']['title']}” ({STATUS.get(ub.get('status_id'), '?')})"
                                                for ub in group))
    order = list(KINDS)
    return sorted(out, key=lambda x: (order.index(x["kind"]), x["title"].lower()))
