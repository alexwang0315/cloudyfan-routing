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
    plaintext = JSON {"name": ..., "box_key": base64 of the raw 32-byte X25519 private key,
                      "retired": [{"at": seconds, "key": base64}]?,   keys still opening older messages
                      "pins": {peer: hex of the peer's public key}?,   keys this person already trusts
                      "sign_key": base64 of the Ed25519 signing key?,   (see `endorsement`)
                      "signers": {peer: hex, or {"key": hex, "verified": true}}?}

What each side must do (client.js too), or the platform gets the keys:
- The approving device checks the revealed random against the commitment (`check_revealed`) before it
  shows any digits, and seals the bundle only after the person said the digits on both screens match.
- The new device takes the first key and random the approving device sent, fixes the digits from them,
  and only then reveals its own random. After that it never takes another key or random; if revealing
  fails it gives the pairing up. Otherwise a platform that saw its random could pick a key to match.
- The new device shows the digits and opens the bundle only after the person said they match. A bundle
  that arrives before that is refused: without it, the platform could hand the new device keys of its own.
- Both check every key is 32 bytes and every random 16.

tests/test_devices.py pins the layout with VECTOR.
"""
import base64
import hashlib
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

INFO = b'cloudyfami-pairing/v1'
KEY_BYTES = 32
NONCE_BYTES = 12
RANDOM_BYTES = 16
PIN_LENGTHS = (64, 16)   # a public key, or a fingerprint pinned by an older client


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
    if not isinstance(peer_public, bytes) or len(peer_public) != KEY_BYTES:
        raise PairingError('配對用的金鑰不對')
    try:
        return private_key.exchange(X25519PublicKey.from_public_bytes(peer_public))
    except ValueError as error:   # a low-order or malformed key
        raise PairingError('配對用的金鑰不對') from error


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')


def seal_bundle(approver_private, pairing_key, code, name, box_private, *, retired=(), pins=None, sign_key=None,
                signers=None, nonce=None):
    """The approving device's side: seal the person's keys to the new device. `retired` holds (time,
    private key) pairs that still open older messages; `pins` the peers' keys this person trusts."""
    if not isinstance(pairing_key, bytes) or len(pairing_key) != KEY_BYTES:
        raise PairingError('a pairing key is 32 raw bytes')
    shared = _exchange(approver_private, pairing_key)
    nonce = nonce or os.urandom(NONCE_BYTES)
    content = {'name': name, 'box_key': _b64(box_private.private_bytes_raw())}
    if retired:
        content['retired'] = [{'at': int(at), 'key': _b64(key.private_bytes_raw())} for at, key in retired]
    if pins:
        content['pins'] = dict(pins)
    if sign_key is not None:
        content['sign_key'] = _b64(sign_key.private_bytes_raw())
    if signers:
        content['signers'] = dict(signers)
    plaintext = json.dumps(content, ensure_ascii=False).encode('utf-8')
    return nonce + AESGCM(_key(shared, code, public(approver_private), pairing_key)).encrypt(nonce, plaintext, INFO)


def open_bundle(pairing_private, approver_key, code, bundle):
    """The new device's side: returns (name, X25519 private key, retired [(time, key)], pins {peer: hex},
    Ed25519 signing key or None, signers {peer: hex})."""
    if not isinstance(bundle, bytes) or len(bundle) <= NONCE_BYTES + 16:
        raise PairingError('the bundle is too short')
    shared = _exchange(pairing_private, approver_key)
    try:
        plaintext = AESGCM(_key(shared, code, approver_key, public(pairing_private))).decrypt(
            bundle[:NONCE_BYTES], bundle[NONCE_BYTES:], INFO)
        data = json.loads(plaintext)
        retired = [(int(item['at']), X25519PrivateKey.from_private_bytes(base64.b64decode(item['key'])))
                   for item in data.get('retired', [])]
        pins = {str(peer): bytes.fromhex(key).hex() for peer, key in data.get('pins', {}).items()
                if isinstance(key, str) and len(key) in PIN_LENGTHS}
        sign_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(data['sign_key'])) if data.get('sign_key') else None
        signers = {}
        for peer, value in data.get('signers', {}).items():
            key = value.get('key') if isinstance(value, dict) else value
            if isinstance(key, str) and len(key) == 64:
                bytes.fromhex(key)
                verified = isinstance(value, dict) and value.get('verified') is True
                signers[str(peer)] = {'key': key, 'verified': True} if verified else key
        return (data['name'], X25519PrivateKey.from_private_bytes(base64.b64decode(data['box_key'])), retired, pins,
                sign_key, signers)
    except (InvalidTag, ValueError, KeyError, TypeError, AttributeError) as error:
        raise PairingError('the bundle does not open with this pairing') from error
