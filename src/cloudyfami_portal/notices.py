"""Fixed sentences the platform itself leaves for a person to read on /home (2026-12-09, the user's decision on
ADR 0045). Today there is one: a family member declared one of their devices lost or stolen, left for the
family's host. The platform writes it when the declaration comes in, so a page or program that declares a
device lost cannot leave it out. A notice with no recipient (the family has no host, or the host declared)
is for the operator's console alone.

A notice is plain text the platform wrote, about the platform's own records: not a message between
clients, so it is not sealed and goes through none of their rules.
"""
import secrets

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY,
    recipient TEXT,
    family TEXT,
    about TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    read_at REAL
)
'''
DEVICE_LOST = 'device_lost'


def _notice(row):
    return {'id': row['id'], 'recipient': row['recipient'], 'family': row['family'], 'about': row['about'],
            'text': row['text'], 'created_at': row['created_at'], 'read': row['read_at'] is not None}


class Notices:
    def __init__(self, db, lock, clock):
        self._db, self._lock, self._clock = db, lock, clock
        with lock:
            db.execute(_SCHEMA)

    def leave(self, recipient, family, about, text):
        notice_id = secrets.token_hex(8)
        with self._lock:
            self._db.execute('INSERT INTO notices (id, recipient, family, about, text, created_at)'
                             ' VALUES (?, ?, ?, ?, ?, ?)', (notice_id, recipient, family, about, text, self._clock()))
            row = self._db.execute('SELECT * FROM notices WHERE id = ?', (notice_id,)).fetchone()
        return _notice(row)

    def of(self, recipient, limit=20):
        """`recipient`'s notices, unread first, newest first within each."""
        with self._lock:
            rows = self._db.execute('SELECT * FROM notices WHERE recipient = ? ORDER BY read_at IS NOT NULL,'
                                    ' created_at DESC LIMIT ?', (recipient, limit)).fetchall()
        return [_notice(row) for row in rows]

    def read(self, recipient, notice_id):
        with self._lock:
            self._db.execute('UPDATE notices SET read_at = COALESCE(read_at, ?) WHERE id = ? AND recipient = ?',
                             (self._clock(), notice_id, recipient))

    def recent(self, limit=50):
        with self._lock:
            rows = self._db.execute('SELECT * FROM notices ORDER BY created_at DESC LIMIT ?', (limit,)).fetchall()
        return [_notice(row) for row in rows]
