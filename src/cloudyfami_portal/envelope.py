"""The message envelope, with one full form (JSON) and one compact form (a single LoRa packet).

An envelope may carry a label (#99, ADR 0039 decision 2, rules 3 and 5): the data category of what it
holds and, for what a household's HCA sends, where that came from. A label exists in the clear only at
the two ends: `sealing.seal` puts it inside the ciphertext in its coded form, `Label.to_bytes`, so the
full and the compact form both carry it there and the platform never sees it. Neither form has a place
for a label in the clear: `to_json` and `to_compact` refuse an envelope still holding one, and
`from_json` refuses JSON that names one, so no one on the way can add a label either."""
import base64
import hashlib
import os
import struct
import time
from dataclasses import dataclass
from enum import Enum

COMPACT_MAX_BYTES = 200
COMPACT_VERSION = 1
MAX_NAME_BYTES = 32
_HASH_PREFIX = 4
_FIXED = struct.Struct('>B16sIB')
MAX_VERSION_BYTES = 32


class EnvelopeError(ValueError):
    pass


class TooLargeForCompact(EnvelopeError):
    pass


class Kind(Enum):
    TEXT = 1
    SIGNAL = 2
    FILE = 3
    TRANSFER = 4
    RECEIPT = 5


class Category(Enum):
    """What kind of data a message holds. Q46 keeps raw radar data, images and photos, person
    fingerprints, raw daily movement and what HCA sends to or gets from a model off the platform: they
    have no category here, so no label can name them."""
    GENERAL = 1
    DEVICE_STATUS = 2
    EVENT_SUMMARY = 3
    MANUAL_ENTRY = 4
    SHORT_SIGNAL = 5


class Source(Enum):
    """Where what a message says came from. A recipient must not use INFERRED as fact."""
    SENSED = 1
    STATED = 2
    INFERRED = 3


FILE_KINDS = frozenset({Kind.FILE, Kind.TRANSFER})


def _enum_named(enum, text):
    if not isinstance(text, str):
        raise EnvelopeError(f'{enum.__name__.lower()} must be text')
    try:
        return enum[text.upper()]
    except KeyError:
        raise EnvelopeError(f'no {enum.__name__.lower()} called {text!r}') from None


def _enum_coded(enum, code):
    try:
        return enum(code)
    except ValueError:
        raise EnvelopeError(f'no {enum.__name__.lower()} with code {code}') from None


@dataclass(frozen=True)
class Provenance:
    source: Source
    generated_at: int
    version: str

    def __post_init__(self):
        if not isinstance(self.source, Source):
            raise EnvelopeError('source must be a Source')
        if isinstance(self.generated_at, bool) or not isinstance(self.generated_at, int) \
                or not 0 <= self.generated_at < 2**32:
            raise EnvelopeError('generated_at must be whole seconds since the epoch')
        if not isinstance(self.version, str) or not 1 <= len(self.version.encode('utf-8')) <= MAX_VERSION_BYTES:
            raise EnvelopeError(f'version must be 1..{MAX_VERSION_BYTES} bytes of text')

    def to_json(self):
        return {'source': self.source.name.lower(), 'generated_at': self.generated_at, 'version': self.version}

    @classmethod
    def from_json(cls, data):
        if not isinstance(data, dict):
            raise EnvelopeError('provenance must be a JSON object')
        try:
            return cls(_enum_named(Source, data['source']), data['generated_at'], data['version'])
        except KeyError as error:
            raise EnvelopeError(f'provenance lacks {error}') from None


@dataclass(frozen=True)
class Label:
    category: Category
    provenance: Provenance | None = None

    def __post_init__(self):
        if not isinstance(self.category, Category):
            raise EnvelopeError('category must be a Category')
        if self.provenance is not None and not isinstance(self.provenance, Provenance):
            raise EnvelopeError('provenance must be a Provenance')

    def to_json(self):
        return {'category': self.category.name.lower(),
                'provenance': self.provenance.to_json() if self.provenance else None}

    @classmethod
    def from_json(cls, data):
        if not isinstance(data, dict) or 'category' not in data:
            raise EnvelopeError('label must be a JSON object with a category')
        provenance = data.get('provenance')
        return cls(_enum_named(Category, data['category']),
                   None if provenance is None else Provenance.from_json(provenance))

    @staticmethod
    def to_bytes(label):
        """category code (1), 0 for no label | source code (1), 0 for no provenance
        | generated_at (4) | version length (1) | version. Each part only if the one before is not 0."""
        if label is None:
            return b'\0'
        if label.provenance is None:
            return bytes([label.category.value, 0])
        provenance = label.provenance
        version = provenance.version.encode('utf-8')
        return bytes([label.category.value, provenance.source.value]) \
            + struct.pack('>I', provenance.generated_at) + bytes([len(version)]) + version

    @staticmethod
    def read(data, at=0):
        """The label (or None) written by `to_bytes` at `data[at:]`, and where it ends."""
        try:
            if data[at] == 0:
                return None, at + 1
            category = _enum_coded(Category, data[at])
            if data[at + 1] == 0:
                return Label(category), at + 2
            source = _enum_coded(Source, data[at + 1])
            (generated_at,) = struct.unpack_from('>I', data, at + 2)
            length = data[at + 6]
            version = data[at + 7:at + 7 + length]
            if len(version) != length:
                raise EnvelopeError('label is truncated')
            return Label(category, Provenance(source, generated_at, version.decode('utf-8'))), at + 7 + length
        except (IndexError, struct.error, UnicodeDecodeError) as error:
            raise EnvelopeError(f'malformed label: {error}') from error


def hca_defect(kind, label):
    """Why a message from a household's HCA must not be used, or None if it may (rules 3 and 5)."""
    if kind is Kind.RECEIPT:
        return None
    if kind in FILE_KINDS:
        return 'HCA 不能送檔案類訊息'
    if label is None:
        return 'HCA 送出的訊息缺資料類別與來源標示，不合格'
    if label.provenance is None:
        return 'HCA 送出的訊息缺來源標示，不合格'
    return None


def check_name(field, value):
    if not isinstance(value, str):
        raise EnvelopeError(f'{field} must be text')
    raw = value.encode('utf-8')
    if not 1 <= len(raw) <= MAX_NAME_BYTES:
        raise EnvelopeError(f'{field} must be 1..{MAX_NAME_BYTES} bytes')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value) or '/' in value:
        raise EnvelopeError(f'{field} must not contain control characters or "/"')
    return raw


@dataclass(frozen=True)
class Envelope:
    message_id: bytes
    sender: str
    recipient: str
    created_at: int
    kind: Kind
    body: bytes
    label: Label | None = None

    def __post_init__(self):
        if not isinstance(self.message_id, bytes) or len(self.message_id) != 16:
            raise EnvelopeError('message_id must be 16 bytes')
        check_name('sender', self.sender)
        check_name('recipient', self.recipient)
        if isinstance(self.created_at, bool) or not isinstance(self.created_at, int) \
                or not 0 <= self.created_at < 2**32:
            raise EnvelopeError('created_at must be whole seconds since the epoch')
        if not isinstance(self.kind, Kind):
            raise EnvelopeError('kind must be a Kind')
        if not isinstance(self.body, bytes):
            raise EnvelopeError('body must be bytes')
        if self.label is not None and not isinstance(self.label, Label):
            raise EnvelopeError('label must be a Label')

    @classmethod
    def new(cls, sender, recipient, body, kind=Kind.TEXT, *, label=None, clock=time.time):
        if isinstance(body, str):
            body = body.encode('utf-8')
        return cls(os.urandom(16), sender, recipient, int(clock()), kind, body, label)

    @classmethod
    def reply_to(cls, original_id, sender, recipient, body, kind=Kind.TEXT, *, label=None, clock=time.time):
        """A reply whose id depends only on what it answers, so sending it again keeps one copy."""
        if isinstance(body, str):
            body = body.encode('utf-8')
        key = b'\0'.join((b'cloudyfami-reply', original_id, check_name('sender', sender),
                          check_name('recipient', recipient)))
        return cls(hashlib.sha256(key).digest()[:16], sender, recipient, int(clock()), kind, body, label)

    @property
    def id(self):
        return self.message_id.hex()

    @property
    def size(self):
        return len(self.body)

    @property
    def sha256(self):
        return hashlib.sha256(self.body).hexdigest()

    def _check_sealed_label(self):
        if self.label is not None:
            raise EnvelopeError('seal the envelope first: a label travels only inside the sealed body')

    def to_json(self):
        self._check_sealed_label()
        return {
            'id': self.id, 'sender': self.sender, 'recipient': self.recipient,
            'created_at': self.created_at, 'kind': self.kind.name.lower(),
            'body': base64.b64encode(self.body).decode('ascii'),
            'size': self.size, 'sha256': self.sha256,
        }

    @classmethod
    def from_json(cls, data):
        if not isinstance(data, dict):
            raise EnvelopeError('envelope must be a JSON object')
        try:
            message_id = bytes.fromhex(data['id'])
            body = base64.b64decode(data['body'], validate=True)
            kind = Kind[data['kind'].upper()]
            if 'label' in data:
                raise EnvelopeError('a label travels only inside the sealed body, never in the clear')
            envelope = cls(message_id, data['sender'], data['recipient'], data['created_at'], kind, body)
        except EnvelopeError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise EnvelopeError(f'malformed envelope: {error}') from error
        if data.get('size') != envelope.size or data.get('sha256') != envelope.sha256:
            raise EnvelopeError('size or sha256 does not match the body')
        return envelope

    def to_compact(self, limit=COMPACT_MAX_BYTES):
        """Binary form for narrow links. `limit=None` lifts the single-packet limit for segmenting."""
        self._check_sealed_label()
        sender = check_name('sender', self.sender)
        recipient = check_name('recipient', self.recipient)
        packet = b''.join((
            _FIXED.pack(COMPACT_VERSION, self.message_id, self.created_at, self.kind.value),
            bytes([len(sender)]), sender, bytes([len(recipient)]), recipient,
            hashlib.sha256(self.body).digest()[:_HASH_PREFIX], self.body,
        ))
        if limit is not None and len(packet) > limit:
            raise TooLargeForCompact(f'compact form is {len(packet)} bytes, limit {limit}')
        return packet

    @classmethod
    def from_compact(cls, packet, limit=COMPACT_MAX_BYTES):
        if not isinstance(packet, bytes) or (limit is not None and len(packet) > limit):
            raise EnvelopeError('compact packet must be bytes within the packet limit')
        try:
            version, message_id, created_at, kind = _FIXED.unpack_from(packet)
            if version != COMPACT_VERSION:
                raise EnvelopeError(f'unknown compact version {version}')
            at = _FIXED.size
            names = []
            for _ in range(2):
                length = packet[at]
                raw = packet[at + 1:at + 1 + length]
                if len(raw) != length:
                    raise EnvelopeError('compact packet is truncated')
                names.append(raw.decode('utf-8'))
                at += 1 + length
            digest = packet[at:at + _HASH_PREFIX]
            body = packet[at + _HASH_PREFIX:]
            if len(digest) != _HASH_PREFIX:
                raise EnvelopeError('compact packet is truncated')
            envelope = cls(message_id, names[0], names[1], created_at, Kind(kind), body)
        except EnvelopeError:
            raise
        except (struct.error, IndexError, ValueError) as error:
            raise EnvelopeError(f'malformed compact packet: {error}') from error
        if hashlib.sha256(body).digest()[:_HASH_PREFIX] != digest:
            raise EnvelopeError('compact packet body does not match its hash')
        return envelope
