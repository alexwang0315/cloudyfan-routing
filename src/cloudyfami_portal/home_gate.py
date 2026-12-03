"""The household permission gate (#100, ADR 0039 decision 2, rules 2, 4, 6, 7 and 10).

It runs in the home, next to HCA, and does not depend on the platform. HCA never hands the portal a
message itself: it hands the gate an `Intent` ("I want to send this, to them, of this category, for
this purpose, about these members"), and the gate sends it only if a sharing grant covers it. Every
decision, allowed or not, goes into the audit log.

The category of an intent comes from the deterministic code that produced the data (a summary
generator, the device monitor), never from model output: the model may only propose sending.

Three objects, so that each part of the program holds only what it may do:

- `HomeGate` is the owner's side: household members, sharing grants, revocation, and reading the
  audit log, foreign messages and owner questions. Only the owner's tooling (`cloudyfami-portal home`,
  later HCA's consent screens) holds it.
- `HcaGate` (`HomeGate.for_hca`) is what the HCA program holds: send an intent through the gate, send
  the recalls revoked grants wait on, and hand incoming messages to `inbound`. It cannot record or
  change a member or a grant.
- `Inbound` is all a handler of incoming messages gets: store a message apart, ask the owner, answer
  through the gate, honour a recall. It has nothing that operates a device, cancels or triggers a
  notification, changes the living baseline or widens a grant.

A sharing grant names one recipient, one data category, one purpose and an expiry. It is made only
with the consent, given then, of every recorded member it covers. Data that cannot be attributed to
anyone covers every recorded member. A member who cannot consent (for example an elder with
cognitive decline; who consents for them is undecided) can be covered by no grant, so data about them
and data that cannot be attributed is never shared; a grant covering a member who later loses that
ability stops letting anything through.

Revoking a grant stops it at once. If the recipient is another household's HCA, the gate asks it to
delete what it stored from this household in that category and report back, matched by the request's
id; any other recipient cannot be made to delete anything, and the audit log says so. Recall requests
and reports are the one thing HCA sends without a grant: their content is fixed (a category, the
request's id, a count) and each is audited.
"""
import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum

from .envelope import Category, EnvelopeError, Label, Provenance, Source, check_name
from .http_link import NotPermitted, PortalUnreachable

RECALL_REQUEST = 'cloudyfami.recall.request'
RECALL_REPORT = 'cloudyfami.recall.report'
MAX_GRANT_DAYS = 3650
MAX_QUESTION_CHARS = 1000
MAX_QUOTE_CHARS = 200
SCHEMA_VERSION = 1
MAX_REPORTED_DELETIONS = 10**9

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
    recall TEXT,
    recall_request TEXT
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
    created_at INTEGER NOT NULL,
    category TEXT,
    source TEXT,
    body BLOB NOT NULL
)
''', '''
CREATE TABLE IF NOT EXISTS recalls_honoured (
    request_id TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    category TEXT NOT NULL,
    before INTEGER NOT NULL,
    deleted INTEGER NOT NULL,
    at REAL NOT NULL
)
''', '''
CREATE TABLE IF NOT EXISTS owner_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    asked_at REAL NOT NULL,
    sender TEXT NOT NULL,
    text TEXT NOT NULL,
    answered_at REAL
)
''')

# Recall states of a revoked grant.
PENDING, REQUESTED, CONFIRMED, CANNOT_RECALL = 'pending', 'requested', 'confirmed', 'cannot_recall'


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
    recall_request: str | None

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


def quote(text, limit=MAX_QUOTE_CHARS):
    """Someone else's words, safe to put in a question for the owner: on one line, without control
    characters, at most `limit` characters."""
    text = ''.join(ch if ch.isprintable() else ' ' for ch in text)
    return text if len(text) <= limit else text[:limit] + '…'


class _Store:
    """The gate's database, shared by the three objects. One connection, one lock."""

    def __init__(self, path, version, clock):
        self.version = version
        self.clock = clock
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        has_tables = self.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'grants'").fetchone()
        if has_tables and version != SCHEMA_VERSION:
            self.db.close()
            raise GateError(f'{path} 是舊版權限閘的資料庫（版本 {version}，需要 {SCHEMA_VERSION}）；'
                            '研究階段的資料請改用新的檔案')
        for statement in _SCHEMA:
            self.db.execute(statement)
        self.db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
            except BaseException:
                if self.db.in_transaction:
                    self.db.execute('ROLLBACK')
                raise
            self.db.execute('COMMIT')

    def read(self, query, args=()):
        with self.lock:
            return self.db.execute(query, args).fetchall()

    def audit(self, db, event, *, recipient=None, category=None, purpose=None, about=None, reason=None,
              grant_id=None, message_id=None, detail=None):
        """Write one audit record inside the caller's transaction, so it lands with what it records."""
        db.execute(
            'INSERT INTO audit (at, event, recipient, category, purpose, about, reason, grant_id, message_id,'
            ' detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (self.clock(), event, recipient, category and category.name.lower(), purpose,
             None if about is None else json.dumps(sorted(about), ensure_ascii=False), reason, grant_id,
             message_id, detail))

    def record(self, event, **fields):
        with self.transaction() as db:
            self.audit(db, event, **fields)

    def members(self):
        return {row['name']: bool(row['may_consent']) for row in self.read('SELECT * FROM members ORDER BY name')}

    def grants(self):
        return [_grant(row) for row in self.read('SELECT * FROM grants ORDER BY id')]

    def grant(self, grant_id):
        rows = self.read('SELECT * FROM grants WHERE id = ?', (grant_id,))
        if not rows:
            raise GateError(f'no grant {grant_id}')
        return _grant(rows[0])

    def label(self, source):
        return Label(Category.GENERAL, Provenance(source, int(self.clock()), self.version))

    def ask_owner(self, db, key, sender, text):
        """Queue a question for the owner inside the caller's transaction, unless the same request
        (`key`) is still waiting for them. Returns whether it was queued."""
        if db.execute('SELECT 1 FROM owner_questions WHERE key = ? AND answered_at IS NULL', (key,)).fetchone():
            return False
        text = quote(text, MAX_QUESTION_CHARS)
        db.execute('INSERT INTO owner_questions (key, asked_at, sender, text) VALUES (?, ?, ?, ?)',
                   (key, self.clock(), sender, text))
        self.audit(db, 'asked_owner', recipient=sender, detail=key.split('\n')[-1])
        return True


class HomeGate:
    """The owner's side of the gate. See the module docstring."""

    def __init__(self, path, *, version, clock=time.time):
        """`version` names what produces the data (HCA's version); it goes into every provenance."""
        self._store = _Store(path, version, clock)

    def close(self):
        with self._store.lock:
            self._store.db.close()

    def for_hca(self, client, *, phase_one_open=False):
        """What the HCA program holds: send through the gate, send recalls, take in messages."""
        return HcaGate(self._store, client, phase_one_open=phase_one_open)

    def set_member(self, name, *, may_consent=True):
        """Record a household member, or change whether they may consent."""
        check_name('member', name)
        with self._store.transaction() as db:
            db.execute('INSERT INTO members (name, may_consent) VALUES (?, ?) ON CONFLICT (name)'
                       ' DO UPDATE SET may_consent = excluded.may_consent', (name, int(may_consent)))
            self._store.audit(db, 'member', detail=f'{name} {"may" if may_consent else "cannot"} consent')

    def members(self):
        return self._store.members()

    def grant(self, recipient, category, purpose, expires_at, *, subjects, consented_by):
        """Record a sharing grant the owner just consented to. Every member it covers must be recorded,
        able to consent, and among those who consented now."""
        check_name('recipient', recipient)
        if not isinstance(category, Category):
            raise GateError('a grant needs a Category')
        if not isinstance(purpose, str) or not purpose.strip():
            raise GateError('a grant needs a purpose')
        subjects, consented_by = frozenset(subjects), frozenset(consented_by)
        if not consented_by:
            raise GateError('someone in the household has to consent to a grant')
        now = self._store.clock()
        if not (isinstance(expires_at, (int, float)) and math.isfinite(expires_at)
                and now < expires_at <= now + MAX_GRANT_DAYS * 86400):
            raise GateError(f'a grant must expire later than now and within {MAX_GRANT_DAYS} days')
        with self._store.transaction() as db:
            members = {row['name']: bool(row['may_consent']) for row in db.execute('SELECT * FROM members')}
            if unknown := sorted((subjects | consented_by) - set(members)):
                raise GateError(f'{"、".join(unknown)} 不是已記錄的成員')
            if unable := sorted(name for name in subjects | consented_by if not members[name]):
                raise GateError(f'{"、".join(unable)} 目前不能自己同意；代為同意的規則還沒訂，所以不能建立涉及他的授權')
            if missing := sorted(subjects - consented_by):
                raise GateError(f'授權涉及 {"、".join(missing)}，要他本人也同意')
            grant_id = db.execute(
                'INSERT INTO grants (recipient, category, purpose, subjects, consented_by, created_at, expires_at)'
                ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                (recipient, category.name.lower(), purpose, json.dumps(sorted(subjects), ensure_ascii=False),
                 json.dumps(sorted(consented_by), ensure_ascii=False), now, float(expires_at))).lastrowid
            self._store.audit(db, 'granted', recipient=recipient, category=category, purpose=purpose, about=subjects,
                              grant_id=grant_id, detail=f'consented by {"、".join(sorted(consented_by))}')
        return self._store.grant(grant_id)

    def revoke(self, grant_id):
        """Stop a grant now. The recall of what it let through goes out with `HcaGate.send_recalls`."""
        with self._store.transaction() as db:
            row = db.execute('SELECT * FROM grants WHERE id = ?', (grant_id,)).fetchone()
            if row is None:
                raise GateError(f'no grant {grant_id}')
            if row['revoked_at'] is None:
                db.execute('UPDATE grants SET revoked_at = ?, recall = ? WHERE id = ?',
                           (self._store.clock(), PENDING, grant_id))
                grant = _grant(row)
                self._store.audit(db, 'revoked', recipient=grant.recipient, category=grant.category,
                                  purpose=grant.purpose, grant_id=grant_id)
        return self._store.grant(grant_id)

    def get_grant(self, grant_id):
        return self._store.grant(grant_id)

    def grants(self):
        return self._store.grants()

    def decide(self, intent):
        """The Decision on `intent`, written to the audit log, without sending anything."""
        return HcaGate(self._store, None).decide(intent)

    def answered(self, question_id):
        """Mark an owner question handled; the same request may then be asked again."""
        with self._store.transaction() as db:
            db.execute('UPDATE owner_questions SET answered_at = ? WHERE id = ? AND answered_at IS NULL',
                       (self._store.clock(), question_id))

    def foreign_messages(self, sender=None):
        query, args = 'SELECT * FROM foreign_messages', ()
        if sender is not None:
            query, args = query + ' WHERE sender = ?', (sender,)
        return [dict(row) for row in self._store.read(query + ' ORDER BY received_at', args)]

    def owner_questions(self, *, open_only=False):
        query = 'SELECT * FROM owner_questions' + (' WHERE answered_at IS NULL' if open_only else '')
        return [dict(row) for row in self._store.read(query + ' ORDER BY id')]

    def audit(self):
        return [{**dict(row), 'about': json.loads(row['about']) if row['about'] else row['about']}
                for row in self._store.read('SELECT * FROM audit ORDER BY id')]


class HcaGate:
    """What the HCA program holds. See the module docstring."""

    def __init__(self, store, client, *, phase_one_open=False):
        """`phase_one_open`: phase one's research environment needs no sharing grant (ADR 0043). Every
        intent is allowed and still audited, as `allowed` with the reason; recalls work as before."""
        self._store, self._client = store, client
        self._phase_one_open = phase_one_open
        self._reported = set()

    @classmethod
    def open(cls, path, client, *, version, clock=time.time, phase_one_open=False):
        """The HCA side alone, for the HCA program, which never holds a `HomeGate`."""
        return cls(_Store(path, version, clock), client, phase_one_open=phase_one_open)

    def close(self):
        with self._store.lock:
            self._store.db.close()

    @property
    def inbound(self):
        return Inbound(self)

    def decide(self, intent):
        store = self._store
        members, now = store.members(), store.clock()
        if self._phase_one_open:
            decision = Decision(True, None, None)
        else:
            decision = decide(intent, store.grants(), members, now)
        about = frozenset(members) if intent.about is None else intent.about
        details = ['第一階段全開，不需要分享授權（ADR 0043）'] if self._phase_one_open else []
        if intent.about is None:
            details.append('無法歸屬到人，算涉及全戶')
        store.record('allowed' if decision.allowed else 'refused', recipient=intent.recipient,
                     category=intent.category, purpose=intent.purpose, about=about,
                     reason=decision.reason and decision.reason.value, grant_id=decision.grant_id,
                     detail='；'.join(details) or None)
        return decision

    def send(self, intent, *, reply_to=None):
        """Send `intent` if a grant covers it. Returns the Decision and the envelope sent, or None.
        With `reply_to`, the message answers that one at most once."""
        decision = self.decide(intent)
        if not decision.allowed:
            return decision, None
        store = self._store
        label = Label(intent.category, Provenance(intent.source, int(store.clock()), store.version))
        try:
            if reply_to is None:
                sent = self._client.send(intent.recipient, intent.body, label=label)
            else:
                sent = self._client.reply(reply_to, intent.recipient, intent.body, label=label)
        except Exception as error:
            store.record('send_failed', recipient=intent.recipient, category=intent.category,
                         purpose=intent.purpose, grant_id=decision.grant_id, detail=f'{type(error).__name__}: {error}')
            raise
        store.record('sent', recipient=intent.recipient, category=intent.category, purpose=intent.purpose,
                     grant_id=decision.grant_id, message_id=sent.id)
        return decision, sent

    def send_recalls(self):
        """For each revoked grant whose recall is pending: ask the recipient to delete what it got if it
        is another household's HCA, otherwise record that nothing can be recalled.

        An unreachable portal ends the round; the rest wait for the next call. Any other failure leaves
        that recall pending and goes on to the next. A portal that refuses because the two no longer may
        message each other also leaves it pending, and asks the owner once: the recall goes out by
        itself if messaging is allowed again. Each failure is audited once per grant, not every round."""
        store = self._store
        for grant in store.grants():
            if grant.recall != PENDING:
                continue
            try:
                is_hca = self._client.peer_is_hca(grant.recipient)
                sent = None
                if is_hca:
                    body = json.dumps({'type': RECALL_REQUEST, 'v': 1, 'category': grant.category.name.lower()})
                    sent = self._client.send(grant.recipient, body, label=store.label(Source.STATED))
            except PortalUnreachable as error:
                self._report_once(grant, 'recall_pending', error)
                return
            except NotPermitted as error:
                if self._report_once(grant, 'recall_not_permitted', error):
                    with store.transaction() as db:
                        store.ask_owner(db, f'{grant.recipient}\nrecall-not-permitted\n{grant.id}', grant.recipient,
                                        f'授權 #{grant.id} 撤銷了，但平台現在不讓你家和 {grant.recipient} 互傳'
                                        f'（{error.reason}），要求對方刪除資料的訊息送不出去，對方存的還在。'
                                        '如果要對方刪，請暫時恢復互傳，等這筆的狀態變成已要求或已確認後再收回。')
                continue
            except Exception as error:  # noqa: BLE001 - one bad recall must not hold up the others
                self._report_once(grant, 'recall_pending', error)
                continue
            if is_hca:
                self._settle_recall(grant, REQUESTED, sent.id, 'recall_requested', None)
            else:
                self._settle_recall(grant, CANNOT_RECALL, None, 'cannot_recall', '收件者不是 HCA，送出的資料收不回來')

    def _report_once(self, grant, event, error):
        """Audit a failure of this grant's recall the first time this kind of failure happens."""
        if (grant.id, event, type(error)) in self._reported:
            return False
        self._reported.add((grant.id, event, type(error)))
        self._store.record(event, recipient=grant.recipient, category=grant.category, grant_id=grant.id,
                           detail=f'{type(error).__name__}: {error}')
        return True

    def _settle_recall(self, grant, state, request_id, event, detail):
        with self._store.transaction() as db:
            db.execute('UPDATE grants SET recall = ?, recall_request = ? WHERE id = ?', (state, request_id, grant.id))
            self._store.audit(db, event, recipient=grant.recipient, category=grant.category, grant_id=grant.id,
                              message_id=request_id, detail=detail)


class Inbound:
    """Everything a handler of incoming messages may do (rule 6). Nothing here operates a device,
    cancels or triggers a notification, changes the baseline or widens a grant."""

    def __init__(self, hca):
        self._hca, self._store = hca, hca._store

    def store(self, envelope):
        """Keep the message apart from the household's manual, baseline and long-term memory. One the
        sender already recalled (written no later than its recall, by the sender's own clock) is dropped
        and audited. Returns whether it was kept; a handler must not use one that was not."""
        label = envelope.label
        category = label and label.category.name.lower()
        with self._store.transaction() as db:
            recalled = db.execute('SELECT 1 FROM recalls_honoured WHERE sender = ? AND category = ? AND before >= ?',
                                  (envelope.sender, category, envelope.created_at)).fetchone()
            if recalled:
                self._store.audit(db, 'foreign_dropped', recipient=envelope.sender, message_id=envelope.id,
                                  detail='寄件者已要求刪除這個類別、在這之前寫的訊息')
                return False
            db.execute(
                'INSERT OR IGNORE INTO foreign_messages (id, sender, received_at, created_at, category, source, body)'
                ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                (envelope.id, envelope.sender, self._store.clock(), envelope.created_at, category,
                 label and label.provenance and label.provenance.source.name.lower(), envelope.body))
        return True

    def ask_owner(self, key, sender, text):
        """Queue one question for the owner, unless the same request (`key`) is still waiting for them.
        Put anyone else's words in `text` through `quote` first."""
        with self._store.transaction() as db:
            return self._store.ask_owner(db, key, sender, text)

    def answer(self, original, intent):
        """Answer `original` with `intent`, through the gate. Returns the Decision."""
        return self._hca.send(intent, reply_to=original)[0]

    def handle_recall(self, envelope):
        """Honour a recall request or take a recall report. True if `envelope` was one of them."""
        try:
            message = json.loads(envelope.body)
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(message, dict) or message.get('v') != 1 \
                or message.get('type') not in (RECALL_REQUEST, RECALL_REPORT):
            return False
        try:
            category = Label.from_json({'category': message.get('category')}).category
        except EnvelopeError:
            return True
        if message['type'] == RECALL_REQUEST:
            self._honour(envelope, category)
        else:
            self._take_report(envelope, category, message)
        return True

    def _honour(self, request, category):
        store, name = self._store, category.name.lower()
        with store.transaction() as db:
            done = db.execute('SELECT deleted FROM recalls_honoured WHERE request_id = ?', (request.id,)).fetchone()
            if done:
                deleted = done['deleted']
            else:
                deleted = db.execute('DELETE FROM foreign_messages WHERE sender = ? AND category = ?',
                                     (request.sender, name)).rowcount
                db.execute('INSERT INTO recalls_honoured (request_id, sender, category, before, deleted, at)'
                           ' VALUES (?, ?, ?, ?, ?, ?)',
                           (request.id, request.sender, name, request.created_at, deleted, store.clock()))
                store.audit(db, 'recall_honoured', recipient=request.sender, category=category,
                            message_id=request.id, detail=f'deleted {deleted} message(s) from {request.sender}')
        report = json.dumps({'type': RECALL_REPORT, 'v': 1, 'category': name, 'request': request.id,
                             'deleted': deleted})
        self._hca._client.reply(request, request.sender, report, label=store.label(Source.SENSED))

    def _take_report(self, report, category, message):
        deleted, request_id = message.get('deleted'), message.get('request')
        if isinstance(deleted, bool) or not isinstance(deleted, int) or not 0 <= deleted <= MAX_REPORTED_DELETIONS \
                or not isinstance(request_id, str):
            return
        store = self._store
        with store.transaction() as db:
            row = db.execute('SELECT id FROM grants WHERE recall = ? AND recall_request = ? AND recipient = ?'
                             ' AND category = ?', (REQUESTED, request_id, report.sender, category.name.lower())).fetchone()
            if row is None:
                return
            db.execute('UPDATE grants SET recall = ? WHERE id = ?', (CONFIRMED, row['id']))
            store.audit(db, 'recall_confirmed', recipient=report.sender, category=category, grant_id=row['id'],
                        message_id=request_id, detail=f'{report.sender} deleted {deleted} message(s)')


def _grant(row):
    return Grant(row['id'], row['recipient'], Category[row['category'].upper()], row['purpose'],
                 frozenset(json.loads(row['subjects'])), frozenset(json.loads(row['consented_by'])),
                 row['created_at'], row['expires_at'], row['revoked_at'], row['recall'], row['recall_request'])
