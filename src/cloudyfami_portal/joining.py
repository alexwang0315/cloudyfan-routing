"""A new device joins a person's devices (ADR 0045): by an invite code, or by pairing with one of the
person's devices that hands over the keys (see `pairing` for the bundle)."""
import base64
import time
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .http_link import PortalClient
from .pairing import check_digits, open_bundle, seal_bundle


def _anonymous(url):
    return PortalClient(url, '-', token=None)


def redeem(url, code, label):
    """Use an invite code. Returns (name, token)."""
    reply = _anonymous(url)._call('POST', '/v1/invites/redeem', {'code': code, 'label': label})
    return reply['name'], reply['token']


@dataclass
class Pairing:
    url: str
    id: str
    code: str
    secret: str
    expires_at: float
    private: X25519PrivateKey

    @property
    def check_digits(self):
        return check_digits(self.private.public_key().public_bytes_raw())

    def collect(self):
        """None while no device approved; then (name, token, the person's private key), once."""
        reply = _anonymous(self.url)._call('POST', f'/v1/pairings/{self.id}/result', {'secret': self.secret})
        if reply.get('waiting'):
            return None
        name, private_key = open_bundle(self.private, self.code, base64.b64decode(reply['bundle']))
        if name != reply['name']:
            raise ValueError(f'the keys handed over are for {name}, but the portal signed this device in as '
                             f'{reply["name"]}')
        return reply['name'], reply['token'], private_key

    def wait(self, *, poll=2.0, sleep=time.sleep, clock=time.time):
        while clock() < self.expires_at:
            if (joined := self.collect()) is not None:
                return joined
            sleep(poll)
        raise TimeoutError('沒有裝置在 10 分鐘內核准這次配對')


def start(url, label):
    """The new device's side: begin a pairing and show `code` and `check_digits` to the person."""
    private = X25519PrivateKey.generate()
    reply = _anonymous(url)._call('POST', '/v1/pairings', {
        'label': label, 'pairing_key': base64.b64encode(private.public_key().public_bytes_raw()).decode('ascii')})
    return Pairing(url, reply['id'], reply['code'], reply['secret'], reply['expires_at'], private)


def look_up(client, code):
    """The approving device's side, first step: the new device's name and the digits to compare."""
    info = client._call('GET', f'/v1/pairings/{code}')
    pairing_key = base64.b64decode(info['pairing_key'])
    return info['label'], check_digits(pairing_key), pairing_key


def approve(client, code, pairing_key):
    """Hand this client's keys to the new device. Only after the person compared the digits."""
    bundle = seal_bundle(pairing_key, code, client.name, client.keys.private_key())
    return client._call('POST', f'/v1/pairings/{code}/approve', {'bundle': base64.b64encode(bundle).decode('ascii')})
