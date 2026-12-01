"""Who is calling the portal, what each caller may do (ADR 0039, decision 2, rule 1), and each
client's public key (#97).

Every caller is a principal: a client, a base, or an operator. Principals that connect directly hold
a token; the portal keeps only its sha256. A client homed at a base has no token of its own at the
cloud: its base acts for it.

The registry and the key directory live in the relay's database file, each in a table of its own.
The relay knows nothing about them.
"""
import base64
import hashlib
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum

from .envelope import check_name
from .sealing import KEY_BYTES, display_fingerprint

TOKEN_PREFIX = 'cfp_'

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS principals (
    name TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    home TEXT,
    token_sha256 TEXT UNIQUE,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    rotated_at REAL
)
'''
_KEYS_SCHEMA = '''
CREATE TABLE IF NOT EXISTS public_keys (
    name TEXT PRIMARY KEY,
    public_key BLOB NOT NULL,
    updated_at REAL NOT NULL
)
'''


class Role(Enum):
    CLIENT = 'client'
    BASE = 'base'
    OPERATOR = 'operator'


@dataclass(frozen=True)
class Principal:
    name: str
    role: Role
    home: str | None
    disabled: bool


class RegistryError(ValueError):
    pass


class NotAllowed(Exception):
    """An authenticated principal asked for something its role does not permit."""


def _digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _principal(row):
    return Principal(row['name'], Role(row['role']), row['home'], bool(row['disabled']))


class Registry:
    def __init__(self, path, *, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute(_SCHEMA)
        self.keys = KeyDirectory(self._db, self._lock, clock)

    def close(self):
        with self._lock:
            self._db.close()

    def add(self, name, role, home=None):
        """Register a principal. Returns its token, or None for a client its base acts for."""
        check_name('name', name)
        role = Role(role)
        if home is not None:
            check_name('home', home)
            if role is not Role.CLIENT:
                raise RegistryError('only a client can be homed at a base')
        token = None if home else TOKEN_PREFIX + secrets.token_urlsafe(32)
        try:
            with self._lock:
                self._db.execute(
                    'INSERT INTO principals (name, role, home, token_sha256, created_at) VALUES (?, ?, ?, ?, ?)',
                    (name, role.value, home, token and _digest(token), self._clock()))
        except sqlite3.IntegrityError as error:
            raise RegistryError(f'{name} is already registered') from error
        return token

    def rotate(self, name):
        """Replace the principal's token. Its name, and so its messages and history, stay the same."""
        principal = self._existing(name)
        if principal.home is not None:
            raise RegistryError(f'{name} is homed at {principal.home}, which acts for it; it has no token')
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        with self._lock:
            self._db.execute('UPDATE principals SET token_sha256 = ?, rotated_at = ? WHERE name = ?',
                             (_digest(token), self._clock(), name))
        return token

    def disable(self, name):
        self._set_disabled(name, True)

    def enable(self, name):
        self._set_disabled(name, False)

    def authenticate(self, token):
        """The enabled principal holding `token`, or None."""
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            row = self._db.execute('SELECT * FROM principals WHERE token_sha256 = ? AND disabled = 0',
                                   (_digest(token),)).fetchone()
        return _principal(row) if row else None

    def get(self, name):
        with self._lock:
            row = self._db.execute('SELECT * FROM principals WHERE name = ?', (name,)).fetchone()
        return _principal(row) if row else None

    def list(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM principals ORDER BY name').fetchall()
        return [_principal(row) for row in rows]

    def home_of(self, client):
        """The base acting for `client`. A disabled client has none, so its base is refused too."""
        principal = self.get(client)
        return principal.home if principal and not principal.disabled else None

    def check(self, principal, action, *, sender=None, recipient=None):
        """Raise NotAllowed unless `principal` may take `action` on a message between these parties."""
        if not RULES[action](principal, sender, recipient, self.home_of):
            raise NotAllowed(f'{principal.name} ({principal.role.value}) may not {action.value}')

    def _existing(self, name):
        principal = self.get(name)
        if principal is None:
            raise RegistryError(f'{name} is not registered')
        return principal

    def _set_disabled(self, name, disabled):
        self._existing(name)
        with self._lock:
            self._db.execute('UPDATE principals SET disabled = ? WHERE name = ?', (int(disabled), name))


@dataclass(frozen=True)
class PublishedKey:
    name: str
    public_key: bytes
    updated_at: float

    def to_json(self):
        return {'name': self.name, 'public_key': base64.b64encode(self.public_key).decode('ascii'),
                'fingerprint': display_fingerprint(self.public_key), 'updated_at': self.updated_at}


class KeyDirectory:
    """The public key each client published, so others can seal messages to it."""

    def __init__(self, db, lock, clock):
        self._db, self._lock, self._clock = db, lock, clock
        with lock:
            db.execute(_KEYS_SCHEMA)

    def put(self, name, public_key):
        check_name('name', name)
        if not isinstance(public_key, bytes) or len(public_key) != KEY_BYTES:
            raise RegistryError(f'a public key is {KEY_BYTES} raw bytes')
        with self._lock:
            self._db.execute(
                'INSERT INTO public_keys (name, public_key, updated_at) VALUES (?, ?, ?) ON CONFLICT (name)'
                ' DO UPDATE SET public_key = excluded.public_key, updated_at = excluded.updated_at'
                ' WHERE public_key != excluded.public_key', (name, public_key, self._clock()))
        return self.get(name)

    def get(self, name):
        with self._lock:
            row = self._db.execute('SELECT * FROM public_keys WHERE name = ?', (name,)).fetchone()
        return _published(row) if row else None

    def list(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM public_keys ORDER BY name').fetchall()
        return [_published(row) for row in rows]


def _published(row):
    return PublishedKey(row['name'], bytes(row['public_key']), row['updated_at'])


class Action(Enum):
    SUBMIT = 'submit'            # a message or a file transfer manifest
    COLLECT = 'collect'          # claim from an inbox, and acknowledge
    READ = 'read'                # message status, transfer record, download a chunk
    UPLOAD = 'upload'            # upload a chunk
    OPERATE = 'operate'          # the client list and the transmission log
    PUBLISH_KEY = 'publish_key'  # set a client's public key; `sender` names the client
    READ_KEY = 'read_key'        # look up one client's public key
    LIST_KEYS = 'list_keys'      # every public key, for a base to keep its copy of the directory


def acts_for(principal, client, home_of):
    """A client acts for itself; a base acts for the clients homed at it."""
    match principal.role:
        case Role.CLIENT:
            return principal.name == client
        case Role.BASE:
            return client is not None and home_of(client) == principal.name
    return False


def _submit(p, sender, recipient, home_of):
    return p.role is Role.BASE or (p.role is Role.CLIENT and sender == p.name)


def _collect(p, sender, recipient, home_of):
    return acts_for(p, recipient, home_of)


def _read(p, sender, recipient, home_of):
    return p.role is Role.OPERATOR or acts_for(p, sender, home_of) or acts_for(p, recipient, home_of)


def _upload(p, sender, recipient, home_of):
    return p.role is Role.BASE or acts_for(p, sender, home_of)


def _operate(p, sender, recipient, home_of):
    return p.role is Role.OPERATOR


def _publish_key(p, owner, recipient, home_of):
    return acts_for(p, owner, home_of)


def _read_key(p, sender, recipient, home_of):
    return True


def _list_keys(p, sender, recipient, home_of):
    return p.role in (Role.BASE, Role.OPERATOR)


# A base submits and uploads for any sender, because it relays messages from clients homed at other
# bases, so it can claim any sender. The recipient still refuses a message the named sender did not
# seal (#97).
RULES = {Action.SUBMIT: _submit, Action.COLLECT: _collect, Action.READ: _read, Action.UPLOAD: _upload,
         Action.OPERATE: _operate, Action.PUBLISH_KEY: _publish_key, Action.READ_KEY: _read_key,
         Action.LIST_KEYS: _list_keys}
