"""The StoryGraph via session cookies, ported from ShelfSync's storygraph/api.lua + provider.lua."""
import html as htmllib
import re
from datetime import datetime
from html import escape
from html.parser import HTMLParser
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup
from .. import __version__
from .base import (BotCheck, ChallengePause, Provider, AuthError, NeedsAuthor, ProviderError, Match, ReadMissing,
                   mapped_page, clean_cover, is_audio, read_to_date)

FORMAT_RANK = ("paperback", "hardcover", "mass market", "digital", "ebook", "kindle")   # print first, then digital

BASE = "https://app.thestorygraph.com"
# Heliograph says what it is: StoryGraph lets programs in, and stops the ones that claim to be a browser.
UA = f"Heliograph/{__version__}"
STATUS = {"want": "to-read", "reading": "currently-reading", "read": "read",
          "paused": "paused", "dnf": "did-not-finish"}
JS_ACCEPT = "text/javascript, application/javascript, application/ecmascript, application/x-ecmascript, */*; q=0.01"
TURBO_ACCEPT = "text/vnd.turbo-stream.html, text/html, application/xhtml+xml"
# A read's "edit read dates" link on the book page: /edit-read-instance-from-book?…&read_instance_id=N, or the older
# /read_instances/N/edit
READ_EDIT = re.compile(r'href="(/edit-read-instance-from-book\?[^"]*|/read_instances/\d+/edit[^"]*)"')


class _Forms(HTMLParser):
    """Collects each <form>'s fields the way a browser would submit them."""
    SKIP = {"submit", "button", "image", "file", "reset"}

    def __init__(self):
        super().__init__()
        self.forms, self.cur, self.sel, self.ta = [], None, None, None
    def handle_starttag(self, tag, a):
        a = dict(a)
        if tag == "form":
            self.cur = {"action": a.get("action") or "", "fields": []}
            self.forms.append(self.cur)
        elif self.cur is None:
            return
        elif tag == "input" and a.get("name"):
            t = (a.get("type") or "text").lower()
            if t in self.SKIP or (t in ("radio", "checkbox") and "checked" not in a):
                return
            self.cur["fields"].append([a["name"], a.get("value") or ""])
        elif tag == "textarea" and a.get("name"):
            self.ta = [a["name"], []]
        elif tag == "select" and a.get("name"):
            self.sel = {"name": a["name"], "first": None, "chosen": None}
        elif tag == "option" and self.sel is not None:
            v = a.get("value", "")
            if self.sel["first"] is None:
                self.sel["first"] = v
            if "selected" in a:
                self.sel["chosen"] = v
    def handle_data(self, d):
        if self.ta:
            self.ta[1].append(d)
    def handle_endtag(self, tag):
        if tag == "textarea" and self.ta and self.cur is not None:
            self.cur["fields"].append([self.ta[0], "".join(self.ta[1])])
            self.ta = None
        elif tag == "select" and self.sel and self.cur is not None:
            s = self.sel
            self.cur["fields"].append([s["name"], s["chosen"] if s["chosen"] is not None else (s["first"] or "")])
            self.sel = None
        elif tag == "form":
            self.cur = None


def parse_forms(html):
    p = _Forms()
    p.feed(html)
    return p.forms


def trix_html(text):
    """Plain text as StoryGraph's rich-text box stores it: a <div> per paragraph, <br> for single line breaks."""
    from html import escape
    paras = [p for p in re.split(r"\n\s*\n", str(text or "").strip()) if p.strip()]
    return "".join("<div>" + "<br>".join(escape(line) for line in p.strip().split("\n")) + "</div>" for p in paras)


def parse_read_form(html):
    """One read's dates form ("edit read dates") -> {"id", "action", "fields", "started", "finished"}. A date is
    YYYY-MM-DD, or None where its day, month or year is blank. None when the page has no such form."""
    for form in parse_forms(html):
        m = re.match(r"^/read_instances/(\d+)$", form["action"])
        f = dict(form["fields"])
        if not m or "read_instance[year]" not in f:
            continue

        def day(prefix):
            y, mo, d = ((f.get(f"read_instance[{prefix}{k}]") or "").strip() for k in ("year", "month", "day"))
            return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}" if y.isdigit() and mo.isdigit() and d.isdigit() else None
        return {"id": int(m.group(1)), "action": form["action"], "fields": form["fields"],
                "started": day("start_"), "finished": day("")}
    return None


def star_fields(rating):
    total = int(float(rating) * 100 + 0.5)
    whole, dec = divmod(total, 100)
    return str(whole), ("" if dec == 0 else str(dec))     # same encoding the plugin posts


def _meta(scope, book_id=None):
    """The edition's 'Format: …', 'Language: …', 'ISBN/UID: …' lines as a dict."""
    nodes = (scope.select(f".edition-info[data-book-id='{book_id}'] p")
             if book_id else []) or scope.select(".edition-info p")
    out = {}
    for p in nodes:
        k, sep, v = p.get_text(" ", strip=True).partition(":")
        if sep:
            out.setdefault(k.strip().lower(), v.strip())
    return out


def _format_of(scope, book_id):
    return _meta(scope, book_id).get("format", "")


def _pages_of(scope):
    info = scope.select_one("p[class*='text-xs']")
    m = re.search(r"(\d+) pages", info.get_text(" ")) if info else None
    return int(m.group(1)) if m else None


def parse_search(html):
    """Search results with each edition's language and format. Audio editions are kept (marked): their work may
    have a print edition in your language, which finalize() finds on the editions page."""
    soup, out, seen = BeautifulSoup(html, "html.parser"), [], set()
    for el in soup.select(".book-title-author-and-series"):
        a = el.select_one("a[href^='/books/']")
        if not a:
            continue
        m = re.match(r"/books/([^/?]+)", a["href"])
        if not m or m.group(1) in seen:
            continue
        bid = m.group(1)
        seen.add(bid)
        au = el.select_one("a[href^='/authors/']")
        pane = el.parent
        meta = _meta(pane, bid) if pane is not None else {}
        img = el.parent.parent.select_one("img") if el.parent is not None and el.parent.parent is not None else None
        out.append({"id": bid, "cover": clean_cover(img.get("src") if img else None, BASE),
                    "title": " ".join(htmllib.unescape(a.get_text()).split()),
                    "authors": [" ".join(htmllib.unescape(au.get_text()).split())] if au else ["Unknown Author"],
                    "pages": _pages_of(pane) if pane is not None else None,
                    "language": meta.get("language", ""), "format": meta.get("format", ""),
                    "isbn": meta.get("isbn/uid", "")})
    return out


def parse_editions(html):
    """An editions page (/books/<id>/editions): every edition, and which one holds your status (if any)."""
    soup, eds, mine = BeautifulSoup(html, "html.parser"), [], None
    for pane in soup.select(".book-pane"):
        a = pane.select_one("a[href^='/books/']")
        m = re.match(r"/books/([^/?#]+)", a["href"]) if a else None
        if not m or any(e["id"] == m.group(1) for e in eds):
            continue
        meta, img = _meta(pane), pane.select_one(".book-cover img")
        t = pane.select_one(".book-title-author-and-series h3 a[href^='/books/']")
        year = re.search(r"\b(\d{4})\b", meta.get("edition pub date", "") or meta.get("original pub year", ""))
        eds.append({"id": m.group(1), "language": meta.get("language", ""), "format": meta.get("format", ""),
                    "isbn": meta.get("isbn/uid", ""), "pages": _pages_of(pane),
                    "title": " ".join(htmllib.unescape(t.get_text()).split()) if t else "",
                    "authors": list(dict.fromkeys(" ".join(x.get_text().split()) for x in pane.select(
                        ".book-title-author-and-series a[href^='/authors/']")))[:3],
                    "publisher": meta.get("publisher") or None, "year": year.group(1) if year else None,
                    "cover": clean_cover(img.get("src") if img else None, BASE)})
        if pane.select("[class*=read-status-label]"):
            mine = mine or m.group(1)
        for x in pane.select("a[href^='/books/']"):
            if "another edition" in x.get_text(" ", strip=True).lower():
                mine = mine or re.match(r"/books/([^/?#]+)", x["href"]).group(1)
    return eds, mine


# The read in progress: "Started Oct 26, 2026" inside the link that edits it (a journal entry)
READING_START = re.compile(r'href="(/edit-journal-entry-from-book\?[^"]*)"[^>]*>\s*<p[^>]*>\s*'
                           r'Started\s+([A-Z][a-z]{2} \d{1,2}, \d{4})')


def reading_start(html):
    """{"path", "date"}: where to edit the start date of the read in progress, and that date (YYYY-MM-DD), or None."""
    m = READING_START.search(html)
    if not m:
        return None
    try:
        day = datetime.strptime(m.group(2), "%b %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        return None
    return {"path": htmllib.unescape(m.group(1)), "date": day}


def parse_book_page(html, book_id):
    """Status / pages / format / review link from a /books/<id> page (findUserBook's scrape)."""
    soup = BeautifulSoup(html, "html.parser")
    # the rest of the button's tag can hold a ">" inside quotes (data-action="click->status-menu#toggle")
    m = re.search(r'class="read-status-label[^"]*"(?:[^"\'>]|"[^"]*"|\'[^\']*\')*>\s*([^<]*?)\s*</button>', html)
    text = htmllib.unescape(m.group(1)).lower() if m else ""
    status = None
    if "currently reading" in text or "rereading" in text:
        status = "reading"
    elif "to-read" in text or "to read" in text:
        status = "want"
    elif "paused" in text:
        status = "paused"
    elif "did not finish" in text:
        status = "dnf"
    elif text == "read" or text.endswith(" read"):
        status = "read"
    pm = (re.search(r'name="read_status\[book_num_of_pages\]"\s+[^>]*value="([^"]+)"', html)
          or re.search(r'value="([^"]+)"\s+[^>]*name="read_status\[book_num_of_pages\]"', html)
          or re.search(r'class="read-status-book-num-of-pages"\s+[^>]*value="([^"]+)"', html))
    pages = int(pm.group(1)) if pm and pm.group(1).isdigit() else 0
    meta = _meta(soup, book_id)
    fmt = meta.get("format", "")
    other, review = None, None
    for a in soup.select("a"):
        href, t = a.get("href") or "", a.get_text(" ", strip=True).lower()
        # "Want to read / Currently reading / You've read another edition": your status sits on that edition
        if not other and re.match(r"^/books/[^/]+$", href) and "another edition" in t:
            other = re.match(r"/books/([^/?]+)", href).group(1)
        if not review and re.search(r"see review|add a review|add review", t):
            review = href
    return {"has_button": bool(m), "status": status, "pages": pages, "audio": is_audio(fmt), "format": fmt,
            "language": meta.get("language", ""), "other_edition": other, "review_href": review, "csrf": _csrf(html),
            "read_edits": sorted({htmllib.unescape(p) for p in READ_EDIT.findall(html)}),
            "reading_start": reading_start(html) if status == "reading" else None}


def _csrf(html):
    m = (re.search(r'<meta\s+[^>]*name=["\']csrf-token["\']\s+[^>]*content=["\']([^"\']+)["\']', html)
         or re.search(r'<meta\s+[^>]*content=["\']([^"\']+)["\']\s+[^>]*name=["\']csrf-token["\']', html)
         or re.search(r'name=["\']authenticity_token["\']\s+[^>]*value=["\']([^"\']+)["\']', html))
    return m.group(1) if m else None


class StoryGraph(ChallengePause, Provider):
    key, label = "storygraph", "StoryGraph"
    HOME = "https://app.thestorygraph.com/"
    SUPPORTED = ("want", "reading", "read", "paused", "dnf")
    CHECKS_EDITIONS = True
    _restricted = False

    # ---- "Unusual activity detected": StoryGraph restricts access on purpose. Heliograph doesn't look for a way around
    # it, and doesn't knock again by itself: it stops, across restarts, until you press Test login.
    def restricted(self):
        return self._restricted or bool(self.state and self.state.get("storygraph_restricted") == "1")

    def _set_restricted(self, on):
        self._restricted = on
        if self.state:
            self.state.set("storygraph_restricted", "1" if on else "")

    def check_pause(self):
        if self.restricted():
            raise self._restricted_error()
        super().check_pause()

    def check_challenge(self, r):
        body = (r.text or "") if r.status_code == 403 else ""
        if "Unusual activity detected" in body or "temporarily restricted access" in body:
            self._set_restricted(True)
            self.log.warning("StoryGraph has restricted access for apps like Heliograph - stopped asking it, until you "
                             "press Test login")
            raise self._restricted_error()
        super().check_challenge(r)

    @staticmethod
    def _restricted_error():
        return BotCheck("StoryGraph has restricted access (\"Unusual activity detected\")",
                        "Heliograph has stopped asking StoryGraph and won't try again by itself. Use StoryGraph's own "
                        "app or website for now. To try again later: Settings → StoryGraph → Test login.", blocked=True)

    def resting(self):
        return self.restricted() or super().resting()

    def try_now(self):
        self._set_restricted(False)
        super().try_now()

    def _cookie(self):
        s, t = self.cfg.get("session_cookie"), self.cfg.get("remember_user_token")
        if not s:
            raise AuthError("StoryGraph: _storygraph_session not set")
        return f"remember_user_token={t or ''}; cookies_popup_seen=yes; plus_popup_seen=yes; _storygraph_session={s}"

    def _headers(self, extra=None):
        h = {"User-Agent": UA, "Cookie": self._cookie(),
             "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
             "Accept-Language": "en", "Origin": BASE}
        h.update(extra or {})
        return h

    def _req(self, method, url, data=None, params=None, headers=None):
        self.check_pause()
        r = requests.request(method, urljoin(BASE, url), headers=self._headers(headers), data=data,
                             params=params, allow_redirects=(method == "GET"), timeout=30)
        for resp in [*r.history, r]:                       # keep a refreshed session cookie, like the plugin
            new = resp.cookies.get("_storygraph_session")
            if new and new != self.cfg.get("session_cookie"):
                self.cfg["session_cookie"] = new
                self.config.save()
        self.check_challenge(r)
        redirect = (r.headers.get("location") or "") + " " + (r.headers.get("turbo-location") or "")
        if r.status_code == 401 or (method == "GET" and "/users/sign_in" in r.url):
            raise AuthError("StoryGraph rejected the cookies (expired?)")
        r.sign_in_redirect = "/users/sign_in" in redirect
        return r

    def _page(self, rid):
        r = self._req("GET", f"/books/{rid}")
        if r.status_code != 200:
            raise ProviderError(f"StoryGraph: book page HTTP {r.status_code}")
        info = parse_book_page(r.text, rid)
        if not info["csrf"]:
            raise ProviderError("StoryGraph: CSRF token not found")
        return info

    supports_favorites = True

    def set_favorite(self, remote_id, book, on=True):
        add, rm = f"/favorites/add/{remote_id}", f"/favorites/remove/{remote_id}"
        page = self._req("GET", f"/books/{remote_id}")
        if page.status_code != 200:
            raise ProviderError(f"StoryGraph: book page HTTP {page.status_code}")
        if (rm in page.text) == bool(on):
            return False
        if (add if on else rm) not in page.text:
            raise ProviderError("StoryGraph: no favorites button on the book page")
        csrf = _csrf(page.text)
        if not csrf:
            raise ProviderError("StoryGraph: CSRF token not found")
        r = self._req("POST" if on else "DELETE", (add if on else rm) + "?from_book_page=true",
                      data={"authenticity_token": csrf}, headers=self._xhr(remote_id, csrf))
        if r.status_code != 200 or r.sign_in_redirect:
            raise ProviderError(f"StoryGraph favorites -> HTTP {r.status_code}")
        if (rm in self._req("GET", f"/books/{remote_id}").text) != bool(on):
            raise ProviderError("StoryGraph didn't keep the change to favorites")
        return True

    supports_lists = True

    def _json(self, path, **params):
        r = self._req("GET", path, params=params or None, headers={
            "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
        if r.status_code == 204:                                         # its way of saying there are none
            return []
        if r.status_code != 200 or r.sign_in_redirect:
            raise ProviderError(f"StoryGraph {path} -> HTTP {r.status_code}")
        try:
            d = r.json()
        except ValueError:
            d = None
        if not isinstance(d, list):
            raise ProviderError(f"StoryGraph {path} didn't answer with a list")
        return d

    def _tags(self, remote_id):
        """({lowercase name: id} of all your tags, [ids on this book]), as StoryGraph's own tag editor loads them."""
        names = {str(x[0]).strip().lower(): str(x[1]) for x in self._json("/user_tag_options")
                 if isinstance(x, list) and len(x) == 2}
        return names, [str(x) for x in self._json("/book_user_tags", book_id=remote_id)]

    def set_on_list(self, remote_id, book, on, name):
        """Your Hardcover list as a tag. The form replaces all of a book's tags, so the others are sent back with it."""
        names, have = self._tags(remote_id)
        tag = names.get(name.strip().lower())
        if (tag in have) == bool(on):
            return False
        if not set(have) <= set(names.values()):
            raise ProviderError("StoryGraph: couldn't read all of this book's tags, so they were left alone")
        csrf = self._page(remote_id)["csrf"]
        tags = have + [tag or name.strip()] if on else [t for t in have if t != tag]      # a new tag goes by its name
        r = self._req("POST", "/update-book-user-tags", headers=self._xhr(remote_id, csrf), data=[
            ("authenticity_token", csrf), ("book_id", remote_id), *[("user_tags[]", t) for t in tags or [""]]])
        if r.sign_in_redirect or not (200 <= r.status_code < 300 or r.status_code == 302):
            raise ProviderError(f"StoryGraph tags -> HTTP {r.status_code}")
        names, now = self._tags(remote_id)
        tag = names.get(name.strip().lower())
        if (tag in now) != bool(on) or not set(have) - {tag} <= set(now):
            raise ProviderError("StoryGraph didn't keep the change to this book's tags")
        return True

    supports_notes = True

    def _noted(self, remote_id, text):
        """Is this text in the book's journal? (Its first pages: the newest entries.)"""
        want = " ".join(text.split())[:120]
        for page in (1, 2):
            r = self._req("GET", "/journal", params={"book_id": remote_id, "page": str(page)})
            if r.status_code != 200 or r.sign_in_redirect:
                raise ProviderError(f"StoryGraph journal -> HTTP {r.status_code}")
            if want in " ".join(BeautifulSoup(r.text, "html.parser").get_text(" ").split()):
                return True
            if f"page={page + 1}" not in r.text:
                break
        return False

    def add_note(self, remote_id, text, quote, day, book):
        """A journal entry with your note, through StoryGraph's "add a note" form (the request is ShelfSync's). Your
        progress is sent back as the form has it, so it doesn't change."""
        if book and book.status != "reading":             # on a finished book, a progress update might open it again
            raise ProviderError("only a book you're reading can get a note")
        if self._noted(remote_id, text):
            return False
        r = self._req("GET", "/progress-update", params={"book_id": remote_id})
        form = BeautifulSoup(r.text, "html.parser").find("form", action="/update-progress-with-note")
        if r.status_code != 200 or r.sign_in_redirect or not form:
            raise ProviderError("StoryGraph has no note form for this book (it takes notes on books you're reading)")
        data = {}
        for el in form.find_all(["input", "select"]):
            if el.get("name"):
                opts = el.find_all("option") if el.name == "select" else []
                picked = next((o for o in opts if o.has_attr("selected")), opts[0] if opts else None)
                data[el["name"]] = (picked.get("value") or "") if picked else el.get("value") or ""
        if not {"note", "book_id", "progress_number", "authenticity_token"} <= set(data):
            raise ProviderError("StoryGraph's note form has changed")
        y, m, d = (str(int(x)) for x in day.split("-"))
        body = "<br>".join(escape(line) for line in text.splitlines())
        data.update({"progress_update_date[year]": y, "progress_update_date[month]": m, "progress_update_date[day]": d,
                     "note": f"<blockquote>{body}</blockquote>" if quote else f"<div>{body}</div>"})
        r = self._req("POST", "/update-progress-with-note", data=data,
                      headers=self._xhr(remote_id, data["authenticity_token"]))
        if r.sign_in_redirect or not (200 <= r.status_code < 300 or r.status_code in (302, 303)):
            raise ProviderError(f"StoryGraph note -> HTTP {r.status_code}")
        if not self._noted(remote_id, text):
            raise ProviderError("StoryGraph didn't keep the note")
        return True

    supports_owned = True

    def set_owned(self, remote_id, book, owned=True):
        mark, unmark = f"/mark-as-owned?book_id={remote_id}", f"/remove-owned-book?book_id={remote_id}"
        page = self._req("GET", f"/books/{remote_id}")
        if page.status_code != 200:
            raise ProviderError(f"StoryGraph: book page HTTP {page.status_code}")
        has, wanted = (unmark in page.text), (unmark if owned else mark)
        if has == bool(owned):
            return False
        if (mark if owned else unmark) not in page.text:
            raise ProviderError("StoryGraph: no owned button on the book page")
        csrf = _csrf(page.text)
        if not csrf:
            raise ProviderError("StoryGraph: CSRF token not found")
        r = self._req("POST" if owned else "DELETE", mark if owned else unmark, data={"authenticity_token": csrf},
                      headers=self._xhr(remote_id, csrf))
        if r.status_code != 200 or r.sign_in_redirect:
            raise ProviderError(f"StoryGraph {'mark as' if owned else 'remove from'} owned -> HTTP {r.status_code}")
        if wanted not in self._req("GET", f"/books/{remote_id}").text:
            raise ProviderError("StoryGraph didn't keep the change to owned")
        return True

    def _xhr(self, rid, csrf):
        return {"X-CSRF-Token": csrf, "X-Requested-With": "XMLHttpRequest", "Referer": f"{BASE}/books/{rid}",
                "Accept": JS_ACCEPT}

    def book_url(self, remote_id):
        return f"{BASE}/books/{remote_id}"

    def parse_ref(self, text):
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", (text or "").lower())
        return m.group(1) if m else None

    # ---- lookup / linking
    def check_auth(self):
        r = self._req("GET", "/")
        if r.status_code != 200:
            raise AuthError(f"StoryGraph: HTTP {r.status_code}")
        return "StoryGraph cookies OK"

    def search(self, query):
        r = self._req("GET", "/browse", params={"search_term": query + " "})
        if r.status_code != 200:
            raise ProviderError(f"StoryGraph search failed (HTTP {r.status_code})")
        res = parse_search(r.text)
        # editions you'd want first; the rest stay so their work's other editions can still be reached
        return sorted(res, key=lambda c: self.edition_problem(c["language"], c["format"]) is not None)

    ADDS_FROM = "Hardcover"

    def _picked(self, path, name, make=None):
        """The id StoryGraph's author/publisher picker gives a name (the same search it runs), or a new one made as
        its "add author" does (make: the JSON key), or None."""
        name = (name or "").strip()
        if not name:
            return None
        r = self._req("GET", path, params={"term": name},
                      headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
        try:
            found = r.json() if r.status_code == 200 else []
        except ValueError:
            found = []
        hit = (next((x for x in found if x.get("name") == name), None)
               or next((x for x in found if (x.get("name") or "").casefold() == name.casefold()), None))
        if hit or not make:
            return hit and hit.get("id")
        page = self._req("GET", "/books/new")
        r = requests.post(BASE + path, json={make: {"name": name}}, timeout=30, allow_redirects=False,
                          headers=self._headers({"Accept": "application/json", "X-CSRF-Token": _csrf(page.text) or "",
                                                 "X-Requested-With": "XMLHttpRequest"}))
        try:
            return r.json().get("id") if 200 <= r.status_code < 300 else None
        except ValueError:
            return None

    def add_to_catalog(self, goodreads_id, book):
        """StoryGraph's own Add a book form, filled in from your Hardcover edition (book.details) and sent as its
        Add book button does. One it already has (by ISBN) is used instead. -> the new book's id."""
        d = getattr(book, "details", None) or {}
        isbn = d.get("isbn") or book.isbn13 or book.isbn10
        if isbn:
            m = self.lookup_isbn(isbn, want_audio=book.audio)
            if m:
                return m.id
        if not book.authors:
            raise NeedsAuthor("StoryGraph needs the book's author to add it, and Hardcover lists none for it. Add the "
                              "author on Hardcover, or add it here with the name you'd like StoryGraph to show.")
        authors = [a for a in (self._picked("/authors", n, "author") for n in book.authors[:5]) if a]
        if not authors:
            raise ProviderError("StoryGraph wouldn't find or add the author")
        page = self._req("GET", "/books/new")
        csrf = _csrf(page.text)
        if not csrf:
            raise ProviderError("StoryGraph's Add a book form didn't load (signed out?)")
        fmt = (d.get("format") or "").lower()
        fmt = ("audio" if "audio" in fmt or book.audio else "digital" if "ebook" in fmt
               else "hardcover" if "hardcover" in (d.get("binding") or "").lower() else "paperback")
        pages = d.get("pages") or book.total_pages
        fields = [("authenticity_token", csrf), ("book[title]", d.get("title") or book.title),
                  ("book[author_ids][]", "")] + [("book[author_ids][]", a) for a in authors] + [
                  ("book[isbn]", re.sub(r"[^0-9X]", "", (isbn or "").upper())), ("book[format]", fmt),
                  ("book[number_of_pages]", str(pages) if pages and fmt != "audio" else ""),
                  ("book[number_of_hours]", "%d:%02d" % divmod(int(secs) // 60, 60)
                   if fmt == "audio" and (secs := d.get("seconds") or book.total_seconds) else ""),
                  ("book[publication_date]", d.get("published") or ""),
                  ("book[original_publication_year]", str(d.get("year") or 0)),
                  ("book[language]", (d.get("language") or "english").lower()),
                  ("book[published_book_attributes][publisher_id]",
                   self._picked("/publishers", d.get("publisher")) or ""),
                  ("book[not_a_book]", "0")]
        files = None
        if d.get("cover"):
            try:
                img = requests.get(d["cover"], timeout=30)
                if img.status_code == 200 and img.content:
                    files = {"book[cover_image]": ("cover.jpg", img.content, img.headers.get("content-type")
                                                   or "image/jpeg")}
            except requests.RequestException:
                pass
        r = requests.post(BASE + "/books", data=fields, files=files, timeout=60, allow_redirects=False,
                          headers=self._headers({"Accept": "text/html,application/xhtml+xml"}))
        self.check_challenge(r)
        new = self.parse_ref(r.headers.get("location") or "")
        if not new:
            why = [t.get_text(" ", strip=True) for t in BeautifulSoup(r.text or "", "html.parser").select(
                ".error, .errors li, .field_with_errors + .error, #error_explanation li")][:3]
            raise ProviderError(f"StoryGraph didn't add the book (HTTP {r.status_code})"
                                + (": " + "; ".join(why) if why else ""))
        return new

    def lookup_isbn(self, isbn, want_audio=False):
        res = self.search(isbn)
        return self.finalize(dict(res[0], want_isbns=[isbn], want_audio=want_audio)) if res else None

    def profile_url(self):
        r = self._req("GET", "/")
        for a in BeautifulSoup(r.text, "html.parser").select("a[href^='/profile/']"):     # the menu's own link
            m = re.fullmatch(r"/profile/([^/?#]+)", a.get("href") or "")
            if m and m.group(1) != "edit":
                return f"{BASE}/profile/{m.group(1)}"
        return None

    def library(self):
        prof = self.profile_url()
        if not prof:
            raise ProviderError("StoryGraph: couldn't find your profile (signed out?)")
        name, out, seen = prof.rstrip("/").split("/")[-1], [], set()
        for shelf in ("currently-reading", "books-read", "to-read", "paused-reading", "did-not-finish"):
            prev = None
            for page in range(1, 200):
                r = self._req("GET", f"/{shelf}/{name}", params={"page": page})
                if r.status_code == 404:
                    break
                if r.status_code != 200:
                    raise ProviderError(f"StoryGraph: {shelf} page {page} -> HTTP {r.status_code}")
                panes = BeautifulSoup(r.text, "html.parser").select("div.book-pane[data-book-id]")
                ids = [p["data-book-id"] for p in panes]
                if not panes or ids == prev:
                    break
                prev = ids
                for p in panes:
                    bid = p["data-book-id"]
                    if bid in seen:
                        continue
                    seen.add(bid)
                    box = p.select_one("div.hidden") or p
                    h3 = box.select_one("h3 a[href^='/books/']")
                    text = box.get_text(" | ", strip=True)
                    isbn = re.search(r"ISBN/UID: \| ([0-9Xx]{10,13})\b", text)
                    out.append({"id": bid, "title": h3.get_text(" ", strip=True) if h3 else "",
                                "authors": [a.get_text(" ", strip=True)
                                            for a in box.select("a[href^='/authors/']")][:3],
                                "isbn": isbn.group(1) if isbn else None})
        return out

    def check_edition(self, remote_id):
        info = self._page(remote_id)
        return info["language"], info["format"]

    def _problem(self, info, want_audio=False):
        return self.edition_problem(info.get("language"), info.get("format"), want_audio)

    def editions(self, rid):
        r = self._req("GET", f"/books/{rid}/editions")
        if r.status_code != 200:
            raise ProviderError(f"StoryGraph: editions page HTTP {r.status_code}")
        return parse_editions(r.text)

    EDITIONS_PAGES = 5               # ten editions a page

    def edition_list(self, remote_id):
        """For Find edition…: the linked edition and the other editions of its work, the linked one marked yours.
        "entry" marks the edition your status is on, which a pick moves (StoryGraph's own "switch edition")."""
        eds, entry = [], None
        for page in range(1, self.EDITIONS_PAGES + 1):
            r = self._req("GET", f"/books/{remote_id}/editions", params={"page": page} if page > 1 else None)
            if r.status_code != 200:
                if page == 1:
                    raise ProviderError(f"StoryGraph: editions page HTTP {r.status_code}")
                break
            got, mine = parse_editions(r.text)
            entry = entry or mine
            new = [e for e in got if all(e["id"] != x["id"] for x in eds)]
            eds += new
            if not new or f"/books/{remote_id}/editions?page={page + 1}" not in r.text:
                break
        for e in eds:
            e["yours"], e["entry"] = e["id"] == str(remote_id), e["id"] == entry
        book = next((e for e in eds if e["yours"]), None)
        return {"book": dict(book) if book else {"id": str(remote_id)}, "editions": eds}

    def _best_edition(self, eds, isbns=(), want_audio=False):
        """The edition to link among a work's editions: Hardcover's own ISBN if it's acceptable, else your language
        in print, then digital (or an audiobook first, when your Hardcover edition is one). Editions whose language
        isn't given rank after ones that say yours."""
        ok = [e for e in eds if not self._problem(e, want_audio)]
        if not ok:
            return None
        want = (self.config["common"].get("preferred_language") or "").strip().lower()
        for e in ok:
            if e["isbn"] and e["isbn"] in isbns:
                return e
        def rank(e):
            fmt = e["format"].lower()
            return (0 if not want or e["language"].lower() == want else 1,
                    0 if is_audio(fmt) == want_audio else 1,
                    next((i for i, f in enumerate(FORMAT_RANK) if f in fmt), len(FORMAT_RANK)))
        return sorted(ok, key=rank)[0]

    def finalize(self, cand):
        """Pick the edition to link, and spot an existing entry on the wrong edition.
        - Your status already on an acceptable edition of this work: link that one (as ShelfSync does).
        - Otherwise link this candidate if it's acceptable, else the best acceptable edition of its work.
          A book you listened to (audiobook edition in Hardcover) goes to an audiobook edition when there is one.
        - Your status on an unwanted edition of the work (audiobook / other language): switch_from tells the engine
          to move it."""
        rid, wa = cand["id"], bool(cand.get("want_audio"))
        info = self._page(rid)
        mine = rid if info["status"] else (info["other_edition"] if info["other_edition"] != rid else None)
        mine_info = info if mine == rid else (self._page(mine) if mine else None)
        if mine and not mine_info["status"]:
            mine, mine_info = None, None                     # the link said so, but no status there after all
        isbns = cand.get("want_isbns") or []
        if mine and not self._problem(mine_info, wa):
            if not (wa and not mine_info["audio"]):
                return Match(mine, mine_info["pages"] or cand.get("pages"))
            # you listened, but your entry is on a print/ebook edition: move it to an audiobook edition if there is one
            eds, _ = self.editions(mine)
            aud = self._best_edition([e for e in eds if is_audio(e["format"])], isbns, True)
            if not aud:
                return Match(mine, mine_info["pages"] or cand.get("pages"))
            return Match(aud["id"], aud.get("pages") or mine_info["pages"], switch_from=mine,
                         note=f"chose the audiobook edition (not the {mine_info['format'] or 'print'} edition; "
                              "you listened)")
        if not self._problem(info, wa) and not (wa and not info["audio"]):
            target = {"id": rid, "pages": info["pages"] or cand.get("pages")}
        else:
            eds, mine_ed = self.editions(rid)
            mine = mine or mine_ed
            target = self._best_edition(eds, isbns, wa)
            if not target and not self._problem(info, wa):
                target = {"id": rid, "pages": info["pages"] or cand.get("pages")}    # e.g. no audiobook edition: print
            if not target:
                self.log.info("StoryGraph: no %s edition among the editions of %s ('%s'); trying other results",
                              self._wanted(wa), rid, cand.get("title") or "?")
                return None
        switch = mine if mine and mine != target["id"] else None
        note = None
        if target["id"] != rid or switch:
            why = self._problem(mine_info, wa) if switch and mine_info else self._problem(info, wa)
            note = f"chose another edition{f' (not the {why})' if why else ''}"
        return Match(target["id"], target.get("pages") or info["pages"] or cand.get("pages"), switch_from=switch,
                     note=note)

    def _wanted(self, want_audio=False):
        c = self.config["common"]
        lang = (c.get("preferred_language") or "").strip()
        kind = "" if want_audio else ("non-audiobook" if c.get("avoid_audiobooks", True) else "")
        return " ".join(x for x in (lang, kind) if x) or "usable"

    CAN_REMOVE = True
    ADD_PAGE = BASE + "/books/new"

    def remove_book(self, remote_id):
        """StoryGraph's own "remove book" button (removes your status, dates and tags for this edition)."""
        info = self._page(remote_id)
        if not info["status"]:
            return False
        r = self._req("POST", f"/remove-book/{remote_id}", params={"remove_tags": "true"},
                      headers=self._xhr(remote_id, info["csrf"]))
        if not (200 <= r.status_code < 300 or r.status_code in (302, 303)):
            raise ProviderError(f"StoryGraph remove -> HTTP {r.status_code}")
        if self._page(remote_id)["status"]:
            raise ProviderError("StoryGraph didn't confirm the removal")
        return True

    def switch_edition(self, from_id, to_id):
        """Move your entry (status, dates, review/rating) from one edition to another of the same work, with
        StoryGraph's own "switch to this edition" button."""
        page = self._req("GET", f"/books/{to_id}/editions")
        csrf = _csrf(page.text)
        if not csrf:
            raise ProviderError("StoryGraph: CSRF token not found on the editions page")
        r = self._req("POST", "/switch-editions", data={"authenticity_token": csrf, "from_book_id": from_id,
                                                        "to_book_id": to_id}, headers={
            "X-CSRF-Token": csrf, "Referer": f"{BASE}/books/{to_id}/editions",
            "Accept": "text/vnd.turbo-stream.html, text/html, application/xhtml+xml",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        if r.status_code not in (200, 302, 303):
            raise ProviderError(f"StoryGraph: switching edition -> HTTP {r.status_code}")
        if not self._page(to_id)["status"]:
            raise ProviderError("StoryGraph didn't confirm the edition switch")

    def read_state(self, remote_id):
        info = self._page(remote_id)
        state = {"status": info["status"], "rating": None, "finished_dates": set(), "known": {"rating"}}
        if info["reading_start"]:
            state["reading_since"] = info["reading_start"]["date"]
            state["known"].add("reading_since")
        href = info["review_href"]
        if href and "/new" not in href:                       # "see review": read the stars off the edit form
            href = href if href.endswith("/edit") else href + "/edit"
            page = self._req("GET", urljoin(BASE, href))
            for form in parse_forms(page.text):
                f = dict(form["fields"])
                if "stars_integer" in f:
                    whole = int(f["stars_integer"] or 0)
                    dec = int(f.get("stars_decimal") or 0)
                    total = whole + dec / 100
                    state["rating"] = total if total > 0 else None
                    break
        if info["status"] == "read":
            reads = self._reads(remote_id, info["read_edits"])
            state["finished_dates"] = {r["finished"] for r in reads if r["finished"]}
            state["started_dates"] = {r["started"] for r in reads if r["started"]}
            if reads:                                         # a read whose dates can be changed: worth comparing
                state["known"] |= {"finished_on", "started_on"}
        return state

    def _reads(self, remote_id, edit_paths):
        """Your finished reads of a book: each one's own dates form, opened from its "edit read dates" link."""
        out = []
        for path in edit_paths:
            r = self._req("GET", path, headers={"Accept": TURBO_ACCEPT, "Referer": f"{BASE}/books/{remote_id}"})
            form = parse_read_form(r.text) if r.status_code == 200 else None
            if not form:
                raise ProviderError(f"StoryGraph: a read's dates didn't open (HTTP {r.status_code})")
            out.append(dict(form, path=path))
        return out

    # ---- writes
    def set_status(self, remote_id, status, book):
        info = self._page(remote_id)
        csrf = info["csrf"]
        def send(s):
            return self._req("POST", "/update-status.js", params={"book_id": remote_id, "status": s},
                             data={"authenticity_token": csrf}, headers=self._xhr(remote_id, csrf))
        if info["status"] != status:         # already there (a status re-sent for its dates): nothing to change
            r = send(STATUS[status])
            if status == "reading" and (r.status_code == 422 or (r.status_code == 302 and r.sign_in_redirect)):
                r = send("rereading")            # already-read books are "re-read" on StoryGraph
            if r.sign_in_redirect:
                raise ProviderError("StoryGraph sent the status update to its sign-in page (signed out?)")
            if not (200 <= r.status_code < 300 or r.status_code == 302):
                raise ProviderError(f"StoryGraph status update -> HTTP {r.status_code}")
            info = None                          # the page has changed
        since = (getattr(book, "reading_since", None) or "")[:10]
        if status == "reading" and since:
            try:
                self._set_reading_start(remote_id, since, info)
            # the status is right: the date doesn't fail it
            except (ProviderError, requests.RequestException, ValueError) as e:
                self.log.warning("StoryGraph: start date for '%s' not saved: %s", book.title, e)
        if status == "read" and book is not None and getattr(book, "finished_on", None):
            try:
                self._set_read_dates(remote_id, book, info)
            except ReadMissing:
                raise
            # the status is right: the dates don't fail it
            except (ProviderError, requests.RequestException, ValueError) as e:
                self.log.warning("StoryGraph: read dates for '%s' not saved: %s", book.title, e)

    sends_reading_start = True

    def _set_reading_start(self, remote_id, since, info=None):
        """The start date of the read in progress, through its own "Click to edit start date" form (a journal entry)."""
        rs = (info or self._page(remote_id))["reading_start"]
        if not rs or rs["date"] == since:
            return
        r = self._req("GET", rs["path"], headers={"Accept": TURBO_ACCEPT, "Referer": f"{BASE}/books/{remote_id}"})
        form = next((f for f in parse_forms(r.text) if "journal" in f["action"]
                     and {"journal_entry[day]", "journal_entry[month]",
                          "journal_entry[year]"} <= {n for n, _ in f["fields"]}), None)
        if r.status_code != 200 or not form:
            raise ProviderError(f"StoryGraph: the start date form didn't open (HTTP {r.status_code})")
        y, m, d = (str(int(x)) for x in since.split("-"))
        parts = {"journal_entry[year]": y, "journal_entry[month]": m, "journal_entry[day]": d}
        fields = [(n, parts.get(n, v)) for n, v in form["fields"]]
        csrf = next((v for n, v in fields if n == "authenticity_token"), "")
        p = self._req("POST", form["action"], data=fields, headers={
            "X-CSRF-Token": csrf, "Referer": urljoin(BASE, rs["path"]), "Accept": TURBO_ACCEPT,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        if p.sign_in_redirect:
            raise ProviderError("StoryGraph sent the start date to its sign-in page (signed out?)")
        if p.status_code not in (200, 302, 303):
            raise ProviderError(f"StoryGraph start date -> HTTP {p.status_code}")
        if (self._page(remote_id)["reading_start"] or {}).get("date") != since:
            raise ProviderError("StoryGraph didn't keep the start date")

    def _set_read_dates(self, remote_id, book, info=None):
        """Hardcover's start and finish dates on the finished read, through that read's own dates form: the read
        that's the same one (read_to_date). A read is never made from here (StoryGraph makes it with the status)."""
        fin = book.finished_on[:10]
        reads = self._reads(remote_id, (info or self._page(remote_id))["read_edits"])
        if not reads:
            return
        read = read_to_date(reads, book, lambda x: x["id"])
        if not read:
            raise ReadMissing("StoryGraph has your earlier read but not this one: add it there (Read again) to keep "
                              "both dates")
        start = (book.started_on or "")[:10]
        start = start if start and start <= fin else None
        if read["finished"] == fin and (not start or read["started"] == start):
            return
        parts = dict(zip(("read_instance[year]", "read_instance[month]", "read_instance[day]"),
                         (str(int(x)) for x in fin.split("-"))))
        if start:
            parts.update(zip(("read_instance[start_year]", "read_instance[start_month]", "read_instance[start_day]"),
                             (str(int(x)) for x in start.split("-"))))
        # everything else on the form goes back as it was
        fields = [(n, parts.get(n, v)) for n, v in read["fields"]]
        csrf = next((v for n, v in fields if n == "authenticity_token"), "")
        r = self._req("POST", read["action"], data=fields, headers={
            "X-CSRF-Token": csrf, "Referer": urljoin(BASE, read["path"]), "Accept": TURBO_ACCEPT,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        if r.sign_in_redirect:
            raise ProviderError("StoryGraph sent the read dates to its sign-in page (signed out?)")
        if r.status_code not in (200, 302, 303):
            raise ProviderError(f"StoryGraph read dates -> HTTP {r.status_code}")
        kept = next((x for x in self._reads(remote_id, [read["path"]])), {})
        if kept.get("finished") != fin or (start and kept.get("started") != start):
            raise ProviderError("StoryGraph didn't keep the read dates")

    def set_progress(self, remote_id, book, by_pages, remote_pages):
        info = self._page(remote_id)
        total = info["pages"] or remote_pages
        page = mapped_page(book, total)
        if by_pages and page is not None:
            kind, val = "pages", page
        elif book.percent is not None:
            kind, val = "percentage", book.percent
        else:
            return
        r = self._req("POST", "/update-progress", headers=self._xhr(remote_id, info["csrf"]), data={
            "read_status[progress_number]": val, "read_status[progress_type]": kind,
            "read_status[book_num_of_pages]": info["pages"] or 0, "book_id": remote_id,
            "on_book_page": "true", "authenticity_token": info["csrf"]})
        if r.sign_in_redirect:
            raise ProviderError("StoryGraph sent the progress update to its sign-in page (signed out?)")
        if not (200 <= r.status_code < 300 or r.status_code == 302):
            raise ProviderError(f"StoryGraph progress update -> HTTP {r.status_code}")

    supports_reviews = True

    def _review_form(self, remote_id):
        href = self._page(remote_id)["review_href"]
        if href and "/new" not in href and not href.endswith("/edit"):
            href += "/edit"
        form_url = urljoin(BASE, href or f"/reviews/new?book_id={remote_id}")
        page = self._req("GET", form_url)
        forms = ([f for f in parse_forms(page.text) if "/reviews" in f["action"]]
                 or [f for f in parse_forms(page.text) if any(n.startswith("review[") for n, _ in f["fields"])])
        if not forms:
            raise ProviderError("StoryGraph: review form not found (page layout changed?)")
        return form_url, page, forms[0], bool(href and "/new" not in href)

    def get_review(self, remote_id, book):
        _u, _p, form, exists = self._review_form(remote_id)
        if not exists:
            return None
        return next((v for n, v in form["fields"] if n == "review[explanation]"), None) or None

    def set_review(self, remote_id, text, spoilers, book):
        form_url, page, form, exists = self._review_form(remote_id)
        fields = [(n, v) for n, v in form["fields"] if n != "review[explanation]"]
        fields.append(("review[explanation]", trix_html(text)))
        names = {n for n, _ in fields}
        if not exists and book is not None and getattr(book, "rating", None) and not any(
                n == "stars_integer" and v for n, v in fields):
            whole, dec = star_fields(book.rating)
            fields = [(n, v) for n, v in fields if n not in ("stars_integer", "stars_decimal")]
            fields += [("stars_integer", whole), ("stars_decimal", dec)]
        for k, v in (("review[book_id]", remote_id), ("return_to", f"/books/{remote_id}"), ("button", "")):
            if k not in names:
                fields.append((k, v))
        csrf = next((v for n, v in fields if n == "authenticity_token"), None) or _csrf(page.text) or ""
        if not any(n == "authenticity_token" for n, _ in fields):
            fields.append(("authenticity_token", csrf))
        r = self._req("POST", urljoin(form_url, form["action"] or "/reviews"), data=fields, headers={
            "X-CSRF-Token": csrf, "Referer": form_url,
            "Accept": "text/vnd.turbo-stream.html, text/html, application/xhtml+xml",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        if r.status_code not in (200, 302, 303):
            raise ProviderError(f"StoryGraph review -> HTTP {r.status_code}")

    def set_rating(self, remote_id, rating, book):
        """No standalone rating: load the review form, change only the stars, resubmit (plugin saveReview)."""
        href = self._page(remote_id)["review_href"]
        if href and "/new" not in href and not href.endswith("/edit"):
            href += "/edit"
        form_url = urljoin(BASE, href or f"/reviews/new?book_id={remote_id}")
        page = self._req("GET", form_url)
        forms = ([f for f in parse_forms(page.text) if "/reviews" in f["action"]]
                 or [f for f in parse_forms(page.text) if any(n.startswith("review[") for n, _ in f["fields"])])
        if not forms:
            raise ProviderError("StoryGraph: review form not found (page layout changed?)")
        form = forms[0]
        whole, dec = star_fields(rating) if rating is not None else ("", "")
        fields = [(n, v) for n, v in form["fields"] if n not in ("stars_integer", "stars_decimal")]
        fields += [("stars_integer", whole), ("stars_decimal", dec)]
        names = {n for n, _ in fields}
        for k, v in (("review[book_id]", remote_id), ("return_to", f"/books/{remote_id}"), ("button", "")):
            if k not in names:
                fields.append((k, v))
        csrf = next((v for n, v in fields if n == "authenticity_token"), None) or _csrf(page.text) or ""
        if not any(n == "authenticity_token" for n, _ in fields):
            fields.append(("authenticity_token", csrf))
        r = self._req("POST", urljoin(form_url, form["action"] or "/reviews"), data=fields, headers={
            "X-CSRF-Token": csrf, "Referer": form_url,
            "Accept": "text/vnd.turbo-stream.html, text/html, application/xhtml+xml",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        if r.status_code not in (200, 302, 303):
            raise ProviderError(f"StoryGraph rating -> HTTP {r.status_code}")

    def clear_rating(self, remote_id, book):
        """Take your stars off: the review form sent back with no stars. True once the book page shows no rating."""
        if self.read_state(remote_id)["rating"] is None:
            return True
        self.set_rating(remote_id, None, book)
        return self.read_state(remote_id)["rating"] is None
