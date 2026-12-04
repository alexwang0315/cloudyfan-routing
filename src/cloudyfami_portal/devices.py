"""Devices, invites and pairing (ADR 0045, first batch).

A client (a person or an agent) may sign in from several devices. Each device holds a token of its own,
so one can be removed without touching the others; all of a person's devices hold the same keys, so
the people they message see one public key and never have to check it again.

A new device gets its token one of two ways, neither of which puts anything in the page's address:

- An invite code from the operator's console: 8 characters, one use, 15 minutes (72 hours for a new
  member a family asked for). Redeeming it gives the device a token; the device then makes or receives
  the person's keys.
- Pairing with one of the person's own devices. The new device starts a pairing with a key made for this
  one pairing and gets a 6-digit code; the person's other device looks the pairing up by that code,
  checks that both screens show the same 4 digits (from that key), and approves it with a bundle: the
  person's private keys, sealed to that key (`pairing.seal_bundle`). The platform passes the bundle on
  and cannot open it. The new device collects its token and the bundle once, with a secret only it
  holds. A pairing lasts 10 minutes and is used once.

The platform keeps the sha256 of every token and of every invite code and pairing secret, never the
values themselves.
"""
import base64
import hashlib
import secrets
import sqlite3
from dataclasses import dataclass

TOKEN_PREFIX = 'cfp_'
INVITE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'   # no 0/O or 1/I
INVITE_LENGTH = 8
INVITE_SECONDS = 15 * 60
FAMILY_INVITE_SECONDS = 72 * 3600
PAIRING_SECONDS = 10 * 60
PAIRING_KEY_BYTES = 32
MAX_BUNDLE_BYTES = 4096
MAX_DEVICES = 5
MAX_LABEL = 40

_SCHEMA = ('''
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    label TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    how TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL,
    removed_at REAL
)
''', 'CREATE INDEX IF NOT EXISTS devices_principal ON devices (principal)', '''
CREATE TABLE IF NOT EXISTS invites (
    code_sha256 TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    device TEXT
)
''', '''
CREATE TABLE IF NOT EXISTS pairings (
    id TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    secret_sha256 TEXT NOT NULL,
    label TEXT NOT NULL,
    pairing_key BLOB NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    principal TEXT,
    bundle BLOB,
    approved_by TEXT,
    collected_at REAL
)
''')
LAST_SEEN_STEP = 60.0


class DeviceError(ValueError):
    """A request about devices, invites or pairing that cannot be done, in words a person can read."""


@dataclass(frozen=True)
class Device:
    id: str
    principal: str
    label: str
    how: str
    created_at: float
    last_seen: float | None
    removed_at: float | None

    def to_json(self):
        return {'id': self.id, 'label': self.label, 'how': self.how, 'created_at': self.created_at,
                'last_seen': self.last_seen, 'removed': self.removed_at is not None}


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def new_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def check_label(label):
    if not isinstance(label, str) or not label.strip():
        raise DeviceError('請替這台裝置取個名字，例如「爸爸的 iPhone」')
    label = label.strip()
    if len(label) > MAX_LABEL or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in label):
        raise DeviceError(f'裝置名字要在 {MAX_LABEL} 字以內，不能有控制字元')
    return label


def _device(row):
    return Device(row['id'], row['principal'], row['label'], row['how'], row['created_at'], row['last_seen'],
                  row['removed_at'])


def normalise_invite(code):
    if not isinstance(code, str):
        raise DeviceError('邀請碼不對')
    code = ''.join(code.split()).replace('-', '').upper()
    if len(code) != INVITE_LENGTH or any(ch not in INVITE_ALPHABET for ch in code):
        raise DeviceError('邀請碼不對，請再核對一次')
    return code


class Devices:
    """Device tokens, invites and pairings, in the registry's database. `clients` says whether a name is
    an enabled client (a principal devices may belong to)."""

    def __init__(self, db, lock, clock, clients):
        self._db, self._lock, self._clock, self._clients = db, lock, clock, clients
        with lock:
            for statement in _SCHEMA:
                db.execute(statement)

    # ----- devices

    def adopt(self, principal, token_sha256, *, label='原本的裝置', how='migrated'):
        """Make a token the principal already holds its first device, once: a new client's, or one from a
        database made before ADR 0045."""
        with self._lock:
            known = self._db.execute('SELECT 1 FROM devices WHERE principal = ?', (principal,)).fetchone()
            if known is None:
                self._db.execute('INSERT OR IGNORE INTO devices (id, principal, label, token_sha256, how, created_at)'
                                 ' VALUES (?, ?, ?, ?, ?, ?)',
                                 (secrets.token_hex(8), principal, label, token_sha256, how, self._clock()))

    def add(self, principal, label, how):
        """A new device for `principal`; returns (Device, token)."""
        label = check_label(label)
        if len(self.list(principal)) >= MAX_DEVICES:
            raise DeviceError(f'{principal} 已經有 {MAX_DEVICES} 台裝置，請先移除一台不用的')
        token = new_token()
        device_id = secrets.token_hex(8)
        with self._lock:
            self._db.execute('INSERT INTO devices (id, principal, label, token_sha256, how, created_at)'
                             ' VALUES (?, ?, ?, ?, ?, ?)', (device_id, principal, label, digest(token), how, self._clock()))
        return self.get(device_id), token

    def replace_all(self, principal, label, how):
        """Remove every device of `principal` and give it one new one: the operator's new token."""
        now = self._clock()
        with self._lock:
            self._db.execute('UPDATE devices SET removed_at = ? WHERE principal = ? AND removed_at IS NULL',
                             (now, principal))
        return self.add(principal, label, how)

    def by_token(self, token):
        """The device holding `token` and still in use, or None. Notes when it was last seen."""
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            row = self._db.execute('SELECT * FROM devices WHERE token_sha256 = ? AND removed_at IS NULL',
                                   (digest(token),)).fetchone()
            if row is None:
                return None
            now = self._clock()
            if row['last_seen'] is None or now - row['last_seen'] >= LAST_SEEN_STEP:
                self._db.execute('UPDATE devices SET last_seen = ? WHERE id = ?', (now, row['id']))
        return _device(row)

    def get(self, device_id):
        with self._lock:
            row = self._db.execute('SELECT * FROM devices WHERE id = ?', (device_id,)).fetchone()
        return _device(row) if row else None

    def list(self, principal):
        """The principal's devices in use, oldest first."""
        with self._lock:
            rows = self._db.execute('SELECT * FROM devices WHERE principal = ? AND removed_at IS NULL'
                                    ' ORDER BY created_at', (principal,)).fetchall()
        return [_device(row) for row in rows]

    def remove(self, principal, device_id):
        with self._lock:
            removed = self._db.execute('UPDATE devices SET removed_at = ? WHERE id = ? AND principal = ?'
                                       ' AND removed_at IS NULL', (self._clock(), device_id, principal)).rowcount
        if not removed:
            raise DeviceError('沒有這台裝置，或它已經移除了')

    def forget(self, principal):
        """Remove every device of a principal that is itself going away."""
        with self._lock:
            self._db.execute('UPDATE devices SET removed_at = ? WHERE principal = ? AND removed_at IS NULL',
                             (self._clock(), principal))

    # ----- invites

    def invite(self, principal, *, seconds=INVITE_SECONDS):
        """A one-use invite code for a new device of `principal`; returns (code, expires_at)."""
        if not self._clients(principal):
            raise DeviceError(f'{principal} 不是登記中、可用的客戶端')
        code = ''.join(secrets.choice(INVITE_ALPHABET) for _ in range(INVITE_LENGTH))
        now = self._clock()
        with self._lock:
            self._db.execute('INSERT INTO invites (code_sha256, principal, created_at, expires_at) VALUES (?, ?, ?, ?)',
                             (digest(code), principal, now, now + seconds))
        return code, now + seconds

    def redeem(self, code, label):
        """Use an invite: a new device for its principal. Returns (Device, token)."""
        code, label = normalise_invite(code), check_label(label)
        now = self._clock()
        with self._lock:
            row = self._db.execute('SELECT * FROM invites WHERE code_sha256 = ?', (digest(code),)).fetchone()
            if row is None or row['used_at'] is not None or row['expires_at'] < now:
                raise DeviceError('邀請碼不對、已經用過或已過期，請向 Cloudyfami 再要一組')
            claimed = self._db.execute('UPDATE invites SET used_at = ? WHERE code_sha256 = ? AND used_at IS NULL',
                                       (now, digest(code))).rowcount
        if not claimed:
            raise DeviceError('邀請碼不對、已經用過或已過期，請向 Cloudyfami 再要一組')
        if not self._clients(row['principal']):
            raise DeviceError('這組邀請碼的對象已經停用')
        device, token = self.add(row['principal'], label, 'invite')
        with self._lock:
            self._db.execute('UPDATE invites SET device = ? WHERE code_sha256 = ?', (device.id, digest(code)))
        return device, token

    # ----- pairing

    def start_pairing(self, label, pairing_key):
        """A new device asks to join someone's devices. Returns (pairing id, 6-digit code, secret, expiry)."""
        label = check_label(label)
        if not isinstance(pairing_key, bytes) or len(pairing_key) != PAIRING_KEY_BYTES:
            raise DeviceError(f'配對用的金鑰要是 {PAIRING_KEY_BYTES} 位元組')
        now = self._clock()
        pairing_id, secret = secrets.token_hex(8), secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute('DELETE FROM pairings WHERE expires_at < ?', (now - 3600,))
            live = {row['code'] for row in self._db.execute('SELECT code FROM pairings WHERE expires_at >= ?', (now,))}
            code = next(code for code in (f'{secrets.randbelow(10**6):06d}' for _ in range(100)) if code not in live)
            self._db.execute('INSERT INTO pairings (id, code, secret_sha256, label, pairing_key, created_at, expires_at)'
                             ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                             (pairing_id, code, digest(secret), label, pairing_key, now, now + PAIRING_SECONDS))
        return pairing_id, code, secret, now + PAIRING_SECONDS

    def _waiting(self, code):
        if not isinstance(code, str) or not code.isdigit() or len(code) != 6:
            raise DeviceError('配對碼是 6 位數字')
        with self._lock:
            row = self._db.execute('SELECT * FROM pairings WHERE code = ? AND expires_at >= ? AND principal IS NULL',
                                   (code, self._clock())).fetchone()
        if row is None:
            raise DeviceError('找不到這個配對碼，或它已經過期、已經用過；請在新裝置上重新開始')
        return row

    def pairing(self, code):
        """What the approving device shows: the new device's name and the key it will seal to."""
        row = self._waiting(code)
        return {'label': row['label'], 'pairing_key': base64.b64encode(row['pairing_key']).decode('ascii'),
                'expires_at': row['expires_at']}

    def approve(self, code, principal, bundle):
        """One of `principal`'s devices approves the pairing, handing over its keys sealed to the new device."""
        if not isinstance(bundle, bytes) or not 0 < len(bundle) <= MAX_BUNDLE_BYTES:
            raise DeviceError('交接的金鑰包不對')
        if len(self.list(principal)) >= MAX_DEVICES:
            raise DeviceError(f'已經有 {MAX_DEVICES} 台裝置，請先移除一台不用的')
        row = self._waiting(code)
        with self._lock:
            done = self._db.execute('UPDATE pairings SET principal = ?, bundle = ?, approved_by = ? WHERE id = ?'
                                    ' AND principal IS NULL', (principal, bundle, principal, row['id'])).rowcount
        if not done:
            raise DeviceError('這個配對碼已經用過了')
        return {'label': row['label']}

    def collect(self, pairing_id, secret):
        """The new device collects its token and the bundle, once. None while no device approved yet."""
        with self._lock:
            row = self._db.execute('SELECT * FROM pairings WHERE id = ?', (pairing_id,)).fetchone()
        if row is None or not isinstance(secret, str) or not secrets.compare_digest(row['secret_sha256'], digest(secret)):
            raise DeviceError('找不到這次配對')
        if row['collected_at'] is not None:
            raise DeviceError('這次配對已經完成，不能再領一次')
        if row['principal'] is None:
            if row['expires_at'] < self._clock():
                raise DeviceError('配對已經過期，請重新開始')
            return None
        with self._lock:
            claimed = self._db.execute('UPDATE pairings SET collected_at = ?, bundle = NULL WHERE id = ?'
                                       ' AND collected_at IS NULL', (self._clock(), pairing_id)).rowcount
        if not claimed:
            raise DeviceError('這次配對已經完成，不能再領一次')
        if not self._clients(row['principal']):
            raise DeviceError('核准的人已經停用')
        try:
            device, token = self.add(row['principal'], row['label'], 'paired')
        except sqlite3.IntegrityError as error:  # pragma: no cover - a token collision
            raise DeviceError('請重新開始配對') from error
        return {'name': row['principal'], 'token': token, 'device': device.to_json(),
                'bundle': base64.b64encode(bytes(row['bundle'])).decode('ascii')}
