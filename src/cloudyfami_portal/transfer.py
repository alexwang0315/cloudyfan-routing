"""Large files: the sender uploads chunks to the portal's spool, the recipient gets a manifest message.

The manifest travels as an ordinary message of kind TRANSFER, so receipts, redelivery and expiry work
exactly as for any other message. The spool is freed once that message is settled.

Chunks are sealed end to end (#97). The portal sees only the public `Manifest`: sizes and hashes of the
sealed chunks, which it needs to manage its spool and check uploads. The file's name, its real size and
the hashes of its plaintext are a `FileInfo`, sealed inside the manifest's `sealed` field.
"""
import base64
import binascii
import dataclasses
import hashlib
import json
import math
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .envelope import Envelope, EnvelopeError, Kind, check_name
from .quota import check_spool
from .relay import Conflict, NotFound, State
from .sealing import CHUNK, MESSAGE, TAG_BYTES, SealError, header_aad, open_body, seal_body, seal_chunk

CHUNK_MIN = 64 * 1024
CHUNK_MAX = 8 * 1024 * 1024
SEALED_CHUNK_MAX = CHUNK_MAX + TAG_BYTES
DEFAULT_CHUNK = 1024 * 1024
DEFAULT_SPOOL_LIMIT = 2 * 1024**3
MAX_FILE_NAME_BYTES = 255


class TransferError(ValueError):
    pass


class StorageFull(TransferError):
    pass


class ChunkUnavailable(LookupError):
    pass


class FileChanged(TransferError):
    """The file changed after it was prepared for sending; send it again as a new transfer."""


def _is_sha256(text):
    return isinstance(text, str) and len(text) == 64 and all(ch in '0123456789abcdef' for ch in text)


class _Chunked:
    """`size` bytes cut into `chunk_size` pieces, with a sha256 of each piece and of the whole."""

    def _check_chunking(self, max_chunk):
        for field in ('size', 'chunk_size'):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TransferError(f'{field} must be a whole number')
        if self.size < 1:
            raise TransferError('size must be at least 1 byte')
        if not CHUNK_MIN <= self.chunk_size <= max_chunk:
            raise TransferError(f'chunk_size must be {CHUNK_MIN}..{max_chunk} bytes')
        if not isinstance(self.chunks, tuple) or len(self.chunks) != math.ceil(self.size / self.chunk_size):
            raise TransferError('chunk count does not match size and chunk_size')
        if not _is_sha256(self.sha256) or not all(_is_sha256(chunk) for chunk in self.chunks):
            raise TransferError('hashes must be lowercase hex sha256')

    @property
    def id(self):
        return self.transfer_id.hex()

    @property
    def chunk_count(self):
        return len(self.chunks)

    def chunk_length(self, index):
        if not 0 <= index < self.chunk_count:
            raise TransferError(f'chunk {index} is out of range')
        return min(self.chunk_size, self.size - index * self.chunk_size)

    def check_chunk(self, index, data):
        return len(data) == self.chunk_length(index) and hashlib.sha256(data).hexdigest() == self.chunks[index]


@dataclass(frozen=True)
class Manifest(_Chunked):
    """What the portal sees of a file: sizes and hashes of the sealed chunks, and `sealed`, a FileInfo
    sealed for the recipient, which the portal passes on untouched."""

    transfer_id: bytes
    sender: str
    recipient: str
    created_at: int
    size: int
    sha256: str
    chunk_size: int
    chunks: tuple
    sealed: bytes = b''

    def __post_init__(self):
        if not isinstance(self.transfer_id, bytes) or len(self.transfer_id) != 16:
            raise TransferError('transfer_id must be 16 bytes')
        check_name('sender', self.sender)
        check_name('recipient', self.recipient)
        if isinstance(self.created_at, bool) or not isinstance(self.created_at, int):
            raise TransferError('created_at must be a whole number')
        if not isinstance(self.sealed, bytes):
            raise TransferError('sealed must be bytes')
        self._check_chunking(SEALED_CHUNK_MAX)

    def to_json(self):
        return {
            'id': self.id, 'sender': self.sender, 'recipient': self.recipient, 'created_at': self.created_at,
            'size': self.size, 'sha256': self.sha256, 'chunk_size': self.chunk_size, 'chunks': list(self.chunks),
            'sealed': base64.b64encode(self.sealed).decode('ascii'),
        }

    def to_bytes(self):
        return json.dumps(self.to_json(), separators=(',', ':'), sort_keys=True).encode('utf-8')

    @classmethod
    def from_json(cls, data):
        try:
            return cls(bytes.fromhex(data['id']), data['sender'], data['recipient'], data['created_at'],
                       data['size'], data['sha256'], data['chunk_size'], tuple(data['chunks']),
                       base64.b64decode(data.get('sealed', ''), validate=True))
        except (TransferError, EnvelopeError):
            raise
        except (KeyError, TypeError, ValueError, binascii.Error) as error:
            raise TransferError(f'malformed manifest: {error}') from error

    def envelope(self):
        return Envelope(self.transfer_id, self.sender, self.recipient, self.created_at, Kind.TRANSFER,
                        self.to_bytes())

    @classmethod
    def from_envelope(cls, envelope):
        """The manifest a transfer message carries. Its key and sealed details are looked up by the
        manifest's sender, so a manifest that names other parties or another time than its message
        header is refused: otherwise a file sealed by one client could be delivered as another's."""
        if envelope.kind is not Kind.TRANSFER:
            raise TransferError('message is not a file transfer')
        try:
            data = json.loads(envelope.body)
        except ValueError as error:
            raise TransferError('transfer manifest is not JSON') from error
        manifest = cls.from_json(data)
        if (manifest.transfer_id, manifest.sender, manifest.recipient, manifest.created_at) != \
                (envelope.message_id, envelope.sender, envelope.recipient, envelope.created_at):
            raise TransferError('manifest does not match its message header')
        return manifest


@dataclass(frozen=True)
class FileInfo(_Chunked):
    """What only the sender and the recipient know of a file: its name, real size and plaintext hashes."""

    transfer_id: bytes
    name: str
    size: int
    sha256: str
    chunk_size: int
    chunks: tuple

    def __post_init__(self):
        if not isinstance(self.name, str) or len(self.name.encode('utf-8')) > MAX_FILE_NAME_BYTES \
                or self.name in ('.', '..') or any(ch in self.name for ch in '/\\\0'):
            raise TransferError(f'file name must be a plain name of at most {MAX_FILE_NAME_BYTES} bytes')
        self._check_chunking(CHUNK_MAX)

    def fits(self, manifest):
        """Whether `manifest` describes exactly this file's chunks once each is sealed."""
        return manifest.transfer_id == self.transfer_id and manifest.chunk_count == self.chunk_count \
            and manifest.chunk_size == self.chunk_size + TAG_BYTES \
            and manifest.size == self.size + TAG_BYTES * self.chunk_count

    def to_bytes(self):
        return json.dumps({'name': self.name, 'size': self.size, 'sha256': self.sha256, 'chunk_size': self.chunk_size,
                           'chunks': list(self.chunks)}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    @classmethod
    def from_bytes(cls, transfer_id, raw):
        try:
            data = json.loads(raw)
            return cls(transfer_id, data['name'], data['size'], data['sha256'], data['chunk_size'],
                       tuple(data['chunks']))
        except TransferError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise TransferError(f'malformed file details: {error}') from error


def seal_file(pair, path, sender, recipient, *, chunk_size=DEFAULT_CHUNK, clock=time.time):
    """Seal the file at `path` for the peer in `pair`: the manifest to send, and its FileInfo."""
    transfer_id, created_at = os.urandom(16), int(clock())
    chunk_key = pair.key(transfer_id, CHUNK)
    plain, sealed = hashlib.sha256(), hashlib.sha256()
    plain_chunks, sealed_chunks, size = [], [], 0
    with open(path, 'rb') as source:
        while piece := source.read(chunk_size):
            box = seal_chunk(chunk_key, transfer_id, len(plain_chunks), piece)
            plain.update(piece)
            sealed.update(box)
            plain_chunks.append(hashlib.sha256(piece).hexdigest())
            sealed_chunks.append(hashlib.sha256(box).hexdigest())
            size += len(piece)
    info = FileInfo(transfer_id, Path(path).name, size, plain.hexdigest(), chunk_size, tuple(plain_chunks))
    aad = header_aad(transfer_id, sender, recipient, created_at, Kind.TRANSFER)
    manifest = Manifest(transfer_id, sender, recipient, created_at, size + TAG_BYTES * len(sealed_chunks),
                        sealed.hexdigest(), chunk_size + TAG_BYTES, tuple(sealed_chunks),
                        seal_body(pair.key(transfer_id, MESSAGE), aad, info.to_bytes()))
    return manifest, info


def open_file_info(pairs, manifest):
    """The FileInfo sealed in `manifest`, and the first of `pairs` that opened it."""
    aad = header_aad(manifest.transfer_id, manifest.sender, manifest.recipient, manifest.created_at,
                     Kind.TRANSFER)
    for pair in pairs:
        try:
            raw = open_body(pair.key(manifest.transfer_id, MESSAGE), aad, manifest.sealed)
        except SealError:
            continue
        info = FileInfo.from_bytes(manifest.transfer_id, raw)
        if not info.fits(manifest):
            raise SealError(f'the sealed details of file {manifest.id} do not match its manifest')
        return info, pair
    raise SealError(f'file {manifest.id} from {manifest.sender} does not open with its pinned key')


_LIVE = ('uploading', 'queued')
_SETTLED = {State.ACKED: 'done', State.EXPIRED: 'expired', State.FAILED: 'failed'}


class Transfers:
    """The portal's spool of chunks, bounded by `limit` bytes across unfinished transfers."""

    def __init__(self, relay, spool_dir, *, limit=DEFAULT_SPOOL_LIMIT):
        self._relay = relay
        self._spool = Path(spool_dir)
        self._spool.mkdir(parents=True, exist_ok=True)
        self.limit = limit
        relay.settle_listeners.append(self._settled)
        self._keep_only_a_hash_of_the_manifest()

    def create(self, manifest, link, *, quota=None):
        """Register a transfer and reserve spool space. Registering it again reports what is missing.

        With `quota`, the sender's `Quota` (#105): the spool its transfers on their way may hold, checked
        in the same transaction that reserves it, so two at once cannot both slip under it."""
        full = None
        with self._relay.transaction() as db:
            self._expire_stale(db)
            row = db.execute('SELECT * FROM transfers WHERE transfer_id = ?', (manifest.transfer_id,)).fetchone()
            if row is not None and not _same_manifest(bytes(row['manifest']), manifest):
                raise Conflict(f'transfer {manifest.id} already exists with a different manifest')
            if quota is not None and (row is None or row['state'] == 'rejected'):
                check_spool(manifest.sender, self._in_use(db, manifest.sender), manifest.size, quota)
            if row is None or row['state'] == 'rejected':
                used = db.execute(
                    f'SELECT COALESCE(SUM(size), 0) FROM transfers WHERE state IN ({",".join("?" * len(_LIVE))})',
                    _LIVE).fetchone()[0]
                if used + manifest.size > self.limit:
                    full = (f'needs {manifest.size} bytes of spool, {max(0, self.limit - used)} of '
                            f'{self.limit} free')
                    state = 'rejected'
                else:
                    state = 'uploading'
                db.execute(
                    'INSERT INTO transfers (transfer_id, manifest, size, chunk_count, state, reason, started_at)'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (transfer_id) DO UPDATE SET manifest = excluded.manifest,'
                    ' state = excluded.state, reason = excluded.reason, started_at = excluded.started_at',
                    (manifest.transfer_id, manifest.to_bytes(), manifest.size, manifest.chunk_count, state, full,
                     self._relay.now))
                if state == 'uploading':
                    db.executemany(
                        'INSERT OR IGNORE INTO transfer_chunks (transfer_id, idx) VALUES (?, ?)',
                        [(manifest.transfer_id, index) for index in range(manifest.chunk_count)])
        if full:
            raise StorageFull(full)
        self._ensure_announced(manifest, link)
        return self.record(manifest.transfer_id)

    def put_chunk(self, transfer_id, index, data, link):
        manifest, state = self._manifest(transfer_id)
        if state != 'uploading':
            if state == 'queued':
                with self._relay.transaction() as db:
                    db.execute('UPDATE transfers SET uploads = uploads + 1 WHERE transfer_id = ?', (transfer_id,))
                return self.record(transfer_id)
            raise TransferError(f'transfer {transfer_id.hex()} is {state}, not accepting chunks')
        if not manifest.check_chunk(index, data):
            with self._relay.transaction() as db:
                db.execute('UPDATE transfers SET upload_rejects = upload_rejects + 1 WHERE transfer_id = ?',
                           (transfer_id,))
            raise TransferError(f'chunk {index} does not match its size or sha256')
        folder = self._spool / transfer_id.hex()
        folder.mkdir(exist_ok=True)
        staging = folder / f'{index}.part'
        staging.write_bytes(data)
        staging.replace(folder / str(index))
        complete = False
        with self._relay.transaction() as db:
            db.execute('UPDATE transfer_chunks SET present = 1 WHERE transfer_id = ? AND idx = ?',
                       (transfer_id, index))
            db.execute('UPDATE transfers SET uploads = uploads + 1 WHERE transfer_id = ?', (transfer_id,))
            missing = db.execute('SELECT COUNT(*) FROM transfer_chunks WHERE transfer_id = ? AND present = 0',
                                 (transfer_id,)).fetchone()[0]
            if missing == 0:
                if self._whole_matches(manifest):
                    complete = db.execute(
                        "UPDATE transfers SET state = 'queued', uploaded_at = ? WHERE transfer_id = ?"
                        " AND state = 'uploading'", (self._relay.now, transfer_id)).rowcount == 1
                else:
                    db.execute("UPDATE transfers SET state = 'failed', reason = ?, finished_at = ?"
                               " WHERE transfer_id = ?", ('whole file does not match its sha256', self._relay.now,
                                                          transfer_id))
                    shutil.rmtree(folder, ignore_errors=True)
        if complete:
            self._relay.submit(manifest.envelope(), link)
        return self.record(transfer_id)

    def get_chunk(self, transfer_id, index):
        manifest, state = self._manifest(transfer_id)
        if state != 'queued':
            raise ChunkUnavailable(f'transfer {transfer_id.hex()} is {state}')
        manifest.chunk_length(index)
        try:
            data = (self._spool / transfer_id.hex() / str(index)).read_bytes()
        except FileNotFoundError:
            data = None
        with self._relay.transaction() as db:
            if data is None or not manifest.check_chunk(index, data):
                db.execute('UPDATE transfer_chunks SET present = 0 WHERE transfer_id = ? AND idx = ?',
                           (transfer_id, index))
                db.execute("UPDATE transfers SET state = 'uploading' WHERE transfer_id = ?", (transfer_id,))
                damaged = True
            else:
                db.execute('UPDATE transfers SET downloads = downloads + 1 WHERE transfer_id = ?', (transfer_id,))
                damaged = False
        if damaged:
            raise ChunkUnavailable(f'chunk {index} is damaged on the portal and must be uploaded again')
        return data

    def record(self, transfer_id):
        with self._relay.transaction() as db:
            self._expire_stale(db)
            row = db.execute('SELECT * FROM transfers WHERE transfer_id = ?', (transfer_id,)).fetchone()
            if row is None:
                raise NotFound(f'no transfer {transfer_id.hex()}')
            missing = [item[0] for item in db.execute(
                'SELECT idx FROM transfer_chunks WHERE transfer_id = ? AND present = 0 ORDER BY idx',
                (transfer_id,))]
        return _record(row, missing)

    def list(self, limit=100):
        with self._relay.transaction() as db:
            rows = db.execute('SELECT * FROM transfers ORDER BY started_at DESC LIMIT ?', (limit,)).fetchall()
        return [_record(row, None) for row in reversed(rows)]

    def prune(self, retention):
        """Forget finished transfers older than `retention` seconds, and spool folders nothing owns.

        A folder is only removed once it is that old too, so an upload that just started is safe.
        Returns how many transfers were forgotten.
        """
        cutoff = self._relay.now - retention
        with self._relay.transaction() as db:
            rows = db.execute(
                f'SELECT transfer_id FROM transfers WHERE state NOT IN ({",".join("?" * len(_LIVE))})'
                ' AND COALESCE(finished_at, started_at) <= ?', (*_LIVE, cutoff)).fetchall()
            ids = [(row['transfer_id'],) for row in rows]
            db.executemany('DELETE FROM transfer_chunks WHERE transfer_id = ?', ids)
            db.executemany('DELETE FROM transfers WHERE transfer_id = ?', ids)
            live = {bytes(row['transfer_id']).hex() for row in db.execute(
                f'SELECT transfer_id FROM transfers WHERE state IN ({",".join("?" * len(_LIVE))})', _LIVE)}
        folder_cutoff = time.time() - retention  # folder times are wall-clock times
        for folder in self._spool.iterdir():
            if folder.name not in live and folder.stat().st_mtime <= folder_cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        return len(ids)

    def manifest(self, transfer_id):
        return self._manifest(transfer_id)[0]

    def _manifest(self, transfer_id):
        with self._relay.transaction() as db:
            self._expire_stale(db)
            row = db.execute('SELECT manifest, state FROM transfers WHERE transfer_id = ?',
                             (transfer_id,)).fetchone()
        if row is None:
            raise NotFound(f'no transfer {transfer_id.hex()}')
        return Manifest.from_json(json.loads(row['manifest'])), row['state']

    def _ensure_announced(self, manifest, link):
        """Recover from a crash between finishing the upload and queuing the manifest message."""
        with self._relay.transaction() as db:
            state = db.execute('SELECT state FROM transfers WHERE transfer_id = ?',
                               (manifest.transfer_id,)).fetchone()['state']
        if state == 'queued' and not self._relay.exists(manifest.transfer_id):
            self._relay.submit(manifest.envelope(), link)

    def _whole_matches(self, manifest):
        whole = hashlib.sha256()
        folder = self._spool / manifest.id
        for index in range(manifest.chunk_count):
            whole.update((folder / str(index)).read_bytes())
        return whole.hexdigest() == manifest.sha256

    def _expire_stale(self, db):
        stale = db.execute("SELECT transfer_id FROM transfers WHERE state = 'uploading' AND started_at + ? <= ?",
                           (self._relay.policy.ttl, self._relay.now)).fetchall()
        for row in stale:
            db.execute("UPDATE transfers SET state = 'expired', reason = ?, finished_at = ? WHERE transfer_id = ?",
                       ('upload did not finish in time', self._relay.now, row['transfer_id']))
            shutil.rmtree(self._spool / bytes(row['transfer_id']).hex(), ignore_errors=True)

    def _settled(self, message_id, state):
        with self._relay.transaction() as db:
            changed = db.execute(
                f'UPDATE transfers SET state = ?, finished_at = ? WHERE transfer_id = ?'
                f' AND state IN ({",".join("?" * len(_LIVE))})',
                (_SETTLED[state], self._relay.now, message_id, *_LIVE)).rowcount
        if changed:
            self._keep_only_a_hash_of_the_manifest(message_id)
            shutil.rmtree(self._spool / message_id.hex(), ignore_errors=True)

    def accepted(self, transfer_id):
        """Whether this transfer was registered before and not rejected for lack of space."""
        with self._relay.transaction() as db:
            return db.execute("SELECT 1 FROM transfers WHERE transfer_id = ? AND state != 'rejected'",
                              (transfer_id,)).fetchone() is not None

    def in_use(self, sender):
        """Bytes of spool held by `sender`'s transfers still on their way."""
        with self._relay.transaction() as db:
            return self._in_use(db, sender)

    @staticmethod
    def _in_use(db, sender):
        rows = db.execute(f'SELECT manifest, size FROM transfers WHERE state IN ({",".join("?" * len(_LIVE))})',
                          _LIVE).fetchall()
        return sum(row['size'] for row in rows if json.loads(row['manifest'])['sender'] == sender)

    def clear_finished_details(self):
        """Replace the sealed file details of every finished transfer, however it ended, by their hash."""
        self._keep_only_a_hash_of_the_manifest()

    def _keep_only_a_hash_of_the_manifest(self, transfer_id=None):
        """A finished transfer keeps its manifest with the sealed file details replaced by their hash:
        those are content, gone once the transfer is over (#101). Who sent it to whom stays, and the
        hash still tells a resent manifest from a different one. With no `transfer_id`, every finished
        transfer."""
        query = f'SELECT transfer_id, manifest FROM transfers WHERE state NOT IN ({",".join("?" * len(_LIVE))})'
        args = _LIVE
        if transfer_id is not None:
            query, args = query + ' AND transfer_id = ?', (*_LIVE, transfer_id)
        with self._relay.transaction() as db:
            for row in db.execute(query, args).fetchall():
                manifest = Manifest.from_json(json.loads(row['manifest']))
                if len(manifest.sealed) != _DIGEST_BYTES:
                    db.execute('UPDATE transfers SET manifest = ? WHERE transfer_id = ?',
                               (_without_sealed(manifest).to_bytes(), row['transfer_id']))


_DIGEST_BYTES = 32


def _without_sealed(manifest):
    return dataclasses.replace(manifest, sealed=hashlib.sha256(manifest.sealed).digest())


def _same_manifest(stored, manifest):
    """Whether `stored` is `manifest`, or `manifest` after its transfer finished (`_without_sealed`)."""
    return stored in (manifest.to_bytes(), _without_sealed(manifest).to_bytes())


def _record(row, missing):
    record = {
        'id': bytes(row['transfer_id']).hex(), 'state': row['state'], 'reason': row['reason'],
        'size': row['size'], 'chunks': row['chunk_count'], 'uploads': row['uploads'],
        'upload_rejects': row['upload_rejects'], 'downloads': row['downloads'],
        'retransmissions': max(0, row['uploads'] - row['chunk_count']) + row['upload_rejects']
        + max(0, row['downloads'] - row['chunk_count']),
        'started_at': row['started_at'], 'uploaded_at': row['uploaded_at'], 'finished_at': row['finished_at'],
        'upload_seconds': None if row['uploaded_at'] is None else row['uploaded_at'] - row['started_at'],
    }
    if missing is not None:
        record['missing'] = missing
    return record
