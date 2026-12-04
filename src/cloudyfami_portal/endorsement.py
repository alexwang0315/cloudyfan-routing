"""Vouching for a person's new key (ADR 0045). When a person's key changes, the people they message would
otherwise have to compare a fingerprint read aloud. Instead someone they already know by signing key
signs the new keys:

- `self`: the person's own signing key, when they replace their key on a device they still have.
- `member`: a family member's, after comparing the new device's fingerprint in person.
- `operator`: Cloudyfami's operator key, the last resort. Trusting it is trusting the company, and a
  client says so when it takes a key on its word.

The platform stores endorsements and passes them on; it cannot make one, since it holds no signing key
but its own operator key, and an operator endorsement is shown as such.

    statement = b'cloudyfami-endorse/v1\\0' | subject (UTF-8) | \\0 | box key (32) | sign key (32 or none)
                | at (8, big-endian seconds) | kind (ASCII) | \\0 | by (UTF-8)
"""
import base64
import struct
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

KINDS = ('self', 'member', 'operator')
OPERATOR = 'Cloudyfami 營運端'


class EndorsementError(ValueError):
    pass


def statement(subject, box_key, sign_key, at, kind, by):
    if kind not in KINDS:
        raise EndorsementError(f'kind must be one of {", ".join(KINDS)}')
    return (b'cloudyfami-endorse/v1\0' + subject.encode('utf-8') + b'\0' + box_key + (sign_key or b'')
            + struct.pack('>Q', int(at)) + kind.encode('ascii') + b'\0' + by.encode('utf-8'))


@dataclass(frozen=True)
class Endorsement:
    subject: str
    box_key: bytes
    sign_key: bytes | None
    at: int
    kind: str
    by: str
    signature: bytes

    @classmethod
    def make(cls, signing_key, subject, box_key, sign_key, at, kind, by):
        body = statement(subject, box_key, sign_key, at, kind, by)
        return cls(subject, box_key, sign_key, int(at), kind, by, signing_key.sign(body))

    def verify(self, signer_public):
        try:
            Ed25519PublicKey.from_public_bytes(signer_public).verify(
                self.signature, statement(self.subject, self.box_key, self.sign_key, self.at, self.kind, self.by))
            return True
        except (InvalidSignature, ValueError):
            return False

    def to_json(self):
        return {'subject': self.subject, 'box_key': _b64(self.box_key),
                'sign_key': _b64(self.sign_key) if self.sign_key else None, 'at': self.at, 'kind': self.kind,
                'by': self.by, 'signature': _b64(self.signature)}

    @classmethod
    def from_json(cls, data):
        try:
            sign_key = base64.b64decode(data['sign_key'], validate=True) if data.get('sign_key') else None
            endorsement = cls(str(data['subject']), base64.b64decode(data['box_key'], validate=True), sign_key,
                              int(data['at']), str(data['kind']), str(data['by']),
                              base64.b64decode(data['signature'], validate=True))
        except (KeyError, TypeError, ValueError) as error:
            raise EndorsementError(f'not an endorsement: {error}') from error
        if endorsement.kind not in KINDS or len(endorsement.box_key) != 32 \
                or (sign_key is not None and len(sign_key) != 32) or len(endorsement.signature) != 64:
            raise EndorsementError('not an endorsement')
        return endorsement

    def label(self):
        """How a client tells the person whose word it took."""
        return {'self': f'{self.subject} 用自己原本的金鑰確認', 'member': f'由家人 {self.by} 確認',
                'operator': '由 Cloudyfami 營運端確認'}[self.kind]


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')
