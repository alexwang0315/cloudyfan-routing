"""Who is calling the portal, what each caller may do (ADR 0039, decision 2, rule 1), each client's
public key (#97), and who may message whom (#98).

Every caller is a principal: a client, a base, or an operator. Principals that connect directly hold
a token; the portal keeps only its sha256. A client homed at a base has no token of its own at the
cloud: its base acts for it.

Every client belongs to one household (`customer`) and may be flagged external (an agent Cloudyfami
does not run), service (a platform service such as `mrc`) or hca (a household's HCA, which may not send
files and must label what it sends; #99), or research (the researcher's own, fully open among themselves
and cut off from everyone else; #104). Only the operator sets these: no request a client makes can.

A database belongs to one kind of instance, research or not (#104). The first client registered, or the
first `serve`, decides which, and it is written down: from then on a client of the other kind cannot be
registered or switched over, the other kind of `serve` refuses it, and a party of the other kind, say
one in a base's copy of a cloud of the other kind, may message no one here. Consents across households are kept here;
`permission.permitted` decides with them. A base also keeps a copy of the cloud's clients and consents,
so it can decide offline for clients homed elsewhere.

Phase one open (#129) is a setting written here too, so `serve`, the operator console and `admin`
all see the same one, and switching it takes effect without a restart. While it is on, `permission`
lets any two registered, enabled clients message each other, the research boundary included.

The registry and the key directory live in the relay's database file, each in a table of its own.
The relay knows nothing about them.
"""
import base64
import dataclasses
import hashlib
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum

from .bonds import Bonds
from .custom_clients import BLOCKED, NOT_HCA, CustomClientError, CustomClients
from .custom_clients import MAX_PER_OWNER as MAX_CUSTOM_PER_OWNER
from .devices import FAMILY_INVITE_SECONDS, Devices
from .envelope import check_name
from .member_requests import APPROVED, REJECTED, MemberRequests, RequestError
from .notices import DEVICE_LOST, Notices
from .permission import (
    DISABLED,
    EXTERNAL,
    RESEARCH_BOUNDARY,
    UNKNOWN,
    Party,
    Refused,
    Verdict,
    permitted,
    relation,
)
from .quota import DEFAULT_QUOTA, Quota
from .sealing import KEY_BYTES, display_fingerprint

FULL_NAME_MAX = 40   # characters of a person's own name (本名)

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
# Added by #98 and #99. Databases made before them get them in place.
_PRINCIPAL_COLUMNS = {'customer': 'TEXT', 'external': 'INTEGER NOT NULL DEFAULT 0',
                      'service': 'INTEGER NOT NULL DEFAULT 0', 'hca': 'INTEGER NOT NULL DEFAULT 0',
                      'research': 'INTEGER NOT NULL DEFAULT 0',
                      'quota_per_minute': 'INTEGER', 'quota_message_bytes': 'INTEGER', 'quota_spool_bytes': 'INTEGER',
                      # ADR 0045: the family a client belongs to, and what its family calls it.
                      'family': 'TEXT', 'title': 'TEXT',
                      # 2026-12-09: their own name, which each household's HCA matches its own ways of calling them to.
                      'full_name': 'TEXT'}
_FAMILIES_SCHEMA = 'CREATE TABLE IF NOT EXISTS families (name TEXT PRIMARY KEY, created_at REAL NOT NULL)'
_CLOUD_CLIENT_COLUMNS = {'hca': 'INTEGER NOT NULL DEFAULT 0', 'research': 'INTEGER NOT NULL DEFAULT 0',
                         'family': 'TEXT'}
_CONSENTS_SCHEMA = '''
CREATE TABLE IF NOT EXISTS consents (
    granter TEXT NOT NULL,
    peer TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (granter, peer)
)
'''
_CLOUD_COPY_SCHEMA = ('''
CREATE TABLE IF NOT EXISTS cloud_clients (
    name TEXT PRIMARY KEY,
    customer TEXT,
    external INTEGER NOT NULL,
    service INTEGER NOT NULL
)
''', '''
CREATE TABLE IF NOT EXISTS cloud_consents (
    granter TEXT NOT NULL,
    peer TEXT NOT NULL,
    PRIMARY KEY (granter, peer)
)
''')
_SETTINGS_SCHEMA = 'CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)'
_KEYS_SCHEMA = '''
CREATE TABLE IF NOT EXISTS public_keys (
    name TEXT PRIMARY KEY,
    public_key BLOB NOT NULL,
    updated_at REAL NOT NULL
)
'''
# ADR 0045: each person's signing key, and who vouched for which key.
_KEY_COLUMNS = {'sign_key': 'BLOB', 'previous_key': 'BLOB'}
_ENDORSEMENTS_SCHEMA = '''
CREATE TABLE IF NOT EXISTS endorsements (
    subject TEXT NOT NULL,
    box_key BLOB NOT NULL,
    kind TEXT NOT NULL,
    by TEXT NOT NULL,
    record TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (subject, box_key, kind, by)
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
    customer: str | None = None
    external: bool = False
    service: bool = False
    hca: bool = False
    research: bool = False
    family: str | None = None
    title: str | None = None
    full_name: str | None = None

    @property
    def party(self):
        return Party(self.name, self.customer, self.external, self.service, self.hca, self.research, self.family)


class RegistryError(ValueError):
    pass


class NotAllowed(Exception):
    """An authenticated principal asked for something its role does not permit."""


def _digest(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _principal(row):
    return Principal(row['name'], Role(row['role']), row['home'], bool(row['disabled']), row['customer'],
                     bool(row['external']), bool(row['service']), bool(row['hca']), bool(row['research']),
                     row['family'], row['title'], row['full_name'])


def _kind(research):
    return '研究實例' if research else '一般實例'


def _check_flags(role, external, service, hca, research=False):
    if (external or service or hca or research) and role is not Role.CLIENT:
        raise RegistryError('only a client can be external, a service, an HCA or in research mode')
    if external + service + hca + research > 1:
        raise RegistryError('a client is at most one of external, service, HCA and research')


def _add_columns(db, table, columns):
    present = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
    for column, declaration in columns.items():
        if column not in present:
            try:
                db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
            except sqlite3.OperationalError as error:
                # Another process opening the same old database added it first.
                if 'duplicate column' not in str(error):
                    raise


class Registry:
    def __init__(self, path, *, clock=time.time, at_base=False):
        """`at_base`: this registry is a base's. Besides its own clients it keeps the copy of the cloud's
        clients and consents that `replace_cloud_copy` writes, and decides with it for everyone else."""
        self._clock = clock
        self._lock = threading.Lock()
        self.at_base = at_base
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute(_SCHEMA)
        _add_columns(self._db, 'principals', _PRINCIPAL_COLUMNS)
        self._db.execute(_CONSENTS_SCHEMA)
        self._db.execute(_SETTINGS_SCHEMA)
        if at_base:
            for statement in _CLOUD_COPY_SCHEMA:
                self._db.execute(statement)
            _add_columns(self._db, 'cloud_clients', _CLOUD_CLIENT_COLUMNS)
        self.keys = KeyDirectory(self._db, self._lock, clock)
        self._db.execute(_FAMILIES_SCHEMA)
        _add_columns(self._db, 'families', {'host': 'TEXT'})   # 2026-12-09: who hears about lost devices
        self.devices = Devices(self._db, self._lock, clock, self._device_owner)
        self.notices = Notices(self._db, self._lock, clock)
        self.requests = MemberRequests(self._db, self._lock, clock)
        self.bonds = Bonds(self._db, self._lock, clock)
        self.custom = CustomClients(self._db, self._lock, clock)
        # Databases from before ADR 0045: each client's token becomes its first device, once.
        for row in self._db.execute("SELECT name, token_sha256 FROM principals WHERE role = 'client'"
                                    ' AND token_sha256 IS NOT NULL').fetchall():
            self.devices.adopt(row['name'], row['token_sha256'])

    def close(self):
        with self._lock:
            self._db.close()

    @property
    def research(self):
        """True for a research instance's database, False for a normal one, None if nothing decided it yet."""
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE key = 'research'").fetchone()
        return None if row is None else row['value'] == '1'

    @property
    def phase_one_open(self):
        """Whether every registered client may message every other (#129)."""
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE key = 'phase_one_open'").fetchone()
        return row is not None and row['value'] == '1'

    @property
    def operator_sign_key(self):
        """The operator's signing public key (ADR 0045), or None before the operator console made one."""
        with self._lock:
            row = self._db.execute("SELECT value FROM settings WHERE key = 'operator_sign_key'").fetchone()
        return bytes.fromhex(row['value']) if row else None

    def set_operator_sign_key(self, public_key):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('operator_sign_key', ?)",
                             (public_key.hex(),))

    def set_phase_one_open(self, on):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('phase_one_open', ?)",
                             (str(int(on)),))

    def claim_mode(self, research):
        """Make sure this database is for the given kind of instance, writing it down if nothing did yet."""
        kinds = {principal.research for principal in self.list() if principal.role is Role.CLIENT}
        if self.research not in (None, research) or kinds - {research}:
            raise RegistryError(f'這個資料庫是{_kind(not research)}的，不能放{_kind(research)}的客戶端，'
                                f'也不能當{_kind(research)}用；{_kind(research)}要用另一個資料庫')
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('research', ?)", (str(int(research)),))

    def add(self, name, role, home=None, *, customer=None, external=False, service=False, hca=False, research=False,
            token=True):
        """Register a principal. Returns its token, or None for a client its base acts for, or with
        `token=False`, a client whose first device comes by invite code (ADR 0045)."""
        check_name('name', name)
        role = Role(role)
        if home is not None:
            check_name('home', home)
            if role is not Role.CLIENT:
                raise RegistryError('only a client can be homed at a base')
        if customer is not None:
            check_name('customer', customer)
            if role is not Role.CLIENT:
                raise RegistryError('only a client belongs to a household')
        _check_flags(role, external, service, hca, research)
        if role is Role.CLIENT:
            self.claim_mode(research)
        token = None if home or not token else TOKEN_PREFIX + secrets.token_urlsafe(32)
        try:
            with self._lock:
                self._db.execute(
                    'INSERT INTO principals (name, role, home, token_sha256, created_at, customer, external, service,'
                    ' hca, research) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (name, role.value, home, token and _digest(token), self._clock(), customer, int(external),
                     int(service), int(hca), int(research)))
        except sqlite3.IntegrityError as error:
            raise RegistryError(f'{name} is already registered') from error
        if token and role is Role.CLIENT:
            self.devices.adopt(name, _digest(token), label='第一台裝置', how='operator')
        return token

    def set(self, name, *, customer=None, external=None, service=None, hca=None, research=None):
        """Change a client's household or flags. None leaves that one as it is."""
        principal = self._existing(name)
        if principal.role is not Role.CLIENT:
            raise RegistryError(f'{name} is a {principal.role.value}; only a client has a household and flags')
        if customer is not None:
            check_name('customer', customer)
        customer = principal.customer if customer is None else customer
        external = principal.external if external is None else external
        service = principal.service if service is None else service
        hca = principal.hca if hca is None else hca
        if research is not None and research != principal.research:
            self.claim_mode(research)
        research = principal.research if research is None else research
        _check_flags(principal.role, external, service, hca, research)
        with self._lock:
            self._db.execute('UPDATE principals SET customer = ?, external = ?, service = ?, hca = ?, research = ?'
                             ' WHERE name = ?', (customer, int(external), int(service), int(hca), int(research), name))
        return self.get(name)

    def rotate(self, name):
        """Replace the principal's token. Its name, and so its messages and history, stay the same."""
        principal = self._existing(name)
        if principal.home is not None:
            raise RegistryError(f'{name} is homed at {principal.home}, which acts for it; it has no token')
        if principal.role is Role.CLIENT:
            # A client's new token replaces every device it had: one new device, signed in with it.
            _, token = self.devices.replace_all(name, '營運端換發的登入碼', 'operator')
            with self._lock:
                self._db.execute('UPDATE principals SET token_sha256 = ?, rotated_at = ? WHERE name = ?',
                                 (_digest(token), self._clock(), name))
            return token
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
        found = self.authenticate_device(token)
        return found[0] if found else None

    def authenticate_device(self, token):
        """(principal, device) for `token`: a client signs in from one of its devices (ADR 0045); a base
        or an operator holds a token of its own and has no device (None). None if nothing matches."""
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            row = self._db.execute('SELECT * FROM principals WHERE token_sha256 = ? AND disabled = 0',
                                   (_digest(token),)).fetchone()
        if row is not None and row['role'] != Role.CLIENT.value:
            return _principal(row), None
        device = self.devices.by_token(token)
        if device is None:
            return None
        principal = self.get(device.principal)
        if principal is None or principal.disabled:
            return None
        return principal, device

    def _device_owner(self, name):
        principal = self.get(name)
        return principal is not None and principal.role is Role.CLIENT and principal.home is None \
            and not principal.disabled

    # ----- families (ADR 0045)

    def add_family(self, family):
        check_name('family', family)
        try:
            with self._lock:
                self._db.execute('INSERT INTO families (name, created_at) VALUES (?, ?)', (family, self._clock()))
        except sqlite3.IntegrityError as error:
            raise RegistryError(f'家族「{family}」已經有了') from error

    def families(self):
        with self._lock:
            return [row['name'] for row in self._db.execute('SELECT name FROM families ORDER BY name')]

    def hosts(self):
        """Each family's host, by family; None where the operator named none."""
        with self._lock:
            return {row['name']: row['host'] for row in self._db.execute('SELECT name, host FROM families ORDER BY name')}

    def host_of(self, family):
        return self.hosts().get(family) if family is not None else None

    def set_host(self, family, name):
        """Name the person who hosts `family` (2026-12-09): the one the platform tells when a member declares a
        device lost or stolen. A person in that family, not an HCA, an agent or a service; None names nobody."""
        if family not in self.families():
            raise RegistryError(f'沒有家族「{family}」')
        if name is not None:
            principal = self.get(name)
            if principal is None or principal.role is not Role.CLIENT or principal.family != family \
                    or principal.hca or principal.service or principal.external or name.startswith('hca-'):
                raise RegistryError(f'主持人要是家族「{family}」裡的人')
        with self._lock:
            self._db.execute('UPDATE families SET host = ? WHERE name = ?', (name, family))

    def set_full_name(self, name, full_name, *, by=None):
        """Write down a person's own name (本名, 2026-12-09), as the person or their family's host (`by`) gives it, or
        the operator (`by` None). What each household calls them stays with that household's HCA, never here.
        An empty name clears it."""
        target = self.get(name)
        if target is None or target.role is not Role.CLIENT or target.hca or target.service or target.external \
                or name.startswith('hca-'):
            raise RequestError('只有家族裡的人有本名')
        if by is not None and by.name != name and (target.family is None or self.host_of(target.family) != by.name):
            raise RequestError('本名只能由本人或家族主持人填寫')
        full_name = ' '.join(full_name.split()) if isinstance(full_name, str) else ''
        if len(full_name) > FULL_NAME_MAX:
            raise RequestError(f'本名最多 {FULL_NAME_MAX} 個字')
        with self._lock:
            self._db.execute('UPDATE principals SET full_name = ? WHERE name = ?', (full_name or None, name))
        return full_name or None

    def declare_lost(self, principal, device_id, by):
        """`principal` declares one of their devices lost or stolen from `by`, another of theirs (Devices.declare_lost),
        and the platform leaves its family's host a fixed sentence about it. Returns (lost device, devices signed
        out, the notice)."""
        lost, others = self.devices.declare_lost(principal.name, device_id, by)
        host = self.host_of(principal.family)
        text = (f'{principal.name} 宣告「{lost.label}」這台裝置遺失或被偷，那台已經登出；'
                f'{principal.name} 接著會換新的確認碼。')
        notice = self.notices.leave(host if host and host != principal.name else None, principal.family,
                                    DEVICE_LOST, text)
        return lost, others, notice

    def place(self, name, *, family=..., title=...):
        """Put a client in a family (None takes it out) and set what its family calls it."""
        principal = self._existing(name)
        if principal.role is not Role.CLIENT:
            raise RegistryError(f'{name} 不是客戶端，不屬於家族')
        if family is not ... and family is not None and family not in self.families():
            raise RegistryError(f'沒有家族「{family}」，請先建立')
        if principal.service and family not in (..., None):
            raise RegistryError(f'{name} 是平台服務，不屬於任何家族')
        if title is not ... and title is not None and (not isinstance(title, str) or len(title) > 20):
            raise RegistryError('稱呼要在 20 字以內')
        family = principal.family if family is ... else family
        title = principal.title if title is ... else (title.strip() or None if title else None)
        with self._lock:
            self._db.execute('UPDATE principals SET family = ?, title = ? WHERE name = ?', (family, title, name))
        return self.get(name)

    # ----- a family asks to add a member (ADR 0045)

    def ask_to_add(self, asker, name, title=None, household=None, note=None):
        """A family member asks to add a person to their family, living in one of their family's households.
        Only a person may ask: not an HCA, an agent or a service. Names an HCA would use are kept for HCAs."""
        if asker.family is None:
            raise RequestError('你還不屬於任何家族，不能提出加人申請')
        if asker.external or asker.service or asker.hca or asker.name.startswith('hca-'):
            raise RequestError('只有家族裡的人能提出加人申請')
        if isinstance(name, str) and (name.strip().startswith(('hca-', '@')) or self.get(name.strip()) is not None):
            raise RequestError(f'「{name.strip()}」這個名稱不能用或已經有人用了，請換一個')
        households = {principal.customer for principal in self.list()
                      if principal.family == asker.family and principal.customer}
        household = household.strip() if isinstance(household, str) and household.strip() else asker.customer
        if household not in households:
            raise RequestError(f'「{household}」不是你們家族的戶；新的戶請另外告知 Cloudyfami')
        return self.requests.file(asker.family, asker.name, name, title, household, note)

    def is_custom(self, name):
        return self.custom.get(name) is not None

    def register_custom(self, owner, name):
        """A family member registers a custom client of their own (ADR 0047): a client of its own, with its own
        token, in the owner's household and family, with the default capabilities until Cloudyfami approves
        more. Returns its token, shown once. Only a person may: not an HCA, an agent, a service, or another
        custom client."""
        if owner.role is not Role.CLIENT or owner.external or owner.service or owner.hca \
                or owner.name.startswith('hca-') or self.is_custom(owner.name):
            raise CustomClientError('只有家族裡的人能登記專屬客戶端')
        if owner.customer is None:
            raise CustomClientError('你還沒有分到戶，不能登記專屬客戶端')
        name = name.strip() if isinstance(name, str) else ''
        if not name or name.startswith(('hca-', '@')) or self.get(name) is not None:
            raise CustomClientError(f'「{name}」這個名稱不能用或已經有人用了，請換一個')
        if len(self.custom.of_owner(owner.name)) >= MAX_CUSTOM_PER_OWNER:
            raise CustomClientError(f'每個人最多登記 {MAX_CUSTOM_PER_OWNER} 個專屬客戶端')
        token = self.add(name, Role.CLIENT, customer=owner.customer, research=owner.research)
        if owner.family is not None:
            self.place(name, family=owner.family, title=None)
        self.custom.add(name, owner.name)
        return token

    def approve_request(self, request_id, decided_by):
        """Register the new member in the family, with no device yet, and make their first invite code."""
        request = self.requests.get(request_id)
        if request is None or request.status != 'pending':
            raise RequestError('這筆申請不存在，或已經處理過了')
        if request.family not in self.families():
            raise RequestError(f'家族「{request.family}」已經不在了')
        if self.get(request.name) is not None:
            raise RequestError(f'「{request.name}」這個名稱已經有人登記了，請退回這筆申請')
        self.add(request.name, Role.CLIENT, customer=request.household, token=False)
        self.place(request.name, family=request.family, title=request.title)
        code, expires_at = self.devices.invite(request.name, seconds=FAMILY_INVITE_SECONDS)
        self.requests.decide(request_id, APPROVED, decided_by, invite_code=code, invite_expires_at=expires_at)
        return request.name, code, expires_at

    def reject_request(self, request_id, decided_by, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise RequestError('退回要寫原因，申請的家人看得到')
        self.requests.decide(request_id, REJECTED, decided_by, reason=reason.strip())

    def roster(self, family):
        """Everyone in a family, as its members and agents see it."""
        if family is None:
            return []
        custom = self.custom.owners()
        return [{'name': principal.name, 'household': principal.customer, 'title': principal.title,
                 'full_name': principal.full_name,
                 'hca': principal.hca or principal.name == f'hca-{principal.customer}',
                 'external': principal.external, 'custom_of': custom.get(principal.name)}
                for principal in self.list()
                if principal.role is Role.CLIENT and principal.family == family and not principal.disabled]

    def relation(self, asker, name):
        """How the client called `name` stands to `asker` (ADR 0045), for an HCA taking a request relayed from
        another household (ADR 0049) or anyone else who needs to know who a sender is:

        - `self`, `household` (lives in the asker's household), `family`, `bonded` (in a family bonded with
          the asker's): `family`, `household`, `title` and `external` come too, as the roster shows them.
        - `other`: registered, in none of those. Only whether it is an HCA: where it lives is its family's.
        - `service`: a platform service such as MRC, in no family.
        - `unknown`: not a client here, or switched off. The two are not told apart.

        It says how they are related, not what an HCA may tell them: that is the household's own (ADR 0044)."""
        principal = self.get(name) if isinstance(name, str) else None
        if principal is None or principal.role is not Role.CLIENT or principal.disabled:
            return {'name': name, 'relation': 'unknown'}
        found = {'name': name, 'hca': principal.hca or name == f'hca-{principal.customer}'}
        if principal.service:
            return {**found, 'relation': 'service'}
        if principal.name == asker.name:
            relation = 'self'
        elif asker.customer is not None and principal.customer == asker.customer:
            relation = 'household'
        elif asker.family is not None and principal.family == asker.family:
            relation = 'family'
        elif asker.family is not None and principal.family in self.bonds.bonded(asker.family):
            relation = 'bonded'
        else:
            return {**found, 'relation': 'other'}
        return {**found, 'relation': relation, 'family': principal.family, 'household': principal.customer,
                'title': principal.title, 'external': principal.external}

    def bonded_rosters(self, family):
        """The families bonded with `family`, each with its members (ADR 0045)."""
        return [{'family': other, 'members': self.roster(other)} for other in sorted(self.bonds.bonded(family))]

    def me(self, principal, device):
        """What a signed-in device learns about itself: who, which family, its devices and its family."""
        return {'name': principal.name, 'family': principal.family, 'household': principal.customer,
                'title': principal.title, 'full_name': principal.full_name, 'host': self.host_of(principal.family),
                'device': device.id if device else None,
                'devices': [item.to_json() for item in self.devices.list(principal.name)],
                'members': self.roster(principal.family), 'bonded': self.bonded_rosters(principal.family)}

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

    def party(self, name):
        """The client called `name` as the permission rule sees it, or None if it is not known here.

        A base knows its own clients from its registry and everyone else from its copy of the cloud's.
        One of its own clients is an HCA if either says so: the flag is set on both sides by hand, and
        one forgotten side must not let an HCA send files or unlabelled messages."""
        principal = self.get(name)
        if principal is not None and principal.role is not Role.CLIENT:
            return None
        row = None
        if self.at_base:
            with self._lock:
                row = self._db.execute('SELECT * FROM cloud_clients WHERE name = ?', (name,)).fetchone()
        if principal is None:
            return _cloud_party(row) if row else None
        party = principal.party
        if party.family is None and row is not None and row['family']:
            party = dataclasses.replace(party, family=row['family'])   # a base learns it from the cloud's copy
        if party.family is not None:
            party = dataclasses.replace(party, bonded=frozenset(self.bonds.bonded(party.family)))
        return dataclasses.replace(party, hca=True) if row and row['hca'] and not party.hca else party

    def parties(self):
        """Every client known here, by name."""
        with self._lock:
            rows = self._db.execute('SELECT * FROM cloud_clients').fetchall() if self.at_base else []
        known = {row['name']: _cloud_party(row) for row in rows}
        known.update((principal.name, principal.party) for principal in self.list() if principal.role is Role.CLIENT)
        return known

    def consents(self):
        """Every (granter, peer) consent known here. Its own clients' come from this registry, the rest
        from the copy of the cloud's."""
        query = 'SELECT granter, peer FROM consents'
        if self.at_base:
            query += (" UNION SELECT granter, peer FROM cloud_consents WHERE granter NOT IN"
                      " (SELECT name FROM principals WHERE role = 'client')")
        with self._lock:
            return {(row['granter'], row['peer']) for row in self._db.execute(query)}

    def own_consents(self):
        """The consents this registry's own clients gave, the ones a base pushes to the cloud."""
        with self._lock:
            return {(row['granter'], row['peer']) for row in self._db.execute('SELECT granter, peer FROM consents')}

    def permission(self, sender, recipient, kind=None, *, phase_one_open=None):
        """The Verdict on `sender` messaging `recipient`, with a message of `kind` if given. With
        `phase_one_open=False`, what the phase two rules would say even while phase one is open, to record
        what they would refuse (ADR 0045)."""
        parties, mode = {}, self.research
        open_ = self.phase_one_open if phase_one_open is None else phase_one_open
        for name in (recipient, sender):
            parties[name] = self.party(name)
            if parties[name] is None:
                return Verdict(False, UNKNOWN, self._unknown(name))
            principal = self.get(name)
            if principal is not None and principal.disabled:
                return Verdict(False, DISABLED, f'{name} 已停用')
            if not open_ and mode is not None and parties[name].research != mode:
                return Verdict(False, RESEARCH_BOUNDARY, f'{name} 是{_kind(parties[name].research)}的客戶端，'
                                                         f'不屬於這個{_kind(mode)}')
        for name, other in ((sender, recipient), (recipient, sender)):
            refused = self._custom_rule(name, parties[other], kind)
            if refused is not None:
                return refused
        return permitted(parties[sender], parties[recipient], self.consents(), kind, phase_one_open=open_)

    def _custom_rule(self, name, other, kind):
        """What the platform can enforce on a custom client (ADR 0047), phase one open or not: it talks
        with its own household's HCA alone, and a kind of message a capability covers needs that capability."""
        if self.custom.get(name) is None:
            return None
        household = self.get(name).customer
        if other.customer != household or not (other.hca or other.name == f'hca-{household}'):
            return Verdict(False, NOT_HCA, f'{name} 是專屬客戶端，只能和自己那一戶的 HCA 往來')
        gated = self.custom.gate(name, kind) if kind is not None else None
        if gated is None:
            return None
        reason, capability = gated
        return Verdict(False, reason, f'{name} 的「{capability.text}」' + ('已被停用' if reason == BLOCKED else '還沒核可'))

    def contacts(self, client):
        """Whom `client` may message and why, and the consents waiting on one side."""
        me = self._party(client)
        consents, open_ = self.consents(), self.phase_one_open
        listing = {'client': client, 'household': me.customer, 'contacts': [], 'asked_me': [], 'i_asked': []}
        if open_:
            listing['phase_one_open'] = True
        disabled = {principal.name for principal in self.list() if principal.disabled}
        for name, peer in sorted(self.parties().items()):
            if name == client or (open_ and name in disabled):
                continue
            match relation(me, peer, consents, phase_one_open=open_):
                case None:
                    pass
                case 'asked_me' | 'i_asked' as pending:
                    listing[pending].append(name)
                case reason:
                    listing['contacts'].append({'name': name, 'reason': reason})
        return listing

    def consent(self, client, peer):
        """Record `client`'s consent to message `peer`. Returns how the two stand now."""
        me, them = self._pair(client, peer)
        verdict = permitted(me, them, set())
        if verdict.reason in (EXTERNAL, RESEARCH_BOUNDARY):
            raise Refused(verdict)
        with self._lock:
            self._db.execute('INSERT OR IGNORE INTO consents (granter, peer, created_at) VALUES (?, ?, ?)',
                             (client, peer, self._clock()))
        return relation(me, them, self.consents(), phase_one_open=self.phase_one_open)

    def withdraw(self, client, peer):
        """Withdraw `client`'s consent to message `peer`. Returns how the two stand now."""
        me, them = self._pair(client, peer)
        with self._lock:
            self._db.execute('DELETE FROM consents WHERE granter = ? AND peer = ?', (client, peer))
        return relation(me, them, self.consents(), phase_one_open=self.phase_one_open)

    def quota(self, name):
        """The limits for messages sent as `name` (#105): its own where the operator set them, the
        defaults otherwise, and for clients not registered here."""
        with self._lock:
            row = self._db.execute('SELECT quota_per_minute, quota_message_bytes, quota_spool_bytes FROM principals'
                                   ' WHERE name = ?', (name,)).fetchone()
        if row is None:
            return DEFAULT_QUOTA
        return Quota(row['quota_per_minute'] or DEFAULT_QUOTA.per_minute,
                     row['quota_message_bytes'] or DEFAULT_QUOTA.max_message_bytes,
                     row['quota_spool_bytes'] or DEFAULT_QUOTA.spool_bytes)

    def set_quota(self, name, *, per_minute=None, max_message_bytes=None, spool_bytes=None, reset=False):
        """Change a client's limits. None leaves that one as it is; `reset` goes back to the defaults."""
        principal = self._existing(name)
        if principal.role is not Role.CLIENT:
            raise RegistryError(f'{name} is a {principal.role.value}; only a client has limits')
        values = (per_minute, max_message_bytes, spool_bytes)
        if any(value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1)
               for value in values):
            raise RegistryError('a limit is a whole number of at least 1')
        with self._lock:
            if reset:
                self._db.execute('UPDATE principals SET quota_per_minute = NULL, quota_message_bytes = NULL,'
                                 ' quota_spool_bytes = NULL WHERE name = ?', (name,))
            self._db.execute('UPDATE principals SET quota_per_minute = COALESCE(?, quota_per_minute),'
                             ' quota_message_bytes = COALESCE(?, quota_message_bytes),'
                             ' quota_spool_bytes = COALESCE(?, quota_spool_bytes) WHERE name = ?', (*values, name))
        return self.quota(name)

    def directory(self):
        """This registry's clients and consents, for a base to keep its copy of the cloud's."""
        return {'clients': [{**principal.party.to_json(), 'home': principal.home} for principal in self.list()
                            if principal.role is Role.CLIENT],
                'consents': [{'granter': granter, 'peer': peer} for granter, peer in sorted(self.own_consents())]}

    def replace_cloud_copy(self, parties, consents):
        """Replace a base's copy of the cloud's clients (Parties) and consents ((granter, peer) pairs)."""
        if not self.at_base:
            raise RegistryError('only a base keeps a copy of the cloud\'s directory')
        with self._lock:
            self._db.execute('BEGIN IMMEDIATE')
            try:
                self._db.execute('DELETE FROM cloud_clients')
                self._db.execute('DELETE FROM cloud_consents')
                self._db.executemany('INSERT INTO cloud_clients (name, customer, external, service, hca, research,'
                                     ' family) VALUES (?, ?, ?, ?, ?, ?, ?)',
                                     [(p.name, p.customer, int(p.external), int(p.service), int(p.hca),
                                       int(p.research), p.family) for p in parties])
                self._db.executemany('INSERT INTO cloud_consents (granter, peer) VALUES (?, ?)', sorted(consents))
            except BaseException:
                self._db.execute('ROLLBACK')
                raise
            self._db.execute('COMMIT')

    def _unknown(self, name):
        if self.at_base:
            return f'{name} 不在這個基地的名冊上；基地的名冊副本可能還沒從雲端同步過來'
        return f'{name} 沒有登記在平台上'

    def _party(self, name):
        party = self.party(name)
        if party is None:
            raise RegistryError(self._unknown(name))
        return party

    def _pair(self, client, peer):
        if client == peer:
            raise RegistryError('a client always reaches itself; it needs no consent')
        return self._party(client), self._party(peer)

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
    sign_key: bytes | None = None
    previous_key: bytes | None = None

    def to_json(self):
        return {'name': self.name, 'public_key': base64.b64encode(self.public_key).decode('ascii'),
                'fingerprint': display_fingerprint(self.public_key), 'updated_at': self.updated_at,
                'sign_key': base64.b64encode(self.sign_key).decode('ascii') if self.sign_key else None}


class KeyDirectory:
    """The public key each client published, so others can seal messages to it."""

    def __init__(self, db, lock, clock):
        self._db, self._lock, self._clock = db, lock, clock
        with lock:
            db.execute(_KEYS_SCHEMA)
            _add_columns(db, 'public_keys', _KEY_COLUMNS)
            db.execute(_ENDORSEMENTS_SCHEMA)

    def put(self, name, public_key, sign_key=None):
        """Publish a client's key, and its signing key when given (a client from before ADR 0045 has none)."""
        check_name('name', name)
        if not isinstance(public_key, bytes) or len(public_key) != KEY_BYTES:
            raise RegistryError(f'a public key is {KEY_BYTES} raw bytes')
        if sign_key is not None and (not isinstance(sign_key, bytes) or len(sign_key) != KEY_BYTES):
            raise RegistryError(f'a signing key is {KEY_BYTES} raw bytes')
        with self._lock:
            now = self._clock()
            self._db.execute(
                'INSERT INTO public_keys (name, public_key, updated_at) VALUES (?, ?, ?) ON CONFLICT (name)'
                ' DO UPDATE SET previous_key = public_key, public_key = excluded.public_key,'
                ' updated_at = excluded.updated_at WHERE public_key != excluded.public_key',
                (name, public_key, now))
            if sign_key is not None:
                # The first signing key published with an encryption key stays: a person's devices from before
                # signing keys each make one, and the last to publish must not keep replacing the others'
                # (ADR 0045). A new encryption key may come with a new signing key.
                self._db.execute('UPDATE public_keys SET sign_key = ? WHERE name = ? AND (sign_key IS NULL OR'
                                 ' updated_at = ?)', (sign_key, name, now))
        return self.get(name)

    def endorse(self, endorsement):
        """Keep an endorsement (see `endorsement`); the same one again replaces it."""
        with self._lock:
            self._db.execute(
                'INSERT OR REPLACE INTO endorsements (subject, box_key, kind, by, record, created_at)'
                ' VALUES (?, ?, ?, ?, ?, ?)', (endorsement.subject, endorsement.box_key, endorsement.kind,
                                               endorsement.by, json.dumps(endorsement.to_json()), self._clock()))

    def endorsements(self, subject, box_key):
        with self._lock:
            rows = self._db.execute('SELECT record FROM endorsements WHERE subject = ? AND box_key = ?'
                                    ' ORDER BY created_at', (subject, box_key)).fetchall()
        return [json.loads(row['record']) for row in rows]

    def get(self, name):
        with self._lock:
            row = self._db.execute('SELECT * FROM public_keys WHERE name = ?', (name,)).fetchone()
        return _published(row) if row else None

    def list(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM public_keys ORDER BY name').fetchall()
        return [_published(row) for row in rows]


def _cloud_party(row):
    return Party(row['name'], row['customer'], bool(row['external']), bool(row['service']), bool(row['hca']),
                 bool(row['research']), row['family'])


def _published(row):
    return PublishedKey(row['name'], bytes(row['public_key']), row['updated_at'],
                        bytes(row['sign_key']) if row['sign_key'] else None,
                        bytes(row['previous_key']) if row['previous_key'] else None)


class Action(Enum):
    SUBMIT = 'submit'            # a message or a file transfer manifest
    COLLECT = 'collect'          # claim from an inbox, and acknowledge
    READ = 'read'                # message status, transfer record, download a chunk
    UPLOAD = 'upload'            # upload a chunk
    OPERATE = 'operate'          # the client list and the transmission log
    PUBLISH_KEY = 'publish_key'  # set a client's public key; `sender` names the client
    READ_KEY = 'read_key'        # look up one client's public key
    LIST_KEYS = 'list_keys'      # every public key, for a base to keep its copy of the directory
    RELAY_RECEIPT = 'relay_receipt'  # submit a RECEIPT, which only relays and gateways make
    CONTACTS = 'contacts'        # list a client's contacts, give or withdraw its consents; `sender` names it
    DIRECTORY = 'directory'      # every client and consent, for a base to keep its copy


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


def _bases_and_operators(p, sender, recipient, home_of):
    return p.role in (Role.BASE, Role.OPERATOR)


def _relay_receipt(p, sender, recipient, home_of):
    return p.role is Role.BASE


def _contacts(p, client, recipient, home_of):
    return acts_for(p, client, home_of)


# A base submits and uploads for any sender, because it relays messages from clients homed at other
# bases, so it can claim any sender. The recipient still refuses a message the named sender did not
# seal (#97).
RULES = {Action.SUBMIT: _submit, Action.COLLECT: _collect, Action.READ: _read, Action.UPLOAD: _upload,
         Action.OPERATE: _operate, Action.PUBLISH_KEY: _publish_key, Action.READ_KEY: _read_key,
         Action.LIST_KEYS: _bases_and_operators, Action.RELAY_RECEIPT: _relay_receipt, Action.CONTACTS: _contacts,
         Action.DIRECTORY: _bases_and_operators}
