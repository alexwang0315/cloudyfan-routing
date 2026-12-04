"""A family asks Cloudyfami to add a new member (ADR 0045, 2026-12-04: 「家族能自己加新成員，但要用表單知會
公司，在後台產生憑證核發給新成員」).

Any member of a family files a request: the new member's name on the platform, what the family calls
them, which household they live in, and a note. The operator approves it in the operator's console,
which registers the new member in that family with no device yet and makes a 72-hour invite code for
their first device; or turns it down with a reason. The member who asked sees the invite code once, to
pass on; the operator's console shows it too.
"""
import secrets
from dataclasses import dataclass

from .envelope import EnvelopeError, check_name

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS member_requests (
    id TEXT PRIMARY KEY,
    family TEXT NOT NULL,
    asked_by TEXT NOT NULL,
    name TEXT NOT NULL,
    title TEXT,
    household TEXT,
    note TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    decided_by TEXT,
    decided_at REAL,
    invite_code TEXT,
    invite_expires_at REAL,
    created_at REAL NOT NULL
)
'''
PENDING, APPROVED, REJECTED = 'pending', 'approved', 'rejected'
MAX_NOTE = 300


class RequestError(ValueError):
    pass


@dataclass(frozen=True)
class MemberRequest:
    id: str
    family: str
    asked_by: str
    name: str
    title: str | None
    household: str | None
    note: str | None
    status: str
    reason: str | None
    decided_at: float | None
    created_at: float

    def to_json(self):
        return {'id': self.id, 'family': self.family, 'asked_by': self.asked_by, 'name': self.name,
                'title': self.title, 'household': self.household, 'note': self.note, 'status': self.status,
                'reason': self.reason, 'decided_at': self.decided_at, 'created_at': self.created_at}


def _request(row):
    return MemberRequest(row['id'], row['family'], row['asked_by'], row['name'], row['title'], row['household'],
                         row['note'], row['status'], row['reason'], row['decided_at'], row['created_at'])


def _optional(value, field, limit):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or len(value.strip()) > limit or any(ord(ch) < 0x20 for ch in value.strip()):
        raise RequestError(f'{field}要在 {limit} 字以內')
    return value.strip()


class MemberRequests:
    def __init__(self, db, lock, clock):
        self._db, self._lock, self._clock = db, lock, clock
        with lock:
            db.execute(_SCHEMA)

    def file(self, family, asked_by, name, title=None, household=None, note=None):
        if not isinstance(name, str) or not name.strip():
            raise RequestError('請填新成員在 Cloudyfami 的名稱')
        try:
            check_name('name', name.strip())
            if household:
                check_name('household', household.strip())
        except EnvelopeError as error:
            raise RequestError('名稱不能有「/」或控制字元，也不能太長') from error
        request_id = secrets.token_hex(8)
        with self._lock:
            if self._db.execute('SELECT 1 FROM member_requests WHERE name = ? AND status = ?',
                                (name.strip(), PENDING)).fetchone():
                raise RequestError(f'「{name.strip()}」已經有一筆申請在等審核')
            self._db.execute(
                'INSERT INTO member_requests (id, family, asked_by, name, title, household, note, status, created_at)'
                ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (request_id, family, asked_by, name.strip(), _optional(title, '稱呼', 20),
                 household.strip() if household else None, _optional(note, '備註', MAX_NOTE), PENDING, self._clock()))
        return self.get(request_id)

    def get(self, request_id):
        with self._lock:
            row = self._db.execute('SELECT * FROM member_requests WHERE id = ?', (request_id,)).fetchone()
        return _request(row) if row else None

    def of_family(self, family, viewer):
        """A family's requests, newest first. The member who asked gets the invite code of an approved one,
        once: it is forgotten after that."""
        with self._lock:
            rows = self._db.execute('SELECT * FROM member_requests WHERE family = ? ORDER BY created_at DESC',
                                    (family,)).fetchall()
            listed = []
            for row in rows:
                item = _request(row).to_json()
                if row['asked_by'] == viewer and row['invite_code']:
                    item['invite_code'], item['invite_expires_at'] = row['invite_code'], row['invite_expires_at']
                    self._db.execute('UPDATE member_requests SET invite_code = NULL WHERE id = ?', (row['id'],))
                listed.append(item)
        return listed

    def pending(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM member_requests WHERE status = ? ORDER BY created_at',
                                    (PENDING,)).fetchall()
        return [_request(row) for row in rows]

    def recent(self, limit=50):
        with self._lock:
            rows = self._db.execute('SELECT * FROM member_requests ORDER BY created_at DESC LIMIT ?', (limit,)).fetchall()
        return [_request(row) for row in rows]

    def decide(self, request_id, status, decided_by, *, reason=None, invite_code=None, invite_expires_at=None):
        with self._lock:
            done = self._db.execute(
                'UPDATE member_requests SET status = ?, reason = ?, decided_by = ?, decided_at = ?, invite_code = ?,'
                ' invite_expires_at = ? WHERE id = ? AND status = ?',
                (status, reason, decided_by, self._clock(), invite_code, invite_expires_at, request_id, PENDING)).rowcount
        if not done:
            raise RequestError('這筆申請不存在，或已經處理過了')
