"""Vouching for a person's new keys (ADR 0045). When a person's key changes, the people they message would
otherwise have to compare a fingerprint read aloud. Instead someone they already know by signing key
signs the new keys, naming the key they replace:

- `self`: the person's own signing key, when they replace their key on a device they still have. It is
  made from the keys on that device, never from what the platform's directory says.
- `member`: a family member's, after comparing the new device's `fingerprint` in person. That fingerprint
  covers both new keys, the encryption key and the signing key, so neither is taken on the platform's word.
- `operator`: Cloudyfami's operator key, the last resort, after the operator compared the same fingerprint
  read out by the person. A client takes it only when its person set the operator's key themselves
  (`KeyStore.trust_operator`); trusting it is trusting the company, and the client says so.

A client takes new keys for a peer only from an endorsement whose `replaces` is the key it has pinned
for that peer, so an old endorsement cannot bring back a key that was since replaced. It learns a
peer's signing key only together with the first key it pins for that peer, by pairing, or from an
endorsement it took; never later from the directory alone.

    statement = b'cloudyfami-endorse/v2\\0' | each of subject, by, kind (UTF-8) and replaces, box key,
                sign key (32 bytes each), at (8 bytes, big-endian seconds), every field prefixed with its
                length as 2 bytes, big-endian
"""
import base64
import hashlib
import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

KINDS = ('self', 'member', 'operator')
OPERATOR = 'Cloudyfami 營運端'
KEY_BYTES = 32


class EndorsementError(ValueError):
    pass


def fingerprint(box_key, sign_key):
    """What a new device shows and a family member or the operator compares: both of its new keys."""
    digest = hashlib.sha256(b'cloudyfami-keys/v1\0' + box_key + sign_key).hexdigest()[:32]
    return ' '.join(digest[at:at + 4] for at in range(0, len(digest), 4))


def same_fingerprint(typed, box_key, sign_key):
    return isinstance(typed, str) and ''.join(typed.split()).lower() == ''.join(fingerprint(box_key, sign_key).split())


def statement(subject, by, kind, replaces, box_key, sign_key, at):
    if kind not in KINDS:
        raise EndorsementError(f'kind must be one of {", ".join(KINDS)}')
    if any(not isinstance(key, bytes) or len(key) != KEY_BYTES for key in (replaces, box_key, sign_key)):
        raise EndorsementError('replaces, box key and sign key are 32 bytes each')
    if not 0 <= int(at) < 2**63 or any(len(text.encode('utf-8')) > 1024 for text in (subject, by)):
        raise EndorsementError('time or names out of range')
    fields = [subject.encode('utf-8'), by.encode('utf-8'), kind.encode('ascii'), replaces, box_key, sign_key,
              struct.pack('>Q', int(at))]
    return b'cloudyfami-endorse/v2\0' + b''.join(struct.pack('>H', len(field)) + field for field in fields)


@dataclass(frozen=True)
class Endorsement:
    subject: str
    by: str
    kind: str
    replaces: bytes
    box_key: bytes
    sign_key: bytes
    at: int
    signature: bytes

    @classmethod
    def make(cls, signing_key, subject, by, kind, replaces, box_key, sign_key, at):
        body = statement(subject, by, kind, replaces, box_key, sign_key, at)
        return cls(subject, by, kind, replaces, box_key, sign_key, int(at), signing_key.sign(body))

    def verify(self, signer_public):
        try:
            Ed25519PublicKey.from_public_bytes(signer_public).verify(self.signature, statement(
                self.subject, self.by, self.kind, self.replaces, self.box_key, self.sign_key, self.at))
            return True
        except (InvalidSignature, ValueError, EndorsementError, struct.error):
            return False

    def to_json(self):
        return {'subject': self.subject, 'by': self.by, 'kind': self.kind, 'replaces': _b64(self.replaces),
                'box_key': _b64(self.box_key), 'sign_key': _b64(self.sign_key), 'at': self.at,
                'signature': _b64(self.signature)}

    @classmethod
    def from_json(cls, data):
        try:
            endorsement = cls(str(data['subject']), str(data['by']), str(data['kind']), _raw(data['replaces']),
                              _raw(data['box_key']), _raw(data['sign_key']), int(data['at']), _raw(data['signature']))
        except (KeyError, TypeError, ValueError) as error:
            raise EndorsementError(f'not an endorsement: {error}') from error
        if endorsement.kind not in KINDS or len(endorsement.signature) != 64 or any(
                len(key) != KEY_BYTES for key in (endorsement.replaces, endorsement.box_key, endorsement.sign_key)):
            raise EndorsementError('not an endorsement')
        return endorsement

    def label(self):
        """How a client tells the person whose word it took."""
        return {'self': f'{self.subject} 用自己原本的金鑰確認', 'member': f'由家人 {self.by} 確認',
                'operator': '由 Cloudyfami 營運端確認'}[self.kind]


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')


def _raw(value):
    return base64.b64decode(value, validate=True)
