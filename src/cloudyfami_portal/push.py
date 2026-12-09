"""Reminders on a person's phone when /home is not open (Web Push, 2026-12-10).

A device signed in to /home subscribes in its own browser (the person presses 「開啟提醒」 and allows it in the
system's own prompt); the subscription is kept against that device, one per device. When a message for the
person arrives, the platform waits `delay` seconds; a device that has not got it by then (its page is not open)
gets a push, through its browser's own push service (Apple's, Google's, Mozilla's), not a third party of ours.

What leaves the platform is only one of the fixed sentences in TEXTS, chosen by who sent the message: never its
content, a name or a question. Messages are sealed end to end, so the platform could not read more anyway.

- A device gets at most one push every `spacing` seconds (5 minutes); one held back is not sent later.
- No push for a message already read or answered: acknowledged by any of the person's devices, or out on this
  device's poll now (Relay.unseen_by).
- Each household has a switch (`push`, on by default in phase one, ADR 0043/0044), kept in
  `household_settings`; the operator's console turns it off and on.
- Only senders that are a household's HCA or a family member are announced; answers from services (the
  person asked and is waiting) and receipts are not.

The application server's key (VAPID, RFC 8292) is `<db>.vapid-key`, made on first use, mode 600. It is never
printed or logged; only its public half is served (GET /v1/push/key). Content is encrypted per RFC 8291
(aes128gcm), so the push service sees neither the sentence nor which one it is.

Endpoints are accepted only on the known push services' hosts over HTTPS (PUSH_HOSTS), so a subscription
cannot make the platform call anywhere else. Tests pass their own `accepts` to use a local fake endpoint.
"""
import base64
import heapq
import hmac
import itertools
import json
import logging
import os
import sqlite3
import threading
import time
from hashlib import sha256
from pathlib import Path
from urllib import error as urlerror
from urllib import parse, request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = logging.getLogger(__name__)

TITLE = 'Cloudyfami'
TEXTS = {'hca': '家裡的 HCA 有新的消息給您，請打開 Cloudyfami 看看。',
         'family': '您有一則家人傳來的新訊息。'}
OPEN = '/home'
DELAY = 20.0          # seconds after a message arrives before a device that has not got it is reminded
SPACING = 300.0       # at most one push per device in this many seconds
TTL = 4 * 3600        # how long a push service keeps trying to reach the phone
RECORD_SIZE = 4096
PUSH_HOSTS = ('push.apple.com', 'fcm.googleapis.com', 'push.services.mozilla.com', 'notify.windows.com')
SUBJECT = 'https://cloudyfami.com'
SETTING = 'push'
DEFAULTS = {SETTING: True}   # phase one: open (ADR 0043); each household's own value wins (ADR 0044)

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS push_subscriptions (
    device TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_push_at REAL
);
CREATE TABLE IF NOT EXISTS household_settings (
    household TEXT NOT NULL,
    setting TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    set_at REAL NOT NULL,
    set_by TEXT,
    PRIMARY KEY (household, setting)
);
'''


class PushError(ValueError):
    pass


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def unb64url(text):
    if not isinstance(text, str):
        raise PushError('expected base64url text')
    try:
        return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise PushError('not base64url') from exc


def _hmac(key, data):
    return hmac.new(key, data, sha256).digest()


def _point(public_key):
    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(plaintext, ua_public, auth_secret, *, salt=None, as_private=None):
    """`plaintext` encrypted for a subscription (RFC 8291, one aes128gcm record of RFC 8188)."""
    if len(ua_public) != 65 or ua_public[0] != 4:
        raise PushError('the subscription key is not an uncompressed P-256 point')
    if len(auth_secret) != 16:
        raise PushError('the subscription auth secret is not 16 bytes')
    salt = salt if salt is not None else os.urandom(16)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = _point(as_private.public_key())
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    shared = as_private.exchange(ec.ECDH(), peer)
    ikm = _hmac(_hmac(auth_secret, shared), b'WebPush: info\x00' + ua_public + as_public + b'\x01')
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b'Content-Encoding: aes128gcm\x00\x01')[:16]
    nonce = _hmac(prk, b'Content-Encoding: nonce\x00\x01')[:12]
    if len(plaintext) + 1 + 16 > RECORD_SIZE:
        raise PushError('too long for one record')
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b'\x02', None)
    return salt + RECORD_SIZE.to_bytes(4, 'big') + bytes([len(as_public)]) + as_public + ciphertext


def vapid_key(path):
    """The platform's VAPID private key at `path`, made on first use with mode 600."""
    path = Path(path)
    if not path.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(pem)
    os.chmod(path, 0o600)
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def public_key_text(key):
    """The VAPID public key as browsers take it (`applicationServerKey`)."""
    return b64url(_point(key.public_key()))


def vapid_authorization(endpoint, key, *, subject=SUBJECT, now=None, lifetime=12 * 3600):
    """The Authorization header for one push to `endpoint` (RFC 8292)."""
    url = parse.urlsplit(endpoint)
    claims = {'aud': f'{url.scheme}://{url.netloc}', 'exp': int((now or time.time()) + lifetime), 'sub': subject}
    head = b64url(json.dumps({'typ': 'JWT', 'alg': 'ES256'}, separators=(',', ':')).encode())
    body = b64url(json.dumps(claims, separators=(',', ':')).encode())
    r, s = decode_dss_signature(key.sign(f'{head}.{body}'.encode(), ec.ECDSA(hashes.SHA256())))
    token = f'{head}.{body}.{b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}'
    return f'vapid t={token}, k={public_key_text(key)}'


def known_push_service(endpoint):
    url = parse.urlsplit(endpoint)
    host = (url.hostname or '').lower()
    return url.scheme == 'https' and any(host == known or host.endswith('.' + known) for known in PUSH_HOSTS)


class Store:
    """Subscriptions by device, and each household's switches."""

    def __init__(self, path, *, clock=time.time):
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute('PRAGMA busy_timeout = 5000')
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()
        self._clock = clock

    def close(self):
        with self._lock:
            self._db.close()

    def subscribe(self, device, principal, endpoint, p256dh, auth):
        with self._lock:
            self._db.execute(
                'INSERT INTO push_subscriptions (device, principal, endpoint, p256dh, auth, created_at) VALUES'
                ' (?, ?, ?, ?, ?, ?) ON CONFLICT (device) DO UPDATE SET principal = excluded.principal,'
                ' endpoint = excluded.endpoint, p256dh = excluded.p256dh, auth = excluded.auth,'
                ' created_at = excluded.created_at',
                (device, principal, endpoint, p256dh, auth, self._clock()))

    def unsubscribe(self, device):
        with self._lock:
            return self._db.execute('DELETE FROM push_subscriptions WHERE device = ?', (device,)).rowcount > 0

    def subscription(self, device):
        with self._lock:
            return self._db.execute('SELECT * FROM push_subscriptions WHERE device = ?', (device,)).fetchone()

    def of(self, principal):
        with self._lock:
            return self._db.execute('SELECT * FROM push_subscriptions WHERE principal = ?', (principal,)).fetchall()

    def pushed(self, device, at):
        with self._lock:
            self._db.execute('UPDATE push_subscriptions SET last_push_at = ? WHERE device = ?', (at, device))

    def setting(self, household, setting=SETTING):
        with self._lock:
            row = self._db.execute('SELECT enabled FROM household_settings WHERE household = ? AND setting = ?',
                                   (household, setting)).fetchone()
        return DEFAULTS.get(setting, False) if row is None else bool(row['enabled'])

    def set_setting(self, household, enabled, *, setting=SETTING, by=None):
        if not isinstance(household, str) or not household.strip():
            raise PushError('要指定是哪一戶')
        with self._lock:
            self._db.execute(
                'INSERT INTO household_settings (household, setting, enabled, set_at, set_by) VALUES (?, ?, ?, ?, ?)'
                ' ON CONFLICT (household, setting) DO UPDATE SET enabled = excluded.enabled,'
                ' set_at = excluded.set_at, set_by = excluded.set_by',
                (household, setting, int(bool(enabled)), self._clock(), by))

    def settings(self):
        """Every household that has a value of its own: {household: {setting: enabled}}."""
        with self._lock:
            rows = self._db.execute('SELECT household, setting, enabled FROM household_settings').fetchall()
        result = {}
        for row in rows:
            result.setdefault(row['household'], {})[row['setting']] = bool(row['enabled'])
        return result


def _post(endpoint, body, headers, timeout=10.0):
    """POST to a push service; its HTTP status (0 when it could not be reached)."""
    try:
        with request.urlopen(request.Request(endpoint, data=body, headers=headers, method='POST'),
                             timeout=timeout) as response:
            return response.status
    except urlerror.HTTPError as exc:
        return exc.code
    except (urlerror.URLError, OSError):
        return 0


class Pusher:
    """Sends the reminders. `notice` is called for each message the platform accepts; a thread sends."""

    def __init__(self, db, relay, registry, *, key=None, subject=SUBJECT, delay=DELAY, spacing=SPACING,
                 accepts=known_push_service, post=_post, clock=time.time):
        self.store = Store(db, clock=clock)
        self.relay, self.registry = relay, registry
        self._key = key if key is not None else vapid_key(f'{db}.vapid-key')
        self.public_key = public_key_text(self._key)
        self.subject, self.delay, self.spacing = subject, delay, spacing
        self.accepts, self._post, self._clock = accepts, post, clock
        self._queue, self._order = [], itertools.count()
        self._wake = threading.Condition()
        self._stopped = False
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name='push', daemon=True)
        self._thread.start()
        return self

    def stop(self):
        with self._wake:
            self._stopped = True
            self._wake.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self.store.close()

    def subscribe(self, device, data):
        """Keep `device`'s subscription (the browser's PushSubscription.toJSON()), replacing an earlier one."""
        if not isinstance(data, dict):
            raise PushError('訂閱資料格式不對')
        endpoint = data.get('endpoint')
        keys = data.get('keys') if isinstance(data.get('keys'), dict) else {}
        if not isinstance(endpoint, str) or len(endpoint) > 2048 or not self.accepts(endpoint):
            raise PushError('這個推播服務不在平台接受的範圍內')
        p256dh, auth = unb64url(keys.get('p256dh')), unb64url(keys.get('auth'))
        if len(p256dh) != 65 or p256dh[0] != 4 or len(auth) != 16:
            raise PushError('訂閱資料的金鑰不對')
        self.store.subscribe(device.id, device.principal, endpoint, b64url(p256dh), b64url(auth))

    def notice(self, recipient, message_id, sender):
        """A message for `recipient` was accepted; remind their devices that have not got it after `delay`."""
        kind = self._kind(sender)
        if kind is None:
            return
        with self._wake:
            heapq.heappush(self._queue, (self._clock() + self.delay, next(self._order), recipient, message_id, kind))
            self._wake.notify()

    def _kind(self, sender):
        principal = self.registry.get(sender)
        if principal is None:
            return None
        if principal.hca or sender.startswith('hca-'):
            return 'hca'
        if principal.service or principal.external or sender.endswith('-compute'):
            return None
        return 'family'

    def _run(self):
        while True:
            with self._wake:
                while not self._stopped and (not self._queue or self._queue[0][0] > self._clock()):
                    self._wake.wait(None if not self._queue else max(0.05, self._queue[0][0] - self._clock()))
                if self._stopped:
                    return
            self.run_due()

    def run_due(self):
        """Send the reminders that are due now; the devices pushed to. The thread calls it; so can tests."""
        sent = []
        while True:
            with self._wake:
                if not self._queue or self._queue[0][0] > self._clock():
                    return sent
                _, _, recipient, message_id, kind = heapq.heappop(self._queue)
            try:
                sent += self.remind(recipient, message_id, kind)
            except Exception:
                log.exception('a reminder could not be sent')

    def remind(self, recipient, message_id, kind):
        """Push to each of `recipient`'s subscribed devices that still has to get `message_id`. Returns the
        device ids pushed to."""
        principal = self.registry.get(recipient)
        if principal is None or not self.store.setting(principal.customer):
            return []
        live = {device.id for device in self.registry.devices.list(recipient)}
        sent = []
        for row in self.store.of(recipient):
            if row['device'] not in live:
                self.store.unsubscribe(row['device'])     # removed, lost or signed out: its reminders end too
                continue
            now = self._clock()
            if row['last_push_at'] and now - row['last_push_at'] < self.spacing:
                continue
            if not self.relay.unseen_by(message_id, row['device']):
                continue
            if self.send(row, kind):
                sent.append(row['device'])
        return sent

    def send(self, row, kind):
        payload = json.dumps({'title': TITLE, 'body': TEXTS[kind], 'url': OPEN}, ensure_ascii=False).encode()
        body = encrypt(payload, unb64url(row['p256dh']), unb64url(row['auth']))
        headers = {'Authorization': vapid_authorization(row['endpoint'], self._key, subject=self.subject),
                   'Content-Encoding': 'aes128gcm', 'Content-Type': 'application/octet-stream',
                   'TTL': str(TTL), 'Urgency': 'normal'}
        status = self._post(row['endpoint'], body, headers)
        host = parse.urlsplit(row['endpoint']).hostname
        if status in (404, 410):
            self.store.unsubscribe(row['device'])
            log.info('push service %s says a subscription is gone; dropped it', host)
            return False
        if not 200 <= status < 300:
            log.warning('push service %s answered %s', host, status)
            return False
        self.store.pushed(row['device'], self._clock())
        return True
