"""The relay service. It knows nothing about links: every link adapter drives it through this API.

What it keeps (ADR 0039 decision 2, rule 10; #101): a message's content, which is ciphertext, only until
the message settles. Once acknowledged, expired or failed, the content is gone and only its metadata
stays: who sent it to whom, when, its size and hash, and its history. `prune` forgets the metadata
after the retention period, 365 days by default in `serve`."""
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum

from .envelope import Envelope, EnvelopeError, Kind

SCHEMA_VERSION = 4
PRESENCE_WINDOW = 60.0
SYSTEM_LINK = 'relay'


class State(Enum):
    QUEUED = 'queued'
    DELIVERED = 'delivered'
    ACKED = 'acked'
    EXPIRED = 'expired'
    FAILED = 'failed'


# DELIVERED -> DELIVERED is a redelivery after the recipient failed to acknowledge in time.
TRANSITIONS = {
    State.QUEUED: {State.DELIVERED, State.EXPIRED, State.FAILED},
    State.DELIVERED: {State.DELIVERED, State.ACKED, State.EXPIRED, State.FAILED},
    State.ACKED: set(),
    State.EXPIRED: set(),
    State.FAILED: set(),
}


@dataclass(frozen=True)
class DeliveryPolicy:
    ack_timeout: float = 60.0
    max_attempts: int = 5
    ttl: float = 7 * 24 * 3600.0

    def __post_init__(self):
        if self.ack_timeout <= 0 or self.ttl <= 0 or self.max_attempts < 1:
            raise ValueError('ack_timeout and ttl must be positive and max_attempts at least 1')


DEFAULT_POLICY = DeliveryPolicy()


class NotFound(LookupError):
    pass


class Conflict(ValueError):
    pass


TERMINAL = frozenset({State.ACKED, State.EXPIRED, State.FAILED})

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id BLOB NOT NULL UNIQUE,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    kind INTEGER NOT NULL,
    body BLOB NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    queued_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL
);
CREATE INDEX IF NOT EXISTS messages_inbox ON messages (recipient, state, seq);
CREATE TABLE IF NOT EXISTS transmissions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id BLOB NOT NULL,
    at REAL NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    link TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transmissions_message ON transmissions (message_id, seq);
CREATE TABLE IF NOT EXISTS transfers (
    transfer_id BLOB PRIMARY KEY,
    manifest BLOB NOT NULL,
    size INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    state TEXT NOT NULL,
    reason TEXT,
    started_at REAL NOT NULL,
    uploaded_at REAL,
    finished_at REAL,
    uploads INTEGER NOT NULL DEFAULT 0,
    upload_rejects INTEGER NOT NULL DEFAULT 0,
    downloads INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS clients (
    name TEXT PRIMARY KEY,
    last_seen REAL NOT NULL,
    link TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transfer_chunks (
    transfer_id BLOB NOT NULL,
    idx INTEGER NOT NULL,
    present INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (transfer_id, idx)
);
'''

_LIVE = (State.QUEUED.value, State.DELIVERED.value)


class Relay:
    def __init__(self, path, *, clock=time.time, policy=DEFAULT_POLICY):
        self._clock = clock
        self.policy = policy
        self._changed = threading.Condition()
        self._settled = []
        self.settle_listeners = []
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute('PRAGMA journal_mode=WAL')
        # Content cleared or forgotten is overwritten on disk, not just unlinked (#101).
        self._db.execute('PRAGMA secure_delete = ON')
        version = self._db.execute('PRAGMA user_version').fetchone()[0]
        has_tables = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'").fetchone()
        if has_tables and version != SCHEMA_VERSION:
            self._db.close()
            raise RuntimeError(f'{path} has schema version {version}, expected {SCHEMA_VERSION}')
        self._db.executescript(_SCHEMA)
        self._db.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        # Messages that settled before content was cleared on settling (#101) lose it now.
        terminal = tuple(state.value for state in TERMINAL)
        self._db.execute(f"UPDATE messages SET body = x'' WHERE state IN ({','.join('?' * len(terminal))})"
                         ' AND length(body) > 0', terminal)

    @property
    def now(self):
        return self._clock()

    def close(self):
        with self._changed:
            self._db.close()

    @contextmanager
    def transaction(self):
        """Run one write transaction under the relay's lock.

        Listeners in `settle_listeners` hear about every message that reached a final state, after
        the transaction commits.
        """
        with self._changed:
            self._db.execute('BEGIN IMMEDIATE')
            try:
                yield self._db
            except BaseException:
                self._db.execute('ROLLBACK')
                self._settled.clear()
                raise
            self._db.execute('COMMIT')
            settled, self._settled = self._settled, []
            self._changed.notify_all()
            for message_id, state in settled:
                for listener in self.settle_listeners:
                    listener(message_id, state)

    def submit(self, envelope, link):
        """Queue a message. Submitting the same message again returns its current state.

        A label travels only inside the sealed body (#99); an envelope still holding one in the clear is
        refused, so the relay never holds what category of data a message is."""
        if envelope.label is not None:
            raise EnvelopeError('a label travels sealed inside the body, never in the clear')
        with self.transaction():
            self._sweep()
            row = self._row(envelope.message_id)
            if row is not None:
                # Compared by hash, since a settled message's content is gone.
                if _metadata(row) != (envelope.sender, envelope.recipient, envelope.created_at,
                                      envelope.kind.value, envelope.size, envelope.sha256):
                    raise Conflict(f'message {envelope.id} already exists with different content')
                return State(row['state'])
            self._db.execute(
                'INSERT INTO messages (message_id, sender, recipient, created_at, kind, body, size, sha256,'
                ' state, queued_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (envelope.message_id, envelope.sender, envelope.recipient, envelope.created_at,
                 envelope.kind.value, envelope.body, envelope.size, envelope.sha256, State.QUEUED.value,
                 self._clock()))
            self._log(envelope.message_id, None, State.QUEUED, link)
            self._touch(envelope.sender, link)
            return State.QUEUED

    def claim(self, recipient, link, *, limit=10, wait=0.0, accept=None):
        """Hand the recipient its due messages, oldest first, and mark them delivered.

        A message is due when it is queued, or when it was delivered but not acknowledged within the
        policy's ack timeout. Each hand-out counts as one attempt. With `accept`, only messages it
        returns true for are handed out; the rest stay as they are.
        """
        deadline = time.monotonic() + wait
        while True:
            with self.transaction():
                self._sweep()
                now = self._clock()
                self._touch(recipient, link)
                rows = self._db.execute(
                    'SELECT * FROM messages WHERE recipient = ? AND (state = ? OR (state = ?'
                    ' AND next_attempt_at <= ? AND attempts < ?)) ORDER BY seq' + ('' if accept else ' LIMIT ?'),
                    (recipient, State.QUEUED.value, State.DELIVERED.value, now, self.policy.max_attempts,
                     *(() if accept else (limit,)))).fetchall()
                if accept:
                    rows = [row for row in rows if accept(_envelope(row))][:limit]
                for row in rows:
                    self._move(row, State.DELIVERED, link)
                    self._db.execute(
                        'UPDATE messages SET attempts = attempts + 1, next_attempt_at = ? WHERE seq = ?',
                        (now + self.policy.ack_timeout, row['seq']))
            remaining = deadline - time.monotonic()
            if rows or remaining <= 0:
                return [_envelope(row) for row in rows]
            # Redeliveries become due by time rather than by a notify, so wake up periodically.
            with self._changed:
                self._changed.wait(min(remaining, 0.5))

    def release(self, recipient, message_ids):
        """Make messages just handed out due again at once: the connection they went out on was gone before
        they reached it (a client restarted while its old long poll was still open). The hand-out still
        counts as an attempt, so a client that keeps vanishing cannot make a message go round forever."""
        with self.transaction():
            self._db.executemany(
                'UPDATE messages SET next_attempt_at = ? WHERE message_id = ? AND recipient = ? AND state = ?',
                [(self._clock(), message_id, recipient, State.DELIVERED.value) for message_id in message_ids])

    def ack(self, recipient, message_id, link):
        """Record the recipient's receipt. Acknowledging twice is harmless."""
        with self.transaction():
            row = self._row(message_id)
            if row is None or row['recipient'] != recipient:
                raise NotFound(f'no message {message_id.hex()} for {recipient}')
            if row['state'] != State.ACKED.value:
                self._move(row, State.ACKED, link)
            self._touch(recipient, link)
            return State.ACKED

    def fail(self, message_id, link):
        """Give up on a message on its way, as the next hop or its recipient's home refused it for good. True
        if it was on its way."""
        with self.transaction():
            row = self._row(message_id)
            if row is None or State(row['state']) in TERMINAL:
                return False
            self._move(row, State.FAILED, link)
            return True

    def live(self):
        """(sender, recipient, size, kind) of every message still on its way."""
        with self._changed:
            rows = self._db.execute(f'SELECT sender, recipient, size, kind FROM messages'
                                    f' WHERE state IN ({",".join("?" * len(_LIVE))})', _LIVE).fetchall()
        return [(row['sender'], row['recipient'], row['size'], Kind(row['kind'])) for row in rows]

    def forget_clients(self, names):
        """Forget when these clients were last seen here, for a base that keeps no trace of them."""
        with self.transaction() as db:
            db.executemany('DELETE FROM clients WHERE name = ?', [(name,) for name in names])

    def sweep(self):
        """Expire messages past their time to live and fail those out of delivery attempts."""
        with self.transaction():
            return self._sweep()

    def prune(self, retention):
        """Forget settled messages whose last state change is more than `retention` seconds old.

        Their history goes with them. Messages still on their way are never touched. `retention` may
        not be shorter than the time to live: a sender may resend a message until then, and the relay
        must still recognise it to keep only one copy. Returns how many messages were forgotten.
        """
        if retention < self.policy.ttl:
            raise ValueError(f'retention ({retention}s) must be at least the time to live ({self.policy.ttl}s)')
        terminal = tuple(state.value for state in TERMINAL)
        with self.transaction() as db:
            rows = db.execute(
                f'SELECT message_id FROM messages m WHERE state IN ({",".join("?" * len(terminal))}) AND'
                ' (SELECT MAX(at) FROM transmissions t WHERE t.message_id = m.message_id) <= ?',
                (*terminal, self._clock() - retention)).fetchall()
            ids = [(row['message_id'],) for row in rows]
            db.executemany('DELETE FROM transmissions WHERE message_id = ?', ids)
            db.executemany('DELETE FROM messages WHERE message_id = ?', ids)
        return len(ids)

    def checkpoint(self):
        """Move what the write-ahead log holds into the database and empty the log file, so content
        cleared since the last checkpoint leaves the log too. It does not wait for another connection
        still reading: then it returns False, and the caller tries again soon."""
        with self._changed:
            self._db.execute('PRAGMA busy_timeout = 0')
            try:
                busy, _, _ = self._db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            finally:
                self._db.execute('PRAGMA busy_timeout = 5000')
        return not busy

    def settled(self):
        """(id, sender, recipient) of every message that reached a final state."""
        terminal = tuple(state.value for state in TERMINAL)
        with self._changed:
            rows = self._db.execute(f'SELECT message_id, sender, recipient FROM messages'
                                    f' WHERE state IN ({",".join("?" * len(terminal))})', terminal).fetchall()
        return [(bytes(row['message_id']), row['sender'], row['recipient']) for row in rows]

    def forget(self, message_id):
        """Forget one settled message entirely, metadata and history included. A base does this for the
        messages it carried for other households (#101). Returns whether there was one to forget."""
        with self.transaction() as db:
            row = self._row(message_id)
            if row is None or State(row['state']) not in TERMINAL:
                return False
            db.execute('DELETE FROM transmissions WHERE message_id = ?', (message_id,))
            db.execute('DELETE FROM messages WHERE message_id = ?', (message_id,))
        return True

    def due_recipients(self):
        """Recipients that have messages still on their way."""
        with self._changed:
            rows = self._db.execute(
                f'SELECT DISTINCT recipient FROM messages WHERE state IN ({",".join("?" * len(_LIVE))})',
                _LIVE).fetchall()
        return [row['recipient'] for row in rows]

    def exists(self, message_id):
        with self._changed:
            return self._row(message_id) is not None

    def status(self, message_id, *, wait_for=None, wait=0.0):
        """Return a message's delivery record, optionally waiting until it reaches `wait_for`."""
        deadline = time.monotonic() + wait
        while True:
            with self.transaction():
                self._sweep()
                row = self._row(message_id)
                if row is None:
                    raise NotFound(f'no message {message_id.hex()}')
                record = self._record(row)
            state = State(record['state'])
            remaining = deadline - time.monotonic()
            if wait_for is None or state is wait_for or state in TERMINAL or remaining <= 0:
                return record
            with self._changed:
                self._changed.wait(min(remaining, 0.5))

    def clients(self, window=PRESENCE_WINDOW):
        """Every client the relay has heard from, newest first; online means heard from within `window`.

        A client is heard from when it sends, polls its inbox or acknowledges. A listening client
        polls at least every 30 seconds, so it stays online for as long as it listens.
        """
        with self._changed:
            rows = self._db.execute('SELECT * FROM clients ORDER BY last_seen DESC').fetchall()
            now = self._clock()
        return [{'name': row['name'], 'last_seen': row['last_seen'], 'link': row['link'],
                 'online': now - row['last_seen'] <= window} for row in rows]

    def transmissions(self, limit=100):
        """The debugging log: who sent what to whom, when, how big, and each state change."""
        with self._changed:
            rows = self._db.execute(
                'SELECT t.seq, t.at, t.from_state, t.to_state, t.link, m.message_id, m.sender, m.recipient,'
                ' m.size, m.kind FROM transmissions t JOIN messages m USING (message_id)'
                ' ORDER BY t.seq DESC LIMIT ?', (limit,)).fetchall()
        return [{
            'seq': row['seq'], 'at': row['at'], 'id': row['message_id'].hex(), 'sender': row['sender'],
            'recipient': row['recipient'], 'size': row['size'], 'kind': Kind(row['kind']).name.lower(),
            'from': row['from_state'], 'to': row['to_state'], 'link': row['link'],
        } for row in reversed(rows)]

    def _sweep(self):
        now = self._clock()
        expired = self._db.execute(
            f'SELECT * FROM messages WHERE state IN ({",".join("?" * len(_LIVE))}) AND queued_at + ? <= ?',
            (*_LIVE, self.policy.ttl, now)).fetchall()
        for row in expired:
            self._move(row, State.EXPIRED, SYSTEM_LINK)
        exhausted = self._db.execute(
            'SELECT * FROM messages WHERE state = ? AND attempts >= ? AND next_attempt_at <= ?',
            (State.DELIVERED.value, self.policy.max_attempts, now)).fetchall()
        for row in exhausted:
            self._move(row, State.FAILED, SYSTEM_LINK)
        return len(expired) + len(exhausted)

    def _touch(self, name, link):
        self._db.execute('INSERT INTO clients (name, last_seen, link) VALUES (?, ?, ?) ON CONFLICT (name)'
                         ' DO UPDATE SET last_seen = excluded.last_seen, link = excluded.link',
                         (name, self._clock(), link))

    def _row(self, message_id):
        return self._db.execute('SELECT * FROM messages WHERE message_id = ?', (message_id,)).fetchone()

    def _move(self, row, target, link):
        current = State(row['state'])
        if target not in TRANSITIONS[current]:
            raise Conflict(f'message {row["message_id"].hex()} cannot go from {current.value} to {target.value}')
        self._db.execute('UPDATE messages SET state = ? WHERE message_id = ?', (target.value, row['message_id']))
        self._log(row['message_id'], current, target, link)
        if target in TERMINAL:
            self._db.execute("UPDATE messages SET body = x'' WHERE message_id = ?", (row['message_id'],))
            self._settled.append((bytes(row['message_id']), target))

    def _log(self, message_id, source, target, link):
        self._db.execute(
            'INSERT INTO transmissions (message_id, at, from_state, to_state, link) VALUES (?, ?, ?, ?, ?)',
            (message_id, self._clock(), source.value if source else None, target.value, link))

    def _record(self, row):
        history = self._db.execute(
            'SELECT at, to_state, link FROM transmissions WHERE message_id = ? ORDER BY seq',
            (row['message_id'],)).fetchall()
        return {
            'id': row['message_id'].hex(), 'sender': row['sender'], 'recipient': row['recipient'],
            'size': row['size'], 'sha256': row['sha256'], 'state': row['state'], 'attempts': row['attempts'],
            'kind': Kind(row['kind']).name.lower(),
            'history': [{'at': item['at'], 'state': item['to_state'], 'link': item['link']} for item in history],
        }


def _metadata(row):
    return row['sender'], row['recipient'], row['created_at'], row['kind'], row['size'], row['sha256']


def _envelope(row):
    return Envelope(bytes(row['message_id']), row['sender'], row['recipient'], row['created_at'],
                    Kind(row['kind']), bytes(row['body']))
