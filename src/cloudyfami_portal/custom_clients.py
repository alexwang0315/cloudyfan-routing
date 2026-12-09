"""Custom clients and the capabilities Cloudyfami approves for them (ADR 0047).

A family member registers a custom client of their own (a phone shortcut, a program they wrote) under
their name, with no wait: it gets its own token and, until Cloudyfami looks at it, only the
capabilities the catalogue turns on by default, the same as the official client. To get more it files
a declaration: the capabilities it wants and what for, whether data leaves the device and to where,
how it keeps its private key, and the hash of its program (the program itself may come along).

The operator decides each capability: approve, block (with a reason the family sees), or ask for more.
Each decision issues an approval: a record signed with the operator's signing key (ADR 0045) naming the
client, its owner, the version it covers, what is approved and what is blocked, and when it runs out.
A later approval replaces the earlier one, so blocking one capability after the fact, or taking them
all back, is one more approval. The household's HCA fetches the latest and checks the signature itself,
so a platform that was broken into cannot grant a client anything.

What a client may use (`allowed`): the default capabilities, plus the approved ones while the version
it says it runs is the approved one and the approval has not run out, minus anything blocked. Blocks
hold whatever version it runs. The version is the client's own word: nothing here can prove the
program running is the one that was looked at (ADR 0047, "做不到的事").

The platform sees only who sends to whom and what kind of message, so it enforces only that much
(`Registry.permission`): a custom client exchanges messages with its own household's HCA and no one
else, and a kind of message a capability covers (`kinds` in the catalogue: files) passes only when
that capability is allowed. Phase one open (ADR 0043) does not lift either: the research household
approves everything instead (ADR 0047, decision 12). Everything else is the HCA's to check, after it
decrypts.

The catalogue is data (`capabilities.json`), not code.

    approval statement = b'cloudyfami-approval/v1\\0' | the approval's fields, without `signature`, as JSON
                         with sorted keys, no spaces and UTF-8 kept as is
"""
import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .envelope import Kind

CATALOGUE = Path(__file__).with_name('capabilities.json')
APPROVAL = 'cloudyfami.custom-client.approval'
APPROVE, BLOCK, MORE = 'approve', 'block', 'more'
PENDING, DECIDED = 'pending', 'decided'
MAX_PER_OWNER = 5
MAX_TEXT = 300
MAX_PROGRAM_BYTES = 2 * 1024 * 1024
MAX_DAYS = 3650
VERSION = re.compile(r'[0-9a-f]{64}')
# Why a message was refused, for the client to tell its person (Verdict.reason; ADR 0047, "流程" 5).
NOT_HCA = 'custom_client_not_hca'
NOT_APPROVED = 'capability_not_approved'
BLOCKED = 'capability_blocked'

_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS custom_clients (
        name TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        running_version TEXT,
        created_at REAL NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS custom_submissions (
        id TEXT PRIMARY KEY,
        client TEXT NOT NULL,
        filed_by TEXT NOT NULL,
        version TEXT NOT NULL,
        declaration TEXT NOT NULL,
        program BLOB,
        status TEXT NOT NULL,
        decisions TEXT,
        decided_at REAL,
        created_at REAL NOT NULL
    )''',
    '''CREATE TABLE IF NOT EXISTS custom_approvals (
        serial INTEGER PRIMARY KEY AUTOINCREMENT,
        client TEXT NOT NULL,
        document TEXT NOT NULL,
        issued_at REAL NOT NULL
    )''',
)


class CustomClientError(ValueError):
    pass


@dataclass(frozen=True)
class Capability:
    code: str
    text: str
    risk: str
    default: bool
    kinds: frozenset = frozenset()   # message kinds the platform lets through only with this capability

    def to_json(self):
        return {'code': self.code, 'text': self.text, 'risk': self.risk, 'default': self.default,
                'kinds': sorted(kind.name for kind in self.kinds)}


def load_catalogue(path=CATALOGUE):
    """The capabilities, by code, in the file's order."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    catalogue = {}
    for item in data['capabilities']:
        capability = Capability(str(item['code']), str(item['text']), str(item['risk']), item['default'] is True,
                                frozenset(Kind[name] for name in item.get('kinds', ())))
        if capability.code in catalogue:
            raise ValueError(f'{capability.code} is in the catalogue twice')
        catalogue[capability.code] = capability
    return catalogue


def statement(approval):
    fields = {key: value for key, value in approval.items() if key != 'signature'}
    return b'cloudyfami-approval/v1\0' + json.dumps(fields, sort_keys=True, separators=(',', ':'),
                                                   ensure_ascii=False).encode('utf-8')


def verify(approval, operator_public):
    """Whether `approval` is one the operator signed. An HCA calls this with the operator key it trusts,
    never with one the platform hands it alongside the approval."""
    try:
        signature = base64.b64decode(approval['signature'], validate=True)
        Ed25519PublicKey.from_public_bytes(operator_public).verify(signature, statement(approval))
        return approval.get('type') == APPROVAL
    except (InvalidSignature, KeyError, TypeError, ValueError):
        return False


def allowed(catalogue, approval, running_version, now):
    """The capability codes a custom client may use now (see the module's docstring)."""
    defaults = {code for code, capability in catalogue.items() if capability.default}
    if approval is None:
        return defaults
    granted = set(approval['approved']) if (approval['version'] == running_version
                                            and now < approval['expires_at']) else set()
    return ((defaults | granted) - set(approval['blocked'])) & set(catalogue)


def _text(value, field, *, required=True, limit=MAX_TEXT):
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise CustomClientError(f'請填{field}')
        return None
    if not isinstance(value, str) or len(value.strip()) > limit or any(ord(ch) < 0x20 for ch in value.strip()):
        raise CustomClientError(f'{field}要在 {limit} 字以內，不能有控制字元')
    return value.strip()


def _version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise CustomClientError('版本識別要是程式的 SHA-256，64 個小寫十六進位字元')
    return value


class CustomClients:
    def __init__(self, db, lock, clock, catalogue=None):
        self._db, self._lock, self._clock = db, lock, clock
        self.catalogue = load_catalogue() if catalogue is None else catalogue
        with lock:
            for schema in _SCHEMA:
                db.execute(schema)

    # ----- registering and running

    def add(self, name, owner):
        with self._lock:
            self._db.execute('INSERT INTO custom_clients (name, owner, created_at) VALUES (?, ?, ?)',
                             (name, owner, self._clock()))

    def get(self, name):
        """(owner, running version) of the custom client called `name`, or None if it is not one."""
        with self._lock:
            row = self._db.execute('SELECT owner, running_version FROM custom_clients WHERE name = ?',
                                   (name,)).fetchone()
        return (row['owner'], row['running_version']) if row else None

    def of_owner(self, owner):
        with self._lock:
            rows = self._db.execute('SELECT name FROM custom_clients WHERE owner = ? ORDER BY created_at',
                                    (owner,)).fetchall()
        return [row['name'] for row in rows]

    def owners(self):
        """Every custom client's owner, by the client's name, oldest first."""
        with self._lock:
            return {row['name']: row['owner']
                    for row in self._db.execute('SELECT name, owner FROM custom_clients ORDER BY created_at')}

    def set_running(self, name, version):
        """What version the client says it runs now; approvals cover one version (ADR 0047, "流程" 6)."""
        with self._lock:
            self._db.execute('UPDATE custom_clients SET running_version = ? WHERE name = ?', (_version(version), name))

    # ----- declarations

    def file(self, client, filed_by, data):
        """A declaration for `client`: what it wants and why, where data goes, how it keeps its key, its
        version; the program itself optional, and then its hash must be the version."""
        if not isinstance(data, dict):
            raise CustomClientError('申報單要是 JSON 物件')
        wanted = data.get('capabilities')
        if not isinstance(wanted, list) or not wanted:
            raise CustomClientError('請列出要用的能力，每項寫代號與用途')
        asked = {}
        for item in wanted:
            code = item.get('code') if isinstance(item, dict) else None
            if code not in self.catalogue:
                raise CustomClientError(f'能力清單沒有「{code}」')
            if self.catalogue[code].default:
                continue   # every custom client has these already
            asked[code] = _text(item.get('purpose'), f'「{self.catalogue[code].text}」的用途')
        if not asked:
            raise CustomClientError('列的都是登記後就有的能力，不用送審')
        version = _version(data.get('version'))
        program = data.get('program')
        if program is not None:
            try:
                program = base64.b64decode(program, validate=True)
            except (TypeError, ValueError) as error:
                raise CustomClientError('程式本體要用 base64') from error
            if len(program) > MAX_PROGRAM_BYTES:
                raise CustomClientError(f'程式本體最多 {MAX_PROGRAM_BYTES // 1024 // 1024} MB')
            if hashlib.sha256(program).hexdigest() != version:
                raise CustomClientError('程式本體的 SHA-256 和版本識別不同')
        declaration = {'capabilities': asked,
                       'data_leaves': _text(data.get('data_leaves'), '資料會不會離開裝置、去哪裡'),
                       'key_custody': _text(data.get('key_custody'), '私鑰怎麼保管'),
                       'note': _text(data.get('note'), '備註', required=False)}
        submission_id = secrets.token_hex(8)
        with self._lock:
            if self._db.execute('SELECT 1 FROM custom_submissions WHERE client = ? AND status = ?',
                                (client, PENDING)).fetchone():
                raise CustomClientError(f'{client} 已經有一份申報單在等審核')
            self._db.execute(
                'INSERT INTO custom_submissions (id, client, filed_by, version, declaration, program, status,'
                ' created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (submission_id, client, filed_by, version, json.dumps(declaration, ensure_ascii=False), program,
                 PENDING, self._clock()))
        return self.submission(submission_id)

    def submission(self, submission_id, *, program=False):
        with self._lock:
            row = self._db.execute('SELECT * FROM custom_submissions WHERE id = ?', (submission_id,)).fetchone()
        return _submission(row, program) if row else None

    def submissions(self, client=None, *, status=None, limit=50):
        query, args = 'SELECT * FROM custom_submissions WHERE 1 = 1', []
        if client is not None:
            query, args = query + ' AND client = ?', [*args, client]
        if status is not None:
            query, args = query + ' AND status = ?', [*args, status]
        with self._lock:
            rows = self._db.execute(query + ' ORDER BY created_at DESC LIMIT ?', (*args, limit)).fetchall()
        return [_submission(row) for row in rows]

    # ----- the operator's decisions

    def decide(self, submission_id, decisions, signing_key, *, days, by):
        """Decide each capability a pending declaration asked for and issue the approval that follows.
        `decisions` maps each asked code to {'result': approve|block|more, 'reason': text}; a block or a
        request for more needs a reason, which the family sees. What earlier approvals blocked stays
        blocked unless this one approves it again."""
        submission = self.submission(submission_id)
        if submission is None or submission['status'] != PENDING:
            raise CustomClientError('這份申報單不存在，或已經審過了')
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_DAYS:
            raise CustomClientError(f'核可的天數要是 1～{MAX_DAYS} 的整數')
        asked = submission['declaration']['capabilities']
        if not isinstance(decisions, dict) or set(decisions) != set(asked):
            raise CustomClientError('申報單列的每一項能力都要給結果，不能多也不能少')
        decided = {}
        for code, decision in decisions.items():
            result = decision.get('result') if isinstance(decision, dict) else None
            if result not in (APPROVE, BLOCK, MORE):
                raise CustomClientError(f'「{code}」的結果要是 approve、block 或 more')
            reason = _text(decision.get('reason'), f'「{code}」的理由', required=result != APPROVE)
            decided[code] = {'result': result, 'reason': reason}
        client, now = submission['client'], self._clock()
        previous = self.approval(client)
        blocked = dict(previous['blocked']) if previous else {}
        for code, decision in decided.items():
            if decision['result'] == BLOCK:
                blocked[code] = decision['reason']
            elif decision['result'] == APPROVE:
                blocked.pop(code, None)
        approved = sorted(code for code, decision in decided.items() if decision['result'] == APPROVE)
        with self._lock:
            done = self._db.execute(
                'UPDATE custom_submissions SET status = ?, decisions = ?, decided_at = ? WHERE id = ? AND status = ?',
                (DECIDED, json.dumps(decided, ensure_ascii=False), now, submission_id, PENDING)).rowcount
        if not done:
            raise CustomClientError('這份申報單剛被審過了')
        return self._issue(client, submission['version'], approved, blocked, now, now + days * 86400,
                           signing_key, by, submission_id)

    def amend(self, client, signing_key, *, by, block=(), unblock=(), reason=None):
        """Change what a client may do after the fact (ADR 0047, "流程" 5): a new approval like the last
        one, with `block` taken away and `unblock` no longer blocked. Any capability may be blocked, a
        default one included; unblocking gives back only what the last approval approved or a default."""
        block, unblock = list(block), list(unblock)
        if not block and not unblock or any(code not in self.catalogue for code in block + unblock):
            raise CustomClientError('請列出要停用或恢復的能力代號')
        reason = _text(reason, '停用的理由', required=bool(block))
        previous, now = self.approval(client), self._clock()
        if previous is None:
            version, approved, blocked = self.get(client)[1] or '0' * 64, [], {}
            expires_at = now + MAX_DAYS * 86400
        else:
            version, approved = previous['version'], previous['approved']
            blocked, expires_at = dict(previous['blocked']), previous['expires_at']
        for code in unblock:
            blocked.pop(code, None)
        blocked.update((code, reason) for code in block)
        return self._issue(client, version, [code for code in approved if code not in block], blocked, now,
                           expires_at, signing_key, by, None)

    def _issue(self, client, version, approved, blocked, now, expires_at, signing_key, by, submission_id):
        owner = self.get(client)[0]
        with self._lock:
            serial = self._db.execute('SELECT COALESCE(MAX(serial), 0) + 1 FROM custom_approvals').fetchone()[0]
            approval = {'type': APPROVAL, 'serial': serial, 'client': client, 'owner': owner, 'version': version,
                        'approved': sorted(approved), 'blocked': blocked, 'issued_at': int(now),
                        'expires_at': int(expires_at), 'by': by, 'submission': submission_id}
            approval['signature'] = base64.b64encode(signing_key.sign(statement(approval))).decode('ascii')
            self._db.execute('INSERT INTO custom_approvals (serial, client, document, issued_at) VALUES (?, ?, ?, ?)',
                             (serial, client, json.dumps(approval, ensure_ascii=False), now))
        return approval

    def approval(self, client):
        """The latest approval for `client`, or None before the first."""
        with self._lock:
            row = self._db.execute('SELECT document FROM custom_approvals WHERE client = ? ORDER BY serial DESC'
                                   ' LIMIT 1', (client,)).fetchone()
        return json.loads(row['document']) if row else None

    def allowed(self, client):
        found = self.get(client)
        return allowed(self.catalogue, self.approval(client), found[1] if found else None, self._clock())

    def gate(self, client, kind):
        """None if `client` may send or receive a message of `kind`, else (reason, the capability)."""
        for code, capability in self.catalogue.items():
            if kind in capability.kinds and code not in self.allowed(client):
                approval = self.approval(client)
                return (BLOCKED if approval and code in approval['blocked'] else NOT_APPROVED), capability
        return None

    def describe(self, client):
        """What the client, its owner and its household's HCA see about it."""
        owner, running = self.get(client)
        return {'name': client, 'owner': owner, 'running_version': running, 'approval': self.approval(client),
                'allowed': sorted(self.allowed(client)),
                'submissions': self.submissions(client, limit=10)}


def _submission(row, program=False):
    item = {'id': row['id'], 'client': row['client'], 'filed_by': row['filed_by'], 'version': row['version'],
            'declaration': json.loads(row['declaration']), 'status': row['status'],
            'decisions': json.loads(row['decisions']) if row['decisions'] else None,
            'decided_at': row['decided_at'], 'created_at': row['created_at'],
            'program_bytes': len(row['program']) if row['program'] is not None else None}
    if program and row['program'] is not None:
        item['program'] = base64.b64encode(row['program']).decode('ascii')
    return item
