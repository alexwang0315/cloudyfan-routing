"""Receipts and refusals, signed by the base that sends them (#109), so no one else can forge one.

A RECEIPT envelope goes from a message's recipient back to its sender. Its body:

    original message id (16) | outcome (1: b'A' acknowledged, b'R' refused) | Ed25519 signature (64)

The recipient's home base signs the instance (research or not), the outcome, the original id and both
names. Every base that handles the receipt checks the signature with that base's public key, from its
own configuration, and drops a receipt that does not verify: it neither acts on it nor carries it on.

The signature is a whole Ed25519 one. A shorter code would need a key shared by the signer and every
base that checks it, and any of them could then forge. A receipt with two names of 32 bytes still fits
one LoRa packet.
"""
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .envelope import Kind

ID_BYTES = 16
SIGNATURE_BYTES = 64
PUBLIC_KEY_BYTES = 32
BODY_BYTES = ID_BYTES + 1 + SIGNATURE_BYTES
ACKNOWLEDGED, REFUSED = b'A', b'R'
_DOMAIN = b'cloudyfami-receipt-v1\x00'


@dataclass(frozen=True)
class Receipt:
    original: bytes
    refused: bool


def _signed(research, outcome, original, sender, recipient):
    names = b''.join(bytes([len(raw)]) + raw for raw in (sender.encode('utf-8'), recipient.encode('utf-8')))
    return _DOMAIN + bytes([int(research)]) + outcome + original + names


def body(key, *, research, original, sender, recipient, refused=False):
    """The body of a receipt from `sender` (the original's recipient) to `recipient` (its sender)."""
    outcome = REFUSED if refused else ACKNOWLEDGED
    return original + outcome + key.sign(_signed(research, outcome, original, sender, recipient))


def read(envelope, public_key, *, research):
    """The receipt in `envelope` if `public_key` signed it for this kind of instance, else None."""
    data = envelope.body
    if envelope.kind is not Kind.RECEIPT or len(data) != BODY_BYTES or public_key is None:
        return None
    original, outcome, signature = data[:ID_BYTES], data[ID_BYTES:ID_BYTES + 1], data[ID_BYTES + 1:]
    if outcome not in (ACKNOWLEDGED, REFUSED):
        return None
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature, _signed(research, outcome, original, envelope.sender, envelope.recipient))
    except InvalidSignature:
        return None
    return Receipt(original, outcome == REFUSED)


def new_key():
    return Ed25519PrivateKey.generate()


def public_bytes(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def signing_key(path):
    """The base's signing key kept at `path` (32 raw bytes, readable only by this user), made on first use."""
    path = Path(path).expanduser()
    if not path.exists():
        staging = path.with_name(path.name + '.new')
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(new_key().private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
        os.replace(staging, path)
    return Ed25519PrivateKey.from_private_bytes(path.read_bytes())
