"""Devices, invites and pairing (ADR 0045, first batch).

A client (a person or an agent) may sign in from several devices. Each device holds a token of its own,
so one can be removed without touching the others; all of a person's devices hold the same keys, so
the people they message see one public key and never have to check it again.

A new device gets its token one of two ways, neither of which puts anything in the page's address:

- An invite code from the operator's console: 8 characters, one use, 15 minutes (72 hours for a new
  member a family asked for). Redeeming it gives the device a token; the device then makes or receives
  the person's keys.
- Pairing with one of the person's own devices, which hands the keys over (see `pairing` for the
  steps). The new device names whom it is joining; only that person's devices may look the pairing up
  by its 6-digit code and approve it. The platform relays the keys, randoms and bundle and can open
  nothing; both screens show six digits a swapped key would change. The new device follows the
  pairing and collects its token with a secret only it holds. A pairing lasts 10 minutes and is used once.

The platform keeps the sha256 of every token and of every invite code and pairing secret, never the
values themselves.

A device lost or stolen (2026-12-09, the user's decision on ADR 0045): the person declares it from another
of their devices still signed in, never from the device itself, so a thief holding a signed-in phone
cannot get in first and lock its owner out. The declared device is signed out for good, and so is every
other device of theirs but the one declaring: the declaring device changes the person's keys next, and the
others get the new ones by pairing again, instead of putting the old key back on the platform. Invites
and pairings still open for the person end too, so nothing set up beforehand brings a device back.
"""
import base64
import hashlib
import secrets
import sqlite3
import unicodedata
from dataclasses import dataclass

TOKEN_PREFIX = 'cfp_'
INVITE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'   # no 0/O or 1/I
INVITE_LENGTH = 8
INVITE_SECONDS = 15 * 60
FAMILY_INVITE_SECONDS = 72 * 3600
PAIRING_SECONDS = 10 * 60
PAIRING_KEY_BYTES = 32
RANDOM_BYTES = 16
COMMITMENT_BYTES = 32
MAX_BUNDLE_BYTES = 256 * 1024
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
    principal TEXT NOT NULL,
    label TEXT NOT NULL,
    pairing_key BLOB NOT NULL,
    commitment BLOB NOT NULL,
    approver_key BLOB,
    approver_random BLOB,
    new_random BLOB,
    bundle BLOB,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    approved_at REAL,
    collected_at REAL
)
''')
LAST_SEEN_STEP = 60.0
# Characters that reorder text on screen, so a device name could show something else than it says.
_BIDI_CONTROLS = {'LRE', 'RLE', 'LRO', 'RLO', 'PDF', 'LRI', 'RLI', 'FSI', 'PDI'}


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
    lost_at: float | None = None

    def to_json(self):
        return {'id': self.id, 'label': self.label, 'how': self.how, 'created_at': self.created_at,
                'last_seen': self.last_seen, 'removed': self.removed_at is not None, 'lost': self.lost_at is not None}


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def new_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def check_label(label):
    if not isinstance(label, str) or not label.strip():
        raise DeviceError('請替這台裝置取個名字，例如「爸爸的 iPhone」')
    label = label.strip()
    if len(label) > MAX_LABEL or any(ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.bidirectional(ch) in _BIDI_CONTROLS
                                     for ch in label):
        raise DeviceError(f'裝置名字要在 {MAX_LABEL} 字以內，不能有控制字元')
    return label


def _device(row):
    return Device(row['id'], row['principal'], row['label'], row['how'], row['created_at'], row['last_seen'],
                  row['removed_at'], row['lost_at'])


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
            if 'lost_at' not in {row[1] for row in db.execute('PRAGMA table_info(devices)')}:
                try:
                    db.execute('ALTER TABLE devices ADD COLUMN lost_at REAL')
                except sqlite3.OperationalError as error:   # another process opening the same database added it
                    if 'duplicate column' not in str(error):
                        raise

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
        """A new device for `principal`; returns (Device, token). Counting and adding happen under one lock,
        so two devices joining at once cannot pass the limit together."""
        label = check_label(label)
        token, device_id = new_token(), secrets.token_hex(8)
        with self._lock:
            count = self._db.execute('SELECT COUNT(*) FROM devices WHERE principal = ? AND removed_at IS NULL',
                                     (principal,)).fetchone()[0]
            if count >= MAX_DEVICES:
                raise DeviceError(f'{principal} 已經有 {MAX_DEVICES} 台裝置，請先移除一台不用的')
            self._db.execute('INSERT INTO devices (id, principal, label, token_sha256, how, created_at)'
                             ' VALUES (?, ?, ?, ?, ?, ?)', (device_id, principal, label, digest(token), how, self._clock()))
        return self.get(device_id), token

    def _room(self, principal):
        if not self._clients(principal):
            raise DeviceError(f'{principal} 已經停用，不能再加裝置')
        if len(self.list(principal)) >= MAX_DEVICES:
            raise DeviceError(f'{principal} 已經有 {MAX_DEVICES} 台裝置，請先移除一台不用的')

    def replace_all(self, principal, label, how):
        """Remove every device of `principal` and give it one new one: the operator's new token."""
        self.forget(principal)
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

    def declare_lost(self, principal, device_id, by):
        """`principal` says their device `device_id` was lost or stolen, from `by`, another of their devices
        still signed in (see the module's docstring). Returns (the lost Device, the other Devices signed out)."""
        if by is None or by.principal != principal:
            raise DeviceError('要用你自己另一台登入中的裝置宣告')
        if device_id == by.id:
            raise DeviceError('不能宣告正在用的這台遺失；請用你另一台登入中的裝置')
        now = self._clock()
        with self._lock:
            self._db.execute('BEGIN IMMEDIATE')
            try:
                live = 'SELECT * FROM devices WHERE id = ? AND principal = ? AND removed_at IS NULL'
                if self._db.execute(live, (by.id, principal)).fetchone() is None:
                    raise DeviceError('這台裝置已經登出了，不能再宣告別台遺失')
                lost = self._db.execute(live, (device_id, principal)).fetchone()
                if lost is None:
                    raise DeviceError('沒有這台裝置，或它已經登出了')
                others = self._db.execute('SELECT * FROM devices WHERE principal = ? AND removed_at IS NULL'
                                          ' AND id NOT IN (?, ?)', (principal, device_id, by.id)).fetchall()
                self._db.execute('UPDATE devices SET removed_at = ?, lost_at = ? WHERE id = ?', (now, now, device_id))
                self._db.execute('UPDATE devices SET removed_at = ? WHERE principal = ? AND removed_at IS NULL'
                                 ' AND id != ?', (now, principal, by.id))
                self._db.execute('UPDATE invites SET used_at = ? WHERE principal = ? AND used_at IS NULL', (now, principal))
                self._db.execute('UPDATE pairings SET expires_at = ? WHERE principal = ? AND collected_at IS NULL'
                                 ' AND expires_at >= ?', (now - 1, principal, now))
                self._db.execute('COMMIT')
            except BaseException:
                self._db.execute('ROLLBACK')
                raise
        return self.get(device_id), [self.get(row['id']) for row in others]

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
        self._room(row['principal'])   # before using the invite up, so a full or disabled account keeps it
        with self._lock:
            claimed = self._db.execute('UPDATE invites SET used_at = ? WHERE code_sha256 = ? AND used_at IS NULL',
                                       (now, digest(code))).rowcount
        if not claimed:
            raise DeviceError('邀請碼不對、已經用過或已過期，請向 Cloudyfami 再要一組')
        try:
            device, token = self.add(row['principal'], label, 'invite')
        except DeviceError:   # filled up meanwhile: the invite stays usable
            with self._lock:
                self._db.execute('UPDATE invites SET used_at = NULL WHERE code_sha256 = ?', (digest(code),))
            raise
        with self._lock:
            self._db.execute('UPDATE invites SET device = ? WHERE code_sha256 = ?', (device.id, digest(code)))
        return device, token

    # ----- pairing (see `pairing` for the steps and the cryptography)

    def start_pairing(self, principal, label, pairing_key, commitment):
        """A new device asks to join `principal`'s devices. Returns (pairing id, 6-digit code, secret, expiry)."""
        label = check_label(label)
        if not isinstance(pairing_key, bytes) or len(pairing_key) != PAIRING_KEY_BYTES \
                or not isinstance(commitment, bytes) or len(commitment) != COMMITMENT_BYTES:
            raise DeviceError('配對資料不完整')
        # A name nobody has is accepted too, so this does not tell who is registered: no device can find
        # that pairing, and it expires.
        if not isinstance(principal, str) or not principal.strip() or len(principal) > 64:
            raise DeviceError('請輸入你在 Cloudyfami 的名稱（另一台「我的手機」頁寫著，不是家裡的叫法）')
        now = self._clock()
        pairing_id, secret = secrets.token_hex(8), secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute('DELETE FROM pairings WHERE expires_at < ?', (now - 3600,))
            for _ in range(20):
                code = f'{secrets.randbelow(10**6):06d}'
                if self._db.execute('SELECT 1 FROM pairings WHERE code = ? AND expires_at >= ?', (code, now)).fetchone() is None:
                    break
            else:
                raise DeviceError('現在配對的人太多，請過幾分鐘再試')
            self._db.execute('INSERT INTO pairings (id, code, secret_sha256, principal, label, pairing_key, commitment,'
                             ' created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             (pairing_id, code, digest(secret), principal, label, pairing_key, commitment, now,
                              now + PAIRING_SECONDS))
        return pairing_id, code, secret, now + PAIRING_SECONDS

    def _live(self, code, principal, aliases=()):
        """The pairing `principal` may act on, by its code. `aliases` are what `principal` is called at home
        (the title shown at the top of /home): a new device that typed one of those instead of the name is told
        so, since the person approving holds the code and the name typed is their own (2026-12-10: 「爸爸」 typed
        for 「家人」)."""
        if not isinstance(code, str) or not code.isdigit() or len(code) != 6:
            raise DeviceError('配對碼是 6 位數字')
        with self._lock:
            row = self._db.execute('SELECT * FROM pairings WHERE code = ? AND principal = ? AND expires_at >= ?'
                                   ' AND approved_at IS NULL', (code, principal, self._clock())).fetchone()
            typed = None if row is not None or not aliases else self._db.execute(
                'SELECT principal FROM pairings WHERE code = ? AND expires_at >= ? AND approved_at IS NULL'
                f' AND principal IN ({",".join("?" * len(aliases))})', (code, self._clock(), *aliases)).fetchone()
        if typed is not None:
            raise DeviceError(f'新裝置上填的名稱是「{typed["principal"]}」，那是家裡的叫法。請在新裝置按「回上一步」，'
                              f'名稱改填「{principal}」再按「開始」，然後把新的配對碼填在這裡。')
        if row is None:
            raise DeviceError(f'找不到這個配對碼，或它已經過期、已經用過。也請確認新裝置上填的名稱是「{principal}」'
                              f'（不是家裡的叫法），再在新裝置上重新開始')
        return row

    def pairing(self, code, principal, aliases=()):
        """What the approving device sees: the new device's name and key, and once both randoms are in, the
        new device's random so it can check the commitment and show the digits."""
        row = self._live(code, principal, tuple(alias for alias in aliases if alias and alias != principal))
        return {'label': row['label'], 'pairing_key': _b64(row['pairing_key']), 'commitment': _b64(row['commitment']),
                'approver_key': _b64(row['approver_key']), 'new_random': _b64(row['new_random']),
                'expires_at': row['expires_at']}

    def join(self, code, principal, approver_key, approver_random):
        """The approving device sends its key and random, once, before it learns the new device's random."""
        if not isinstance(approver_key, bytes) or len(approver_key) != PAIRING_KEY_BYTES \
                or not isinstance(approver_random, bytes) or len(approver_random) != RANDOM_BYTES:
            raise DeviceError('配對資料不完整')
        row = self._live(code, principal)
        with self._lock:
            done = self._db.execute('UPDATE pairings SET approver_key = ?, approver_random = ? WHERE id = ?'
                                    ' AND approver_key IS NULL', (approver_key, approver_random, row['id'])).rowcount
        if not done:
            raise DeviceError('這個配對已經有另一台裝置在處理了')

    def reveal(self, pairing_id, secret, new_random):
        """The new device reveals its random, once, after the approving device sent its own."""
        row = self._own(pairing_id, secret)
        if not isinstance(new_random, bytes) or len(new_random) != RANDOM_BYTES:
            raise DeviceError('配對資料不完整')
        if row['new_random'] is not None and bytes(row['new_random']) == new_random:
            return   # the same reveal again, after a lost answer
        with self._lock:
            done = self._db.execute('UPDATE pairings SET new_random = ? WHERE id = ? AND approver_key IS NOT NULL'
                                    ' AND new_random IS NULL', (new_random, row['id'])).rowcount
        if not done:
            raise DeviceError('現在還不能揭露，或已經揭露過了')

    def approve(self, code, principal, bundle):
        """The approving device hands over the person's keys sealed to the new device, after the person
        compared the digits."""
        if not isinstance(bundle, bytes) or not 0 < len(bundle) <= MAX_BUNDLE_BYTES:
            raise DeviceError('交接的金鑰包不對')
        row = self._live(code, principal)
        if row['new_random'] is None:
            raise DeviceError('新裝置還沒完成比對，請稍候')
        self._room(principal)
        with self._lock:
            done = self._db.execute('UPDATE pairings SET bundle = ?, approved_at = ? WHERE id = ? AND approved_at IS NULL',
                                    (bundle, self._clock(), row['id'])).rowcount
        if not done:
            raise DeviceError('這個配對碼已經用過了')
        return {'label': row['label']}

    def _own(self, pairing_id, secret):
        with self._lock:
            row = self._db.execute('SELECT * FROM pairings WHERE id = ?', (pairing_id,)).fetchone()
        if row is None or not isinstance(secret, str) or not secrets.compare_digest(row['secret_sha256'], digest(secret)):
            raise DeviceError('找不到這次配對')
        if row['collected_at'] is not None:
            raise DeviceError('這次配對已經完成，不能再領一次')
        if row['approved_at'] is None and row['expires_at'] < self._clock():
            raise DeviceError('配對已經過期，請重新開始')
        return row

    def follow(self, pairing_id, secret):
        """Where the new device's pairing stands. Once approved: its token and the bundle, once."""
        row = self._own(pairing_id, secret)
        if row['approved_at'] is None:
            return {'name': row['principal'], 'approver_key': _b64(row['approver_key']),
                    'approver_random': _b64(row['approver_random']), 'waiting': True}
        self._room(row['principal'])
        device, token = self.add(row['principal'], row['label'], 'paired')
        with self._lock:
            claimed = self._db.execute('UPDATE pairings SET collected_at = ?, bundle = NULL WHERE id = ?'
                                       ' AND collected_at IS NULL', (self._clock(), pairing_id)).rowcount
        if not claimed:   # another request collected it in between: the device just added is not theirs
            self.remove(row['principal'], device.id)
            raise DeviceError('這次配對已經完成，不能再領一次')
        return {'name': row['principal'], 'token': token, 'device': device.to_json(), 'bundle': _b64(row['bundle'])}


def _b64(value):
    return None if value is None else base64.b64encode(bytes(value)).decode('ascii')
