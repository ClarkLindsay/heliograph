"""Notifications on your own devices (Web Push), for Heliograph on a Home Screen or in a browser.

The browser gives each device an address at its maker's push service (Apple, Google, Mozilla) and a key only that device
has. A message is encrypted for that key (RFC 8291), so the push service carries it without being able to read it, and
signed with this account's own key (VAPID, RFC 8292), so nobody else can send to the address. Both are kept in the
account's state database. A device whose address has expired is dropped the first time sending to it says so.
"""
import base64
import hashlib
import json
import os
import struct
import threading
import time
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY = "push_key"                              # this account's signing key (PEM)
DEVICES = "push_devices"
CONTACT = "https://github.com/ClarkLindsay/heliograph"     # VAPID wants a contact; the project's, never yours
TTL = 24 * 3600                               # a phone that's off gets it within a day, or not at all
MAX_DEVICES = 20
TEXT = 900                                    # characters of a message sent: services refuse payloads over 4 KB
_lock = threading.RLock()


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _point(public):
    return public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _signing_key(state):
    with _lock:
        pem = state.get(KEY)
        if pem:
            return serialization.load_pem_private_key(pem.encode(), None)
        key = ec.generate_private_key(ec.SECP256R1())
        state.set(KEY, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()).decode())
        return key


def public_key(state):
    """What a browser needs to subscribe: devices only accept messages signed by the matching private key."""
    return b64(_point(_signing_key(state).public_key()))


# ---- devices
def _load(state):
    try:
        return json.loads(state.get(DEVICES) or "[]")
    except ValueError:
        return []


def device_id(endpoint):
    return hashlib.sha256(endpoint.encode()).hexdigest()[:16]


def devices(state):
    """For Settings: [{id, name, added}]. The addresses themselves stay here."""
    return [{"id": device_id(d["endpoint"]), "name": d["name"], "added": d["added"]} for d in _load(state)]


def add(state, subscription, name):
    """Remember a device, from the browser's PushSubscription. ValueError if it isn't one."""
    sub = subscription if isinstance(subscription, dict) else {}
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    endpoint = str(sub.get("endpoint") or "")
    u = urlsplit(endpoint)
    if u.scheme != "https" or not u.hostname or len(endpoint) > 2000:
        raise ValueError("That isn't a notification address")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(str(keys.get("p256dh") or "")))
        if len(unb64(str(keys.get("auth") or ""))) != 16:
            raise ValueError
    except ValueError:
        raise ValueError("The browser's notification keys aren't valid")
    with _lock:
        kept = [d for d in _load(state) if d["endpoint"] != endpoint]
        if len(kept) >= MAX_DEVICES:
            raise ValueError(f"That's {MAX_DEVICES} devices already: remove one first")
        kept.append({"endpoint": endpoint, "p256dh": keys["p256dh"], "auth": keys["auth"],
                     "name": " ".join(str(name or "").split())[:40] or "Device", "added": time.time()})
        state.set(DEVICES, json.dumps(kept))
    return device_id(endpoint)


def remove(state, dev):
    with _lock:
        state.set(DEVICES, json.dumps([d for d in _load(state) if device_id(d["endpoint"]) != dev]))


# ---- sending
def encrypt(plain, p256dh, auth, salt=None, key=None):
    """One aes128gcm record for a device (RFC 8291). salt and key are fixed only by the test of the RFC's example."""
    salt, key = salt or os.urandom(16), key or ec.generate_private_key(ec.SECP256R1())
    theirs, ours = unb64(p256dh), _point(key.public_key())
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))

    def derive(salt, secret, info, n):
        return HKDF(algorithm=hashes.SHA256(), length=n, salt=salt, info=info).derive(secret)

    ikm = derive(unb64(auth), shared, b"WebPush: info\0" + theirs + ours, 32)
    cek = derive(salt, ikm, b"Content-Encoding: aes128gcm\0", 16)
    nonce = derive(salt, ikm, b"Content-Encoding: nonce\0", 12)
    return salt + struct.pack(">IB", 4096, len(ours)) + ours + AESGCM(cek).encrypt(nonce, plain + b"\x02", None)


def _authorization(key, endpoint, now=None):
    """The VAPID header: a short-lived ES256 token for this push service."""
    u = urlsplit(endpoint)
    claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": CONTACT}
    body = ".".join(b64(json.dumps(part, separators=(",", ":")).encode())
                    for part in ({"typ": "JWT", "alg": "ES256"}, claims))
    r, s = decode_dss_signature(key.sign(body.encode(), ec.ECDSA(hashes.SHA256())))
    return f"vapid t={body}.{b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}, k={b64(_point(key.public_key()))}"


def send(state, title, message, url="/", tag=None, badge=None):
    """Send to every device. ValueError if none took it. tag: a later message with the same one replaces it on the
    device. badge: the number on the app's icon (None: leave it alone)."""
    text = message if len(message) <= TEXT else message[:TEXT].rstrip() + "…"
    data = json.dumps({"title": title[:150], "body": text, "url": url, "tag": tag, "badge": badge}).encode()
    key, errors, reached = _signing_key(state), [], 0
    for d in _load(state):
        try:
            r = requests.post(d["endpoint"], data=encrypt(data, d["p256dh"], d["auth"]), timeout=20,
                              allow_redirects=False,
                              headers={"Authorization": _authorization(key, d["endpoint"]), "TTL": str(TTL),
                                       "Urgency": "high", "Content-Encoding": "aes128gcm",
                                       "Content-Type": "application/octet-stream"})
        except requests.RequestException as e:
            errors.append(f"{d['name']}: {type(e).__name__}")      # its text would hold the device's address
            continue
        if r.status_code in (404, 410):                            # uninstalled, or notifications turned off
            remove(state, device_id(d["endpoint"]))
            errors.append(f"{d['name']}: it no longer takes notifications, so it was removed")
        elif 200 <= r.status_code < 300:
            reached += 1
        else:
            errors.append(f"{d['name']}: refused ({r.status_code} {r.text[:120]})")
    if not reached:
        raise ValueError("; ".join(errors) or "no device has notifications on")
