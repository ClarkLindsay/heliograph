"""Sign in with Hardcover: the device flow, renewing once and only once, and what happens when it ends."""
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock
import requests
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from heliograph import hardcover, hardcover_login as login
from heliograph.config import Config

LOG = logging.getLogger("t")


class Resp:
    def __init__(self, code, body):
        self.status_code, self._b, self.headers = code, body, {}
    def json(self):
        return self._b
    def raise_for_status(self):
        pass


class Server:
    """Hardcover's token endpoint: refresh tokens work once, and using one twice ends the sign-in."""
    def __init__(self):
        self.n, self.valid, self.used, self.ended, self.posts, self.polls = 1, "hc_rt_1", set(), False, [], []
        self.down = None
    def post(self, url, data=None, json=None, headers=None, timeout=None):
        if url == hardcover.API:
            tok = headers["authorization"][7:]
            ok = tok in ("pasted", f"hc_at_{self.n}")
            return Resp(200, {"data": {"me": [{"id": 7, "username": "reader"}]}}) if ok else Resp(401, {})
        self.posts.append((url.rsplit("/", 1)[1], dict(data)))
        if self.down:
            raise self.down
        if url.endswith("/device"):
            return Resp(200, {"device_code": "D", "user_code": "ABCD-1234", "interval": 5, "expires_in": 900,
                              "verification_uri": "https://hardcover.app/link",
                              "verification_uri_complete": "https://hardcover.app/link?code=ABCD-1234"})
        if url.endswith("/revoke"):
            return Resp(200, {})
        if data["grant_type"].endswith("device_code"):
            return self.polls.pop(0)
        time.sleep(0.02)                                     # so two threads would overlap
        rt = data["refresh_token"]
        if rt in self.used:
            self.ended = True
        if self.ended or rt != self.valid:
            return Resp(400, {"error": "invalid_grant"})
        self.used.add(rt)
        self.n += 1
        self.valid = f"hc_rt_{self.n}"
        return Resp(200, {"access_token": f"hc_at_{self.n}", "refresh_token": self.valid, "expires_in": 7 * 86400})


def setup(tmp, **hc):
    cfg = Config(os.path.join(tmp, "c.json"), env=False)
    cfg["hardcover"].update({"client_id": "app", "access_token": "hc_at_1", "refresh_token": "hc_rt_1",
                             "access_until": time.time() + 7 * 86400}, **hc)
    cfg.save()
    s = Server()
    return cfg, s, mock.patch.object(requests, "post", s.post)


def saved(cfg):
    return Config(cfg.path, env=False)["hardcover"]


def test_signing_in():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp, access_token="", refresh_token="", access_until=0)
        s.polls = [Resp(400, {"error": "authorization_pending"}), Resp(400, {"error": "slow_down"}),
                   Resp(200, {"access_token": "hc_at_1", "refresh_token": "hc_rt_1", "expires_in": 604800})]
        waits = []
        with net:
            assert not login.connected(cfg)
            si = login.SignIn(cfg, LOG, lambda: "reader", sleep=waits.append)
            v = si.start()
            assert v["code"] == "ABCD-1234" and v["url"].startswith("https://hardcover.app/link")
            for _ in range(100):
                if si.view()["state"] != "waiting":
                    break
                time.sleep(0.02)
            assert si.view() == {"state": "done", "user": "reader"}, si.view()
        assert waits == [5, 5, 10] and login.signed_in(cfg) and saved(cfg)["refresh_token"] == "hc_rt_1"
        assert "write:library" in s.posts[0][1]["scope"] and "all" not in s.posts[0][1]["scope"].split()


def test_saying_no_and_running_out():
    with tempfile.TemporaryDirectory() as tmp:
        for err, word in (("access_denied", "said no"), ("expired_token", "ran out")):
            cfg, s, net = setup(tmp, access_token="", refresh_token="")
            s.polls = [Resp(400, {"error": err})]
            with net:
                si = login.SignIn(cfg, LOG, lambda: "x", sleep=lambda _s: None)
                si.start()
                for _ in range(100):
                    if si.view()["state"] != "waiting":
                        break
                    time.sleep(0.02)
            assert si.view()["state"] == "failed" and word in si.view()["error"] and not login.signed_in(cfg)
        cfg["hardcover"]["client_id"] = ""
        with mock.patch.object(login, "CLIENT_ID", ""):
            try:
                si.start()
                raise AssertionError("no app id, no sign-in")
            except ValueError:
                pass


def test_a_link_elsewhere_is_never_shown():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp)
        real = s.post
        def post(url, **kw):
            r = real(url, **kw)
            if url.endswith("/device"):
                r._b["verification_uri_complete"] = "https://evil.example/link"
            return r
        with mock.patch.object(requests, "post", post):
            si = login.SignIn(cfg, LOG, lambda: "x", sleep=lambda _s: si.cancel())
            assert si.start()["url"] == "https://hardcover.app/link"


def test_renewed_early_once_and_saved():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp, access_until=time.time() + 3600)
        with net:
            got = []
            log = mock.Mock()
            threads = [threading.Thread(target=lambda: got.append(login.Session(cfg, log).token())) for _ in range(8)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            assert got == ["hc_at_2"] * 8 and s.n == 2 and not s.ended, (got, s.n)
            assert saved(cfg)["refresh_token"] == "hc_rt_2" and saved(cfg)["access_token"] == "hc_at_2"
            # a check from another process leaves renewing to the server
            cfg["hardcover"]["access_until"] = time.time() + 3600
            assert login.Session(cfg, LOG, early=False).token() == "hc_at_2" and s.n == 2
            said = [c.args[0] % c.args[1:] for c in log.info.call_args_list]           # once, and never the tokens
            assert len(said) == 1 and "sign-in renewed, good until 20" in said[0] and "hc_" not in said[0]


def test_no_answer_isnt_tried_again_at_once():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp, access_until=time.time() + 3600)
        with net:
            s.down = requests.ConnectTimeout("slow")
            ses = login.Session(cfg, LOG)
            assert ses.token() == "hc_at_1" and ses.token() == "hc_at_1" and len(s.posts) == 1
            cfg["hardcover"]["access_until"] = 0
            try:
                ses.token()
                raise AssertionError("an access token that ran out can't be used")
            except hardcover.HardcoverError as e:
                assert "renew" in str(e) and not isinstance(e, login.SignInEnded)
            assert login.signed_in(cfg)                       # a network problem never signs you out


def test_the_end_of_a_sign_in():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp, access_until=0)
        s.ended = True
        with net:
            try:
                login.Session(cfg, LOG).token()
                raise AssertionError("should say it ended")
            except login.SignInEnded as e:
                assert "Sign in again" in str(e)
            assert not login.signed_in(cfg) and not saved(cfg)["refresh_token"]
        cfg, s, net = setup(tmp, access_until=0, token="pasted")        # a pasted token carries on
        s.ended = True
        with net:
            assert login.Session(cfg, LOG).token() == "pasted"


def test_client_renews_after_a_401():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp, access_token="hc_at_old")
        with net:
            hc = hardcover.HardcoverClient("", login.Session(cfg, LOG))
            assert hc.user_id == 7 and hc.username == "reader" and s.n == 2
            s.n = 99                                          # refused again: no endless renewing
            s.ended = True
            try:
                hc._q("query { me { id } }")
                raise AssertionError("refused")
            except hardcover.HardcoverError:
                pass


def test_pasted_tokens_work_as_before_and_secrets_are_encrypted():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp, access_token="", refresh_token="", token="Bearer pasted")
        with net:
            assert hardcover.HardcoverClient("", login.Session(cfg, LOG)).user_id == 7 and not s.posts
        from heliograph.config import SECRET_FIELDS
        assert {("hardcover", "access_token"), ("hardcover", "refresh_token")} <= SECRET_FIELDS


def test_signing_out():
    with tempfile.TemporaryDirectory() as tmp:
        cfg, s, net = setup(tmp)
        with net:
            login.sign_out(cfg, LOG)
        assert not login.connected(cfg) and s.posts[0][0] == "revoke" and s.posts[0][1]["token"] == "hc_rt_1"
        assert "hc_rt_1" not in Path(cfg.path).read_text()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("hardcover login tests passed")
