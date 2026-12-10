import json
import os
import sys
import tempfile
from unittest import mock

import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature  # noqa: E402
from heliograph import alerts, push  # noqa: E402
from heliograph.state import State  # noqa: E402

# RFC 8291, section 5 and appendix A
UA = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
SUB = {"endpoint": "https://push.example/abc", "keys": {"p256dh": UA, "auth": AUTH}}


def state(tmp):
    return State(os.path.join(tmp, "s.db"))


def test_encryption_matches_the_rfc_example():
    key = ec.derive_private_key(int.from_bytes(push.unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
                                ec.SECP256R1())
    out = push.encrypt(b"When I grow up, I want to be a watermelon", UA, AUTH,
                       salt=push.unb64("DGv6ra1nlYgDCS1FRnbzlw"), key=key)
    assert push.b64(out) == ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmY"
                             "WAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexS"
                             "gSxsj_Qulcy4a-fN")


def test_signature_names_the_service_and_verifies():
    key = ec.generate_private_key(ec.SECP256R1())
    head = push._authorization(key, SUB["endpoint"], now=1000)
    token, k = head[len("vapid t="):].split(", k=")
    body, _, sig = token.rpartition(".")
    claims = json.loads(push.unb64(body.split(".")[1]))
    assert claims["aud"] == "https://push.example" and claims["exp"] == 1000 + 43200 and "@" not in claims["sub"]
    raw = push.unb64(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.unb64(k))
    pub.verify(der, body.encode(), ec.ECDSA(hashes.SHA256()))


def test_devices_are_checked_kept_once_and_removed():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        st = state(tmp)
        assert push.public_key(st) == push.public_key(st)                 # one key per account, kept
        for bad in (None, {}, dict(SUB, endpoint="http://push.example/a"),
                    dict(SUB, keys={"p256dh": "x", "auth": AUTH}),
                    dict(SUB, keys={"p256dh": UA, "auth": "short"}), dict(SUB, keys=None)):
            try:
                push.add(st, bad, "x")
                raise AssertionError(f"accepted {bad}")
            except ValueError:
                pass
        dev = push.add(st, SUB, "  My  iPhone ")
        push.add(st, SUB, "My iPhone")                                    # the same device again: not twice
        assert [(d["id"], d["name"]) for d in push.devices(st)] == [(dev, "My iPhone")]
        assert "push.example" not in json.dumps(push.devices(st))
        push.remove(st, dev)
        assert push.devices(st) == []


def test_as_an_alert_channel():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        st = state(tmp)
        assert alerts.channels({}, state=st) == []                        # no device: not a channel
        push.add(st, SUB, "iPhone")
        assert alerts.channels({}, state=st) == ["push"] and alerts.channels({}) == []
        assert alerts.channels({"push_for": "alerts"}, "digest", state=st) == []
        ok = mock.Mock(status_code=201, text="")
        with (mock.patch("requests.post", return_value=ok) as post,
              mock.patch("heliograph.push.encrypt", side_effect=lambda data, *a: data)):
            assert alerts.send({}, "Goodreads: login failing", "m" * 5000, state=st, tag="login:goodreads",
                               badge=2) == {"push": None}
            data = json.loads(post.call_args[1]["data"])
            assert data["title"] == "Goodreads: login failing" and data["badge"] == 2 and data["url"] == "/"
            assert data["tag"] == "login:goodreads" and len(post.call_args[1]["data"]) < 3900
            assert alerts.send({}, "Your week", "m", level="digest", state=st) == {}
            alerts.send({"push_for": "all"}, "Your week", "m", level="digest", state=st)
            assert json.loads(post.call_args[1]["data"])["url"] == "/?tab=reading"
        # a hiccup keeps the device and never shows its address; "gone" removes it
        with mock.patch("requests.post", side_effect=requests.ConnectionError("https://push.example/abc")):
            err = alerts.send({}, "t", "m", state=st)["push"]
            assert "iPhone" in err and "push.example" not in err and len(push.devices(st)) == 1
        with mock.patch("requests.post", return_value=mock.Mock(status_code=410, text="")):
            assert "removed" in alerts.send({}, "t", "m", state=st)["push"]
        assert push.devices(st) == []


if __name__ == "__main__":
    for t in (test_encryption_matches_the_rfc_example, test_signature_names_the_service_and_verifies,
              test_devices_are_checked_kept_once_and_removed, test_as_an_alert_channel):
        t()
    print("push tests passed")
