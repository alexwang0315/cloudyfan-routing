"""Handing a person's keys to their new device (ADR 0045). The platform passes the bundle on and cannot
open it.

The new device makes an X25519 key for this one pairing and shows its public half (in a QR code, with a
6-digit code to type instead). The approving device seals the person's keys to it:

    e        = a fresh X25519 key of the approving device
    key      = HKDF-SHA256(ikm = X25519(e, pairing key), salt = pairing code (ASCII),
                           info = b'cloudyfami-pairing/v1' + e public + pairing key)
    bundle   = e public (32) | nonce (12) | AES-256-GCM(key, nonce, plaintext, aad = b'cloudyfami-pairing/v1')
    plaintext = JSON {"name": ..., "box_key": base64 of the raw 32-byte X25519 private key}

Both screens show `check_digits(pairing key)`: four digits from its sha256. When the code was typed
rather than scanned, the person compares them, so a platform that swapped the pairing key for its own
is caught before the keys leave the old device. client.js implements the same layout; tests pin both
to the vector in tests/test_pairing.py.
"""
import base64
import hashlib
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO = b'cloudyfami-pairing/v1'
KEY_BYTES = 32
NONCE_BYTES = 12


class PairingError(ValueError):
    pass


def check_digits(pairing_key):
    """The four digits both screens show for a pairing key."""
    return f'{int.from_bytes(hashlib.sha256(pairing_key).digest()[:4], "big") % 10000:04d}'


def _key(shared, code, ephemeral_public, pairing_key):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=code.encode('ascii'),
                info=INFO + ephemeral_public + pairing_key).derive(shared)


def seal_bundle(pairing_key, code, name, box_private, *, ephemeral=None, nonce=None):
    """The approving device's side: `box_private` is the person's X25519 private key."""
    if not isinstance(pairing_key, bytes) or len(pairing_key) != KEY_BYTES:
        raise PairingError('a pairing key is 32 raw bytes')
    ephemeral = ephemeral or X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes_raw()
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(pairing_key))
    nonce = nonce or os.urandom(NONCE_BYTES)
    plaintext = json.dumps({'name': name, 'box_key': base64.b64encode(box_private.private_bytes_raw()).decode('ascii')},
                           ensure_ascii=False).encode('utf-8')
    sealed = AESGCM(_key(shared, code, ephemeral_public, pairing_key)).encrypt(nonce, plaintext, INFO)
    return ephemeral_public + nonce + sealed


def open_bundle(pairing_private, code, bundle):
    """The new device's side: returns (name, X25519 private key)."""
    if not isinstance(bundle, bytes) or len(bundle) <= KEY_BYTES + NONCE_BYTES + 16:
        raise PairingError('the bundle is too short')
    ephemeral_public, nonce, sealed = bundle[:KEY_BYTES], bundle[KEY_BYTES:KEY_BYTES + NONCE_BYTES], \
        bundle[KEY_BYTES + NONCE_BYTES:]
    pairing_key = pairing_private.public_key().public_bytes_raw()
    shared = pairing_private.exchange(X25519PublicKey.from_public_bytes(ephemeral_public))
    try:
        plaintext = AESGCM(_key(shared, code, ephemeral_public, pairing_key)).decrypt(nonce, sealed, INFO)
        data = json.loads(plaintext)
        return data['name'], X25519PrivateKey.from_private_bytes(base64.b64decode(data['box_key']))
    except (InvalidTag, ValueError, KeyError, TypeError) as error:
        raise PairingError('the bundle does not open with this pairing') from error
