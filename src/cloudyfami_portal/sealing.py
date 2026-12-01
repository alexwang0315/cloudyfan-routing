"""End-to-end sealing (#97): only the sender and the recipient can read a message, and the recipient
can tell it came from the sender and was not changed on the way.

Each client holds one long-term X25519 key. The key for one message comes from both parties' keys:

    key = HKDF-SHA256(ikm  = X25519(my private key, peer public key),
                      salt = message id (16 bytes),
                      info = b'cloudyfami-portal/v1/' + purpose + sender fingerprint + recipient fingerprint)

Only the two parties can compute it, so a message that opens was sealed by the named sender. A
fingerprint is the first 8 bytes of the sha256 of a raw public key. `purpose` is b'msg' for message
bodies and b'chunk' for file chunks.

A sealed body is VERSION | nonce (12) | AES-256-GCM ciphertext and tag (16), with the message header as
associated data, so a sealed body moved under another header does not open. What is sealed is the
envelope's label (`Label.to_bytes`, one 0 byte for none) and then its body, so the label reaches only
the recipient (#99). Version 2 added the label; a version 1 body is refused rather than read with its
first bytes taken for a label, so clients of the two versions refuse each other openly. The nonce is random: a
reply's id is derived from the message it answers, and a handler that runs again may seal different
text under that same id. Retries resend the envelope already sealed, byte for byte.

console.html implements the same layout with WebCrypto; tests/test_sealing.py pins both to one vector.
"""
import dataclasses
import hashlib
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .envelope import EnvelopeError, Kind, Label, check_name

VERSION = 2
NONCE_BYTES = 12
TAG_BYTES = 16
OVERHEAD = 1 + NONCE_BYTES + TAG_BYTES
KEY_BYTES = 32
FINGERPRINT_BYTES = 8
MESSAGE = b'msg'
CHUNK = b'chunk'
_INFO = b'cloudyfami-portal/v1/'


class SealError(ValueError):
    """A sealed body or chunk that does not open: altered, misaddressed, or not from the named sender."""


def fingerprint(public_key):
    return hashlib.sha256(public_key).digest()[:FINGERPRINT_BYTES]


def display_fingerprint(public_key):
    """What people compare by eye or read aloud: the first 16 bytes of the key's sha256 as hex, in
    groups of four. Longer than `fingerprint`, which only feeds the key derivation."""
    text = hashlib.sha256(public_key).hexdigest()[:32]
    return ' '.join(text[at:at + 4] for at in range(0, len(text), 4))


def public_bytes(private_key):
    return private_key.public_key().public_bytes_raw()


def parse_public_key(raw):
    if not isinstance(raw, bytes) or len(raw) != KEY_BYTES:
        raise SealError(f'a public key is {KEY_BYTES} raw bytes')
    return X25519PublicKey.from_public_bytes(raw)


@dataclasses.dataclass(frozen=True)
class Pair:
    """My private key and a peer's public key, for messages going one way between us."""

    private_key: X25519PrivateKey
    peer_public: bytes
    sending: bool

    def key(self, salt, purpose):
        mine = public_bytes(self.private_key)
        sender, recipient = (mine, self.peer_public) if self.sending else (self.peer_public, mine)
        try:
            shared = self.private_key.exchange(parse_public_key(self.peer_public))
        except ValueError as error:
            raise SealError(f'no shared key with this peer: {error}') from error
        info = _INFO + purpose + fingerprint(sender) + fingerprint(recipient)
        return HKDF(algorithm=hashes.SHA256(), length=KEY_BYTES, salt=salt, info=info).derive(shared)


def header_aad(message_id, sender, recipient, created_at, kind):
    """VERSION | id (16) | created_at (4) | kind (1) | sender length (1) | sender | recipient length (1) | recipient"""
    sender, recipient = check_name('sender', sender), check_name('recipient', recipient)
    return b''.join((struct.pack('>B16sIB', VERSION, message_id, created_at, kind.value),
                     bytes([len(sender)]), sender, bytes([len(recipient)]), recipient))


def seal_body(key, aad, plaintext, *, nonce=None):
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    return bytes([VERSION]) + nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def open_body(key, aad, sealed):
    if len(sealed) < OVERHEAD or sealed[0] != VERSION:
        raise SealError(f'not a sealed body of version {VERSION}')
    try:
        return AESGCM(key).decrypt(sealed[1:1 + NONCE_BYTES], sealed[1 + NONCE_BYTES:], aad)
    except InvalidTag as error:
        raise SealError('sealed body does not open') from error


def _chunk_nonce_and_aad(transfer_id, index):
    position = index.to_bytes(8, 'big')
    return bytes(4) + position, transfer_id + position


def seal_chunk(key, transfer_id, index, data):
    """Chunk `index` of a file: AES-256-GCM with nonce 4 zero bytes + index and aad transfer id + index,
    both as 8-byte big-endian. Sealing the same chunk again gives the same bytes, so an upload can
    resume; the sender checks a chunk against its plaintext hash first, so a nonce never covers two
    different plaintexts."""
    nonce, aad = _chunk_nonce_and_aad(transfer_id, index)
    return AESGCM(key).encrypt(nonce, data, aad)


def open_chunk(key, transfer_id, index, sealed):
    nonce, aad = _chunk_nonce_and_aad(transfer_id, index)
    try:
        return AESGCM(key).decrypt(nonce, sealed, aad)
    except InvalidTag as error:
        raise SealError(f'chunk {index} does not open') from error


def _aad(envelope):
    return header_aad(envelope.message_id, envelope.sender, envelope.recipient, envelope.created_at,
                      envelope.kind)


def seal(pair, envelope, *, nonce=None):
    """The same envelope with its label and body sealed for the peer. Receipts are never sealed."""
    if envelope.kind is Kind.RECEIPT:
        raise SealError('receipts are not sealed')
    plaintext = Label.to_bytes(envelope.label) + envelope.body
    body = seal_body(pair.key(envelope.message_id, MESSAGE), _aad(envelope), plaintext, nonce=nonce)
    return dataclasses.replace(envelope, body=body, label=None)


def open_sealed(pairs, envelope):
    """The envelope with its body opened by the first of `pairs` that opens it, and that pair."""
    for pair in pairs:
        try:
            plaintext = open_body(pair.key(envelope.message_id, MESSAGE), _aad(envelope), envelope.body)
        except SealError:
            continue
        try:
            label, at = Label.read(plaintext)
        except EnvelopeError as error:
            raise SealError(f'message {envelope.id} from {envelope.sender} opens but its label does not read: '
                            f'{error}') from error
        return dataclasses.replace(envelope, body=plaintext[at:], label=label), pair
    raise SealError(f'message {envelope.id} from {envelope.sender} does not open with its pinned key')
