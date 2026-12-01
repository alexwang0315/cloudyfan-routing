"""The household permission gate (#100, ADR 0039 decision 2, rules 2, 4, 6, 7 and 10).

It runs in the home, next to HCA, and does not depend on the platform. HCA never hands the portal a
message itself: it hands the gate an `Intent` ("I want to send this, to them, of this category, for
this purpose, about these members"), and the gate sends it only if a sharing grant covers it. Every
decision, allowed or not, goes into the audit log.

The category of an intent comes from the deterministic code that produced the data (a summary
generator, the device monitor), never from model output: the model may only propose sending.

A sharing grant names one recipient, one data category, one purpose and an expiry. It is made only
with the consent, given then, of every recorded member it covers. Data that cannot be attributed to
anyone covers every recorded member of the household. A member who cannot consent (for example an
elder with cognitive decline; who consents for them is undecided) can be covered by no grant, so data
about them, and data that cannot be attributed, is never shared.

Messages coming in are only data. A handler of incoming messages gets an `Inbound`, which can store a
message apart from the household's own records, ask the owner a question, answer through the gate,
and honour a recall. It has nothing that operates a device, cancels or triggers a notification,
changes the living baseline or widens a grant, so no message can make HCA do those things.

Revoking a grant stops it at once. If the recipient is another household's HCA, the gate asks it to
delete what it stored from this household in that category and report back; any other recipient
cannot be made to delete anything, and the audit log says so.
"""
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum

from .envelope import Category, EnvelopeError, Label, Provenance, Source, check_name
from .http_link import PortalError
from .keys import UnknownPeer

RECALL_REQUEST = 'cloudyfami.recall.request'
RECALL_REPORT = 'cloudyfami.recall.report'

_SCHEMA = ('''
CREATE TABLE IF NOT EXISTS members (
    name TEXT PRIMARY KEY,
    may_consent INTEGER NOT NULL
)
''', '''
CREATE TABLE IF NOT EXISTS grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL,
    category TEXT NOT NULL,
    purpose TEXT NOT NULL,
    subjects TEXT NOT NULL,
    consented_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at REAL,
    recall TEXT
)
''', '''
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    event TEXT NOT NULL,
    recipient TEXT,
    category TEXT,
    purpose TEXT,
    about TEXT,
    reason TEXT,
    grant_id INTEGER,
    message_id TEXT,
    detail TEXT
)
''', '''
CREATE TABLE IF NOT EXISTS foreign_messages (
    id TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    received_at REAL NOT NULL,
    category TEXT,
    source TEXT,
    body BLOB NOT NULL
)
''', '''
CREATE TABLE IF NOT EXISTS owner_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    asked_at REAL NOT NULL,
    sender TEXT NOT NULL,
    text TEXT NOT NULL
)
''')


class GateError(ValueError):
    """A grant or member that cannot be recorded as asked."""


class Refusal(Enum):
    NO_GRANT = 'no_grant'
    CATEGORY = 'category_not_granted'
    PURPOSE = 'purpose_not_granted'
    REVOKED = 'revoked'
    EXPIRED = 'expired'
    CONSENT = 'not_everyone_consented'


REFUSAL_TEXT = {
    Refusal.NO_GRANT: '沒有給這個收件者的分享授權',
    Refusal.CATEGORY: '給這個收件者的授權不含這個資料類別',
    Refusal.PURPOSE: '給這個收件者的授權不是這個用途',
    Refusal.REVOKED: '符合的授權已經撤銷',
    Refusal.EXPIRED: '符合的授權已經過期',
    Refusal.CONSENT: '這則資料涉及的成員沒有全部同意（無法歸屬到人的，算涉及全戶）',
}


@dataclass(frozen=True)
class Intent:
    """What HCA wants to send. `about` is the set of recorded members the data concerns: an empty set
    for data about no one (a device's state), None when it cannot be attributed (all members)."""
    recipient: str
    category: Category
    purpose: str
    about: frozenset | None
    body: bytes
    source: Source

    def __post_init__(self):
        check_name('recipient', self.recipient)
        if not isinstance(self.category, Category) or not isinstance(self.source, Source):
            raise GateError('an intent needs a Category and a Source')
        if not isinstance(self.purpose, str) or not self.purpose.strip():
            raise GateError('an intent needs a purpose')
        if isinstance(self.body, str):
            object.__setattr__(self, 'body', self.body.encode('utf-8'))
        if self.about is not None:
            object.__setattr__(self, 'about', frozenset(self.about))


@dataclass(frozen=True)
class Grant:
    id: int
    recipient: str
    category: Category
    purpose: str
    subjects: frozenset
    consented_by: frozenset
    created_at: float
    expires_at: float
    revoked_at: float | None
    recall: str | None

    def to_json(self):
        return {'id': self.id, 'recipient': self.recipient, 'category': self.category.name.lower(),
                'purpose': self.purpose, 'subjects': sorted(self.subjects), 'consented_by': sorted(self.consented_by),
                'created_at': self.created_at, 'expires_at': self.expires_at, 'revoked_at': self.revoked_at,
                'recall': self.recall}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: Refusal | None
    grant_id: int | None

    @property
    def explanation(self):
        return '放行' if self.allowed else REFUSAL_TEXT[self.reason]


def decide(intent, grants, members, now):
    """The gate's whole rule, pure. `grants` are every grant on record, `members` maps each recorded
    member to whether they may consent. The refusal names the first condition no grant meets."""
    about = frozenset(members) if intent.about is None else intent.about
    stages = (
        (Refusal.NO_GRANT, lambda g: g.recipient == intent.recipient),
        (Refusal.CATEGORY, lambda g: g.category is intent.category),
        (Refusal.PURPOSE, lambda g: g.purpose == intent.purpose),
        (Refusal.REVOKED, lambda g: g.revoked_at is None),
        (Refusal.EXPIRED, lambda g: now < g.expires_at),
        (Refusal.CONSENT, lambda g: about <= g.subjects and all(members.get(m) for m in g.subjects)),
    )
    candidates = list(grants)
    for refusal, holds in stages:
        candidates = [grant for grant in candidates if holds(grant)]
        if not candidates:
            return Decision(False, refusal, None)
    return Decision(True, None, candidates[0].id)


class HomeGate:
    def __init__(self, path, *, version, clock=time.time):
        """`version` names what produces the data (HCA's version); it goes into every provenance."""
        self.version = version
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        for statement in _SCHEMA:
            self._db.execute(statement)

    def close(self):
        with self._lock:
            self._db.close()

    # ---- members and grants: what the owner does ----

    def set_member(self, name, *, may_consent=True):
        """Record a household member, or change whether they may consent."""
        check_name('member', name)
        with self._lock:
            self._db.execute('INSERT INTO members (name, may_consent) VALUES (?, ?) ON CONFLICT (name)'
                             ' DO UPDATE SET may_consent = excluded.may_consent', (name, int(may_consent)))

    def members(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM members ORDER BY name').fetchall()
        return {row['name']: bool(row['may_consent']) for row in rows}

    def grant(self, recipient, category, purpose, expires_at, *, subjects, consented_by):
        """Record a sharing grant the owner just consented to. Every member it covers must be recorded,
        able to consent, and among those who consented now."""
        check_name('recipient', recipient)
        if not isinstance(category, Category):
            raise GateError('a grant needs a Category')
        if not isinstance(purpose, str) or not purpose.strip():
            raise GateError('a grant needs a purpose')
        subjects, consented_by = frozenset(subjects), frozenset(consented_by)
        members, now = self.members(), self._clock()
        if not consented_by:
            raise GateError('someone in the household has to consent to a grant')
        if unknown := sorted((subjects | consented_by) - set(members)):
            raise GateError(f'{"、".join(unknown)} 不是已記錄的成員')
        if unable := sorted(name for name in subjects | consented_by if not members[name]):
            raise GateError(f'{"、".join(unable)} 目前不能自己同意；代為同意的規則還沒訂，所以不能建立涉及他的授權')
        if missing := sorted(subjects - consented_by):
            raise GateError(f'授權涉及 {"、".join(missing)}，要他本人也同意')
        if not expires_at > now:
            raise GateError('a grant must expire later than now')
        with self._lock:
            cursor = self._db.execute(
                'INSERT INTO grants (recipient, category, purpose, subjects, consented_by, created_at, expires_at)'
                ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                (recipient, category.name.lower(), purpose, json.dumps(sorted(subjects), ensure_ascii=False),
                 json.dumps(sorted(consented_by), ensure_ascii=False), now, float(expires_at)))
        made = self.get_grant(cursor.lastrowid)
        self._audit('granted', recipient=recipient, category=category, purpose=purpose, grant_id=made.id,
                    detail=f'consented by {"、".join(sorted(consented_by))}')
        return made

    def revoke(self, grant_id):
        """Stop a grant now. The recall of what it let through goes out with `send_recalls`."""
        grant = self.get_grant(grant_id)
        if grant.revoked_at is not None:
            return grant
        with self._lock:
            self._db.execute("UPDATE grants SET revoked_at = ?, recall = 'pending' WHERE id = ?",
                             (self._clock(), grant_id))
        self._audit('revoked', recipient=grant.recipient, category=grant.category, purpose=grant.purpose,
                    grant_id=grant_id)
        return self.get_grant(grant_id)

    def get_grant(self, grant_id):
        with self._lock:
            row = self._db.execute('SELECT * FROM grants WHERE id = ?', (grant_id,)).fetchone()
        if row is None:
            raise GateError(f'no grant {grant_id}')
        return _grant(row)

    def grants(self):
        with self._lock:
            return [_grant(row) for row in self._db.execute('SELECT * FROM grants ORDER BY id')]

    # ---- outgoing: what HCA does ----

    def decide(self, intent):
        """The Decision on `intent`, written to the audit log."""
        decision = decide(intent, self.grants(), self.members(), self._clock())
        self._audit('allowed' if decision.allowed else 'refused', recipient=intent.recipient,
                    category=intent.category, purpose=intent.purpose, about=intent.about,
                    reason=decision.reason and decision.reason.value, grant_id=decision.grant_id)
        return decision

    def send(self, client, intent, *, reply_to=None):
        """Send `intent` through `client` if a grant covers it. Returns the Decision and the envelope
        sent, or None. With `reply_to`, the message answers that one at most once."""
        decision = self.decide(intent)
        if not decision.allowed:
            return decision, None
        label = Label(intent.category, Provenance(intent.source, int(self._clock()), self.version))
        if reply_to is None:
            sent = client.send(intent.recipient, intent.body, label=label)
        else:
            sent = client.reply(reply_to, intent.recipient, intent.body, label=label)
        self._audit('sent', recipient=intent.recipient, category=intent.category, purpose=intent.purpose,
                    grant_id=decision.grant_id, message_id=sent.id)
        return decision, sent

    def send_recalls(self, client):
        """For each revoked grant whose recall is pending: ask the recipient to delete what it got if it
        is another household's HCA, otherwise record that nothing can be recalled. A portal that cannot
        be reached leaves it pending for the next call."""
        for grant in self.grants():
            if grant.recall != 'pending':
                continue
            try:
                recipient_is_hca = client.peer_is_hca(grant.recipient)
                if recipient_is_hca:
                    body = json.dumps({'type': RECALL_REQUEST, 'v': 1, 'category': grant.category.name.lower()})
                    sent = client.send(grant.recipient, body, label=self._protocol_label(Source.STATED))
            except (PortalError, UnknownPeer) as error:
                self._audit('recall_pending', recipient=grant.recipient, grant_id=grant.id, detail=str(error))
                continue
            state = 'requested' if recipient_is_hca else 'cannot_recall'
            with self._lock:
                self._db.execute('UPDATE grants SET recall = ? WHERE id = ?', (state, grant.id))
            self._audit('recall_requested' if recipient_is_hca else 'cannot_recall', recipient=grant.recipient,
                        category=grant.category, grant_id=grant.id,
                        message_id=sent.id if recipient_is_hca else None,
                        detail=None if recipient_is_hca else '收件者不是 HCA，送出的資料收不回來')

    def _protocol_label(self, source):
        return Label(Category.GENERAL, Provenance(source, int(self._clock()), self.version))

    # ---- incoming ----

    def inbound(self, client):
        """What a handler of incoming messages may do; see `Inbound`."""
        return Inbound(self, client)

    def foreign_messages(self, sender=None):
        query, args = 'SELECT * FROM foreign_messages', ()
        if sender is not None:
            query, args = query + ' WHERE sender = ?', (sender,)
        with self._lock:
            return [dict(row) for row in self._db.execute(query + ' ORDER BY received_at', args)]

    def owner_questions(self):
        with self._lock:
            return [dict(row) for row in self._db.execute('SELECT * FROM owner_questions ORDER BY id')]

    def audit(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM audit ORDER BY id').fetchall()
        return [{**dict(row), 'about': json.loads(row['about']) if row['about'] else row['about']} for row in rows]

    def _audit(self, event, *, recipient=None, category=None, purpose=None, about=(), reason=None, grant_id=None,
               message_id=None, detail=None):
        about_text = None if about == () else json.dumps(None if about is None else sorted(about), ensure_ascii=False)
        with self._lock:
            self._db.execute(
                'INSERT INTO audit (at, event, recipient, category, purpose, about, reason, grant_id, message_id,'
                ' detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (self._clock(), event, recipient, category and category.name.lower(), purpose, about_text, reason,
                 grant_id, message_id, detail))


class Inbound:
    """Everything a handler of incoming messages may do (rule 6). Nothing here operates a device,
    cancels or triggers a notification, changes the baseline or widens a grant."""

    def __init__(self, gate, client):
        self._gate, self._client = gate, client

    def store(self, envelope):
        """Keep the message apart from the household's manual, baseline and long-term memory."""
        label = envelope.label
        with self._gate._lock:
            self._gate._db.execute(
                'INSERT OR IGNORE INTO foreign_messages (id, sender, received_at, category, source, body)'
                ' VALUES (?, ?, ?, ?, ?, ?)',
                (envelope.id, envelope.sender, self._gate._clock(), label and label.category.name.lower(),
                 label and label.provenance and label.provenance.source.name.lower(), envelope.body))

    def ask_owner(self, key, sender, text):
        """Queue one question for the owner. A question with the same key is asked once."""
        with self._gate._lock:
            cursor = self._gate._db.execute(
                'INSERT OR IGNORE INTO owner_questions (key, asked_at, sender, text) VALUES (?, ?, ?, ?)',
                (key, self._gate._clock(), sender, text))
        return cursor.rowcount == 1

    def answer(self, original, intent):
        """Answer `original` with `intent`, through the gate. Returns the Decision."""
        return self._gate.send(self._client, intent, reply_to=original)[0]

    def handle_recall(self, envelope):
        """Honour a recall request or record a recall report. True if `envelope` was one of them."""
        try:
            message = json.loads(envelope.body)
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(message, dict) or message.get('v') != 1:
            return False
        kind, category = message.get('type'), message.get('category')
        if kind not in (RECALL_REQUEST, RECALL_REPORT):
            return False
        try:
            category = Label.from_json({'category': category}).category
        except EnvelopeError:
            return False
        gate = self._gate
        if kind == RECALL_REQUEST:
            with gate._lock:
                deleted = gate._db.execute('DELETE FROM foreign_messages WHERE sender = ? AND category = ?',
                                           (envelope.sender, category.name.lower())).rowcount
            report = json.dumps({'type': RECALL_REPORT, 'v': 1, 'category': category.name.lower(),
                                 'deleted': deleted})
            self._client.reply(envelope, envelope.sender, report, label=gate._protocol_label(Source.SENSED))
            gate._audit('recall_honoured', recipient=envelope.sender, category=category,
                        detail=f'deleted {deleted} message(s) from {envelope.sender}')
        else:
            deleted = message.get('deleted')
            with gate._lock:
                gate._db.execute("UPDATE grants SET recall = 'confirmed' WHERE recipient = ? AND category = ?"
                                 " AND recall = 'requested'", (envelope.sender, category.name.lower()))
            gate._audit('recall_confirmed', recipient=envelope.sender, category=category,
                        detail=f'{envelope.sender} deleted {deleted} message(s)')
        return True


def _grant(row):
    return Grant(row['id'], row['recipient'], Category[row['category'].upper()], row['purpose'],
                 frozenset(json.loads(row['subjects'])), frozenset(json.loads(row['consented_by'])),
                 row['created_at'], row['expires_at'], row['revoked_at'], row['recall'])

