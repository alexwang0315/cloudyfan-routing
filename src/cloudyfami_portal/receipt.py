"""Receipts and refusals, signed by the base that sends them (#109), so no one else can forge one.

A RECEIPT envelope goes from a message's recipient back to its sender. Its body:

    original message id (16) | outcome (1: b'A' acknowledged, b'R' refused) | digest (8) | Ed25519 signature (64)

The digest is of the original's kind and content, so a receipt answers that one message and not another
sent under the same id: someone who overheard an id cannot get the recipient's base to refuse a copy of
their own making and have that refusal fail the real message. The recipient's home base signs the
instance (research or not), the outcome, the original id, the digest and both names. Every base that
handles the receipt checks the signature with that base's public key, from its own configuration, and
drops a receipt that does not verify: it neither acts on it nor carries it on. A base that holds the
original also checks the digest against it.

A receipt's own id follows from its time and body (#110), so a genuine receipt cannot be sent again
under an id someone chose, such as a message's they overheard, to take that id on the air.

The signature is a whole Ed25519 one. A shorter code would need a key shared by the signer and every
base that checks it, and any of them could then forge. A receipt with two names of 32 bytes still fits
one LoRa packet.
"""
import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .envelope import Envelope, Kind

ID_BYTES = 16
DIGEST_BYTES = 8
SIGNATURE_BYTES = 64
PUBLIC_KEY_BYTES = 32
BODY_BYTES = ID_BYTES + 1 + DIGEST_BYTES + SIGNATURE_BYTES
ACKNOWLEDGED, REFUSED = b'A', b'R'
_DOMAIN = b'cloudyfami-receipt-v1\x00'


@dataclass(frozen=True)
class Receipt:
    original: bytes
    digest: bytes
    refused: bool


def digest(kind, sha256):
    """The digest of a message of `kind` whose body has the hex `sha256`."""
    return hashlib.sha256(bytes([kind.value]) + bytes.fromhex(sha256)).digest()[:DIGEST_BYTES]


def _signed(research, outcome, original, content, sender, recipient):
    names = b''.join(bytes([len(raw)]) + raw for raw in (sender.encode('utf-8'), recipient.encode('utf-8')))
    return _DOMAIN + bytes([int(research)]) + outcome + original + content + names


def receipt_id(created_at, data):
    return hashlib.sha256(b'cloudyfami-receipt-id\x00' + created_at.to_bytes(4, 'big') + data).digest()[:ID_BYTES]


def envelope(key, *, research, original, content, sender, recipient, refused=False, clock=time.time):
    """A receipt envelope, its id following from its time and body."""
    data = body(key, research=research, original=original, content=content, sender=sender, recipient=recipient,
                refused=refused)
    created_at = int(clock())
    return Envelope(receipt_id(created_at, data), sender, recipient, created_at, Kind.RECEIPT, data)


def body(key, *, research, original, content, sender, recipient, refused=False):
    """The body of a receipt from `sender` (the original's recipient) to `recipient` (its sender), for the
    original whose `digest` is `content`."""
    outcome = REFUSED if refused else ACKNOWLEDGED
    return original + outcome + content + key.sign(_signed(research, outcome, original, content, sender, recipient))


def read(receipt, public_keys, *, research):
    """The receipt in `receipt` if one of `public_keys` signed it for this kind of instance, else None."""
    data = receipt.body
    if receipt.kind is not Kind.RECEIPT or len(data) != BODY_BYTES \
            or receipt.message_id != receipt_id(receipt.created_at, data):
        return None
    at = ID_BYTES + 1 + DIGEST_BYTES
    original, outcome, content, signature = data[:ID_BYTES], data[ID_BYTES:ID_BYTES + 1], data[ID_BYTES + 1:at], data[at:]
    if outcome not in (ACKNOWLEDGED, REFUSED):
        return None
    signed = _signed(research, outcome, original, content, receipt.sender, receipt.recipient)
    for public_key in public_keys:
        try:
            Ed25519PublicKey.from_public_bytes(public_key).verify(signature, signed)
        except InvalidSignature:
            continue
        return Receipt(original, content, outcome == REFUSED)
    return None


def new_key():
    return Ed25519PrivateKey.generate()


def public_bytes(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def signing_key(path):
    """The base's signing key kept at `path` (32 raw bytes, readable only by this user), made on first use."""
    path = Path(path).expanduser()
    if not path.exists():
        # Written whole under a name of its own, then linked in place: never half a key, never two.
        staging = path.with_name(f'{path.name}.{os.getpid()}.new')
        staging.unlink(missing_ok=True)  # left by a power cut during an earlier first start
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(new_key().private_bytes(
                    serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
                handle.flush()
                os.fsync(handle.fileno())
            os.link(staging, path)
        except FileExistsError:
            pass
        finally:
            staging.unlink()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as handle:
        if os.fstat(handle.fileno()).st_mode & 0o077:
            raise ValueError(f'{path} is readable by others; it holds the base\'s private key (chmod 600 it)')
        return Ed25519PrivateKey.from_private_bytes(handle.read())
