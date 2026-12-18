"""Sign in with Hardcover: OAuth's device flow (https://docs.hardcover.app/api/oauth), so nobody has to copy a token.
You approve a short code on hardcover.app; the sign-in then renews itself.

Hardcover's rules this is built around: an access token lasts a week; a refresh token lasts 6 months and works once,
each renewal giving a new one. Using one twice ends the whole sign-in, so the new one is saved before anything else
happens, only one thread renews at a time, and a renewal whose answer never came isn't tried again while the access
token still works."""
import os
import threading
import time
import requests
from .hardcover import HardcoverError

BASE = "https://api.hardcover.app/oauth2"
# Heliograph's public id on Hardcover (Account → Developer apps). Not a secret: it only names the app. Without one
# (here or in hardcover.client_id), the button isn't shown and a pasted token is the way in.
CLIENT_ID = os.environ.get("HELIOGRAPH_HARDCOVER_CLIENT_ID", "adc6f602-4b92-4df3-92ab-5c94a4cc1aa1")
# read: your library, lists, goal and notes. write: only used by the buttons that change something on Hardcover.
SCOPES = ("read:catalog read:library read:journal read:lists read:goals read:me:content "
          "write:library write:reviews write:lists write:catalog:append")
NEW_TOKEN_URL = "https://hardcover.app/account/api/keys/new"
EARLY = 2 * 86400                # renew this long before the access token runs out
RETRY = 3600                     # after a renewal that got no answer
_LOCKS, _LOCKS_LOCK = {}, threading.Lock()


class SignInEnded(HardcoverError):
    pass


def client_id(cfg):
    return (cfg["hardcover"].get("client_id") or CLIENT_ID or "").strip()


def signed_in(cfg):
    return bool(cfg["hardcover"].get("refresh_token"))


def connected(cfg):
    """Is there any way into Hardcover: a sign-in or a pasted token?"""
    return signed_in(cfg) or bool((cfg["hardcover"].get("token") or "").strip())


def _post(path, data):
    r = requests.post(f"{BASE}/{path}", data=data, timeout=30, headers={"User-Agent": "Heliograph"})
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body if isinstance(body, dict) else {}


def _keep(cfg, body):
    """Save a token answer. Both tokens change together, and are on disk before they're used."""
    if not body.get("access_token"):
        raise HardcoverError("Hardcover's sign-in gave no access token")
    hc = cfg["hardcover"]
    hc["access_token"] = body["access_token"]
    hc["refresh_token"] = body.get("refresh_token") or hc.get("refresh_token") or ""
    hc["access_until"] = int(time.time() + int(body.get("expires_in") or 7 * 86400))
    cfg.save()


def forget(cfg):
    cfg["hardcover"].update(access_token="", refresh_token="", access_until=0)
    cfg.save()


class Session:
    """The token for each request: your sign-in's, renewed when it's due, else the one you pasted."""
    def __init__(self, cfg, log=None, early=True):
        self.cfg, self.log, self.early = cfg, log, early
        with _LOCKS_LOCK:
            self.lock = _LOCKS.setdefault(str(getattr(cfg, "path", id(cfg))), threading.Lock())
        self.unanswered = 0

    def token(self, rejected=None):
        """`rejected`: the token Hardcover just refused, so it's renewed now (unless another thread already did)."""
        hc = self.cfg["hardcover"]
        if not hc.get("refresh_token"):
            return hc.get("token") or ""
        with self.lock:
            if not hc.get("refresh_token"):                       # signed out while waiting
                return hc.get("token") or ""
            left = (hc.get("access_until") or 0) - time.time()
            works = left > 60 and hc.get("access_token") and hc["access_token"] != rejected
            if works and not (self.early and left < EARLY and time.time() - self.unanswered > RETRY):
                return hc["access_token"]
            return self._renew(hc, works)

    def _renew(self, hc, works):
        try:
            code, body = _post("token", {"grant_type": "refresh_token", "refresh_token": hc["refresh_token"],
                                         "client_id": client_id(self.cfg)})
        except requests.RequestException as e:
            self.unanswered = time.time()
            if works:
                return hc["access_token"]
            raise HardcoverError(f"Couldn't reach Hardcover to renew your sign-in ({type(e).__name__})")
        if code == 200:
            _keep(self.cfg, body)
            if self.log:
                until = time.strftime("%Y-%m-%d %H:%M", time.localtime(hc["access_until"]))
                self.log.info("Hardcover: sign-in renewed, good until %s (it renews itself before then)", until)
            return hc["access_token"]
        if code >= 500 or code == 429:
            self.unanswered = time.time()
            if works:
                return hc["access_token"]
            raise HardcoverError(f"Hardcover couldn't renew your sign-in (HTTP {code}); trying again")
        # refused: ended by you (Authorized Apps), after 6 months unused, or by a token used twice
        forget(self.cfg)
        if self.log:
            self.log.error("Hardcover ended the sign-in (%s): sign in again under Settings → Hardcover",
                           body.get("error") or f"HTTP {code}")
        if hc.get("token"):
            return hc["token"]
        raise SignInEnded("Hardcover signed Heliograph out. Sign in again: Settings → Hardcover")


class SignIn:
    """One sign-in in progress: shows a code, then waits for you to approve it on Hardcover."""
    def __init__(self, cfg, log, done, sleep=time.sleep):
        self.cfg, self.log, self.done, self.sleep = cfg, log, done, sleep
        self.state, self._cancel = {"state": "idle"}, False

    def start(self):
        if self.state["state"] == "waiting" and self.state["until"] > time.time():
            return self.view()
        cid = client_id(self.cfg)
        if not cid:
            raise ValueError("This Heliograph can't sign in to Hardcover: paste an API token instead")
        try:
            code, d = _post("device", {"client_id": cid, "scope": SCOPES})
        except requests.RequestException as e:
            raise HardcoverError(f"Couldn't reach Hardcover ({type(e).__name__})")
        if code != 200 or not d.get("device_code") or not d.get("user_code"):
            raise HardcoverError(f"Hardcover didn't start the sign-in: {d.get('error') or f'HTTP {code}'}")
        url = d.get("verification_uri_complete") or d.get("verification_uri") or ""
        if not url.startswith("https://hardcover.app/"):          # only ever send you to Hardcover
            url = "https://hardcover.app/link"
        self._cancel = False
        self.state = {"state": "waiting", "code": d["user_code"], "url": url,
                      "until": time.time() + int(d.get("expires_in") or 900)}
        shown = self.view()
        threading.Thread(target=self._wait, args=(cid, d["device_code"], max(1, int(d.get("interval") or 5))),
                         daemon=True, name="hardcover-sign-in").start()
        return shown

    def view(self):
        return dict(self.state)

    def cancel(self):
        self._cancel = True
        self.state = {"state": "idle"}
        return self.view()

    def _wait(self, cid, device, interval):
        mine = self.state
        while self.state is mine and not self._cancel and time.time() < mine["until"]:
            self.sleep(interval)
            if self.state is not mine or self._cancel:
                return
            try:
                code, d = _post("token", {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                          "device_code": device, "client_id": cid})
            except requests.RequestException:
                continue
            if code == 200:
                try:
                    _keep(self.cfg, d)
                    who = self.done()
                except Exception as e:
                    self.state = {"state": "failed", "error": str(e)[:300]}
                    return
                self.log.info("Signed in to Hardcover%s", f" as {who}" if who else "")
                self.state = {"state": "done", "user": who}
                return
            err = d.get("error")
            if err == "slow_down":
                interval += 5
            elif err != "authorization_pending" and code < 500:
                self.state = {"state": "failed", "error": {
                    "access_denied": "You said no on Hardcover, so nothing was connected",
                    "expired_token": "The code ran out before it was approved: start again"}.get(
                        err, f"Hardcover refused the sign-in ({err or code})")}
                return
        if self.state is mine:
            self.state = {"state": "failed", "error": "The code ran out before it was approved: start again"}


def sign_out(cfg, log):
    """Forget the sign-in here, and end it on Hardcover too (best effort)."""
    tok = cfg["hardcover"].get("refresh_token")
    forget(cfg)
    if tok:
        try:
            _post("revoke", {"token": tok, "token_type_hint": "refresh_token", "client_id": client_id(cfg)})
        except requests.RequestException as e:
            log.warning("Signed out of Hardcover here, but Hardcover couldn't be told (%s): remove Heliograph under "
                        "Authorized Apps there", type(e).__name__)
