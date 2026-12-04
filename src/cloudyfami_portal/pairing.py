"""Handing a person's keys to their new device (ADR 0045). The platform passes everything on and can
neither open the bundle nor swap a key without the person seeing different digits on the two screens.

Both screens show six digits that depend on a random value from each device, and the new device commits
to its value before it sees the other one (as Bluetooth numeric comparison does). A platform in the middle
that swapped either key gets one try at making the digits match: about one in a million.

    New device                                   Approving device (one of the person's own)
    P = pairing key (X25519), n = 16 random bytes
    sends P and commit(P, n) ─────────────────►  looks the pairing up by its 6-digit code
                                                  E = its own X25519 key for this pairing, m = 16 random bytes
                             ◄─────────────────  sends E and m
    reveals n ───────────────────────────────►  checks commit(P, n); both show sas(P, E, n, m)
                                                  after the person says the digits match:
                             ◄─────────────────  bundle = seal(E, P, the person's private key)

    commit(P, n) = sha256(b'cloudyfami-pairing-commit/v1' | P | n)
    sas(P, E, n, m) = six digits of sha256(b'cloudyfami-pairing-sas/v1' | P | E | n | m)
    key      = HKDF-SHA256(ikm = X25519(E, P), salt = the 6-digit code (ASCII), info = INFO | E | P)
    bundle   = nonce (12) | AES-256-GCM(key, nonce, plaintext, aad = INFO)
    plaintext = JSON {"name": ..., "box_key": base64 of the raw 32-byte X25519 private key}

client.js has to implement the same layout; tests/test_devices.py pins it with VECTOR.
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
RANDOM_BYTES = 16


class PairingError(ValueError):
    pass


def public(private_key):
    return private_key.public_key().public_bytes_raw()


def commit(pairing_key, new_random):
    return hashlib.sha256(b'cloudyfami-pairing-commit/v1' + pairing_key + new_random).digest()


def sas(pairing_key, approver_key, new_random, approver_random):
    """The six digits both screens show."""
    digest = hashlib.sha256(b'cloudyfami-pairing-sas/v1' + pairing_key + approver_key + new_random
                            + approver_random).digest()
    return f'{int.from_bytes(digest[:8], "big") % 10**6:06d}'


def check_revealed(pairing_key, commitment, new_random):
    if not isinstance(new_random, bytes) or len(new_random) != RANDOM_BYTES \
            or commit(pairing_key, new_random) != commitment:
        raise PairingError('新裝置揭露的亂數和它先前的承諾不符，這次配對可能被人從中竄改；請重新開始')


def _key(shared, code, approver_key, pairing_key):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=code.encode('ascii'),
                info=INFO + approver_key + pairing_key).derive(shared)


def _exchange(private_key, peer_public):
    try:
        return private_key.exchange(X25519PublicKey.from_public_bytes(peer_public))
    except ValueError as error:   # a low-order or malformed key
        raise PairingError('配對用的金鑰不對') from error


def seal_bundle(approver_private, pairing_key, code, name, box_private, *, nonce=None):
    """The approving device's side: seal the person's X25519 private key to the new device."""
    if not isinstance(pairing_key, bytes) or len(pairing_key) != KEY_BYTES:
        raise PairingError('a pairing key is 32 raw bytes')
    shared = _exchange(approver_private, pairing_key)
    nonce = nonce or os.urandom(NONCE_BYTES)
    plaintext = json.dumps({'name': name, 'box_key': base64.b64encode(box_private.private_bytes_raw()).decode('ascii')},
                           ensure_ascii=False).encode('utf-8')
    return nonce + AESGCM(_key(shared, code, public(approver_private), pairing_key)).encrypt(nonce, plaintext, INFO)


def open_bundle(pairing_private, approver_key, code, bundle):
    """The new device's side: returns (name, X25519 private key)."""
    if not isinstance(bundle, bytes) or len(bundle) <= NONCE_BYTES + 16:
        raise PairingError('the bundle is too short')
    shared = _exchange(pairing_private, approver_key)
    try:
        plaintext = AESGCM(_key(shared, code, approver_key, public(pairing_private))).decrypt(
            bundle[:NONCE_BYTES], bundle[NONCE_BYTES:], INFO)
        data = json.loads(plaintext)
        return data['name'], X25519PrivateKey.from_private_bytes(base64.b64decode(data['box_key']))
    except (InvalidTag, ValueError, KeyError, TypeError) as error:
        raise PairingError('the bundle does not open with this pairing') from error
