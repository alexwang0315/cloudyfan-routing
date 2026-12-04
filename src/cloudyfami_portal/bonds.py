"""Family bonds (ADR 0045, 2026-12-04: a person can belong to two families when the couple opens the bond
between them, by both their consent, and can break it).

A member of one family asks a member of another (typically a couple) to bond their families; once that
member accepts, the two families reach each other as one: members message each other and use each
other's HCAs. Bonds do not chain: A–B and B–C do not join A and C. Either of the two who made a bond, or
the operator, can break it at once. Every ask, acceptance, refusal and break is logged and kept.
"""
import secrets
from dataclasses import dataclass

_SCHEMA = ('''
CREATE TABLE IF NOT EXISTS bonds (
    id TEXT PRIMARY KEY,
    family_a TEXT NOT NULL,
    family_b TEXT NOT NULL,
    asked_by TEXT NOT NULL,
    invited TEXT NOT NULL,
    asked_at REAL NOT NULL,
    accepted_at REAL,
    ended_by TEXT,
    ended_at REAL,
    state TEXT NOT NULL
)
''', '''
CREATE TABLE IF NOT EXISTS bond_log (
    bond_id TEXT NOT NULL,
    event TEXT NOT NULL,
    by TEXT NOT NULL,
    at REAL NOT NULL
)
''')
ASKED, BONDED, DECLINED, BROKEN = 'asked', 'bonded', 'declined', 'broken'


class BondError(ValueError):
    pass


@dataclass(frozen=True)
class Bond:
    id: str
    family_a: str
    family_b: str
    asked_by: str
    invited: str
    asked_at: float
    accepted_at: float | None
    ended_by: str | None
    ended_at: float | None
    state: str

    def other(self, family):
        return self.family_b if family == self.family_a else self.family_a

    def to_json(self):
        return {'id': self.id, 'families': [self.family_a, self.family_b], 'asked_by': self.asked_by,
                'invited': self.invited, 'asked_at': self.asked_at, 'accepted_at': self.accepted_at,
                'ended_by': self.ended_by, 'ended_at': self.ended_at, 'state': self.state}


def _bond(row):
    return Bond(row['id'], row['family_a'], row['family_b'], row['asked_by'], row['invited'], row['asked_at'],
                row['accepted_at'], row['ended_by'], row['ended_at'], row['state'])


class Bonds:
    def __init__(self, db, lock, clock):
        self._db, self._lock, self._clock = db, lock, clock
        with lock:
            for statement in _SCHEMA:
                db.execute(statement)

    def ask(self, asker, asker_family, invited, invited_family):
        if asker_family is None or invited_family is None:
            raise BondError('兩個人都要各自屬於一個家族，才能建立家族紐帶')
        if asker_family == invited_family:
            raise BondError(f'{invited} 和你同一個家族，本來就互通')
        with self._lock:
            live = self._db.execute(
                'SELECT 1 FROM bonds WHERE state IN (?, ?) AND ((family_a = ? AND family_b = ?) OR (family_a = ? AND'
                ' family_b = ?))', (ASKED, BONDED, asker_family, invited_family, invited_family, asker_family)).fetchone()
            if live:
                raise BondError('這兩個家族已經有紐帶，或已經有一個邀請在等回覆')
            bond_id = secrets.token_hex(8)
            self._db.execute('INSERT INTO bonds (id, family_a, family_b, asked_by, invited, asked_at, state)'
                             ' VALUES (?, ?, ?, ?, ?, ?, ?)',
                             (bond_id, asker_family, invited_family, asker, invited, self._clock(), ASKED))
            self._log(bond_id, ASKED, asker)
        return self.get(bond_id)

    def answer(self, bond_id, member, accept):
        bond = self.get(bond_id)
        if bond is None or bond.state != ASKED or bond.invited != member:
            raise BondError('找不到給你的這個紐帶邀請，或它已經處理過了')
        state = BONDED if accept else DECLINED
        with self._lock:
            done = self._db.execute(
                'UPDATE bonds SET state = ?, accepted_at = ?, ended_at = ?, ended_by = ? WHERE id = ? AND state = ?',
                (state, self._clock() if accept else None, None if accept else self._clock(),
                 None if accept else member, bond_id, ASKED)).rowcount
            if done:
                self._log(bond_id, 'accepted' if accept else DECLINED, member)
        if not done:
            raise BondError('這個邀請已經處理過了')
        return self.get(bond_id)

    def end(self, bond_id, by, *, operator=False):
        """Break a bond (or withdraw an ask): only the two who made it, or the operator."""
        bond = self.get(bond_id)
        if bond is None or bond.state not in (ASKED, BONDED):
            raise BondError('沒有這條紐帶，或它已經斷開了')
        if not operator and by not in (bond.asked_by, bond.invited):
            raise BondError('只有建立這條紐帶的兩個人，或 Cloudyfami 營運端，能斷開它')
        with self._lock:
            done = self._db.execute('UPDATE bonds SET state = ?, ended_by = ?, ended_at = ? WHERE id = ? AND state IN (?, ?)',
                                    (BROKEN, by, self._clock(), bond_id, ASKED, BONDED)).rowcount
            if done:
                self._log(bond_id, BROKEN, by)
        if not done:
            raise BondError('沒有這條紐帶，或它已經斷開了')
        return self.get(bond_id)

    def get(self, bond_id):
        with self._lock:
            row = self._db.execute('SELECT * FROM bonds WHERE id = ?', (bond_id,)).fetchone()
        return _bond(row) if row else None

    def of_family(self, family):
        """Every bond and ask a family is part of, newest first."""
        with self._lock:
            rows = self._db.execute('SELECT * FROM bonds WHERE family_a = ? OR family_b = ? ORDER BY asked_at DESC',
                                    (family, family)).fetchall()
        return [_bond(row) for row in rows]

    def bonded(self, family):
        """The families bonded with `family` now."""
        if family is None:
            return set()
        return {bond.other(family) for bond in self.of_family(family) if bond.state == BONDED}

    def everything(self):
        with self._lock:
            rows = self._db.execute('SELECT * FROM bonds ORDER BY asked_at DESC').fetchall()
        return [_bond(row) for row in rows]

    def log(self, bond_id):
        with self._lock:
            rows = self._db.execute('SELECT event, by, at FROM bond_log WHERE bond_id = ? ORDER BY at',
                                    (bond_id,)).fetchall()
        return [dict(row) for row in rows]

    def _log(self, bond_id, event, by):
        self._db.execute('INSERT INTO bond_log (bond_id, event, by, at) VALUES (?, ?, ?, ?)',
                         (bond_id, event, by, self._clock()))
