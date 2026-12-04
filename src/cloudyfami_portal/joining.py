"""A new device joins a person's devices (ADR 0045): by an invite code, or by pairing with one of the
person's devices that hands over the keys. `pairing` describes the steps and the cryptography."""
import base64
import os
import time
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .http_link import OverQuota, PortalClient, PortalError
from .pairing import RANDOM_BYTES, PairingError, check_revealed, commit, open_bundle, public, sas, seal_bundle


def _anonymous(url):
    return PortalClient(url, '-', token=None)


def _b64(value):
    return base64.b64encode(value).decode('ascii')


def redeem(url, code, label):
    """Use an invite code. Returns (name, token)."""
    reply = _anonymous(url)._call('POST', '/v1/invites/redeem', {'code': code, 'label': label})
    return reply['name'], reply['token']


@dataclass
class Pairing:
    """The new device's side."""
    url: str
    name: str
    id: str
    code: str
    secret: str
    expires_at: float
    private: X25519PrivateKey
    random: bytes
    approver_key: bytes | None = None
    digits: str | None = field(default=None)
    confirmed: bool = False
    failed: str | None = None

    def confirm(self):
        """The person said the digits on the other device are the same. Only then is a bundle opened."""
        if self.digits is None:
            raise ValueError('there are no digits to confirm yet')
        self.confirmed = True

    def step(self):
        """Move the pairing on. Returns None while waiting, ('compare', digits) once the digits can be shown,
        or ('joined', name, token, private key, retired, pins, signing key, signers) once approved, which happens once.

        A bundle is opened only after `confirm`. One that comes before is refused, and the device it brought
        is removed: the approving device cannot have sealed it before this device revealed its random, so
        it came from somewhere else."""
        if self.failed:
            raise ValueError(self.failed)
        reply = _anonymous(self.url)._call('POST', f'/v1/pairings/{self.id}/follow', {'secret': self.secret})
        if reply.get('waiting'):
            if reply.get('approver_key') and self.approver_key is None:
                # Fix the other device's key and random, and so the digits, before this device's random goes
                # out: once the platform has seen it, no other key or random may be taken.
                approver_key = _exact(reply['approver_key'], 32)
                approver_random = _exact(reply['approver_random'], RANDOM_BYTES)
                self.approver_key = approver_key
                self.digits = sas(public(self.private), approver_key, self.random, approver_random)
                try:
                    _anonymous(self.url)._call('POST', f'/v1/pairings/{self.id}/reveal',
                                               {'secret': self.secret, 'new_random': _b64(self.random)})
                except Exception as error:
                    self.failed = f'配對在比對途中出錯（{error}），這次配對作廢；請重新開始'
                    raise ValueError(self.failed) from error
                return 'compare', self.digits
            return None
        try:
            if not self.confirmed:
                raise ValueError('金鑰包在你確認比對碼之前就送來了，這不是你的另一台裝置送的；什麼都沒收下，請重新開始')
            name, private_key, retired, pins, sign_key, signers = open_bundle(
                self.private, self.approver_key, self.code, base64.b64decode(reply['bundle']))
            if name != reply['name'] or name != self.name:
                raise ValueError(f'交來的金鑰是 {name} 的，不是 {self.name} 的；什麼都沒收下')
        except (ValueError, PairingError):
            _forget(self.url, reply)
            raise
        return 'joined', name, reply['token'], private_key, retired, pins, sign_key, signers

    def wait(self, on_digits, *, poll=2.0, sleep=time.sleep, clock=time.time):
        """Follow the pairing until it is approved. `on_digits(digits)` shows the digits and returns
        whether the person says the other device shows the same; False ends the pairing."""
        while clock() < self.expires_at + 60:
            try:
                moved = self.step()
            except OverQuota:
                if self.failed:
                    raise
                sleep(poll * 5)
                continue
            if moved and moved[0] == 'compare':
                if not on_digits(moved[1]):
                    raise ValueError('比對碼不一樣，這次配對作廢；請重新開始')
                self.confirm()
            elif moved and moved[0] == 'joined':
                return moved[1:]
            sleep(poll)
        raise TimeoutError('沒有裝置在 10 分鐘內核准這次配對')


def _exact(value, size):
    raw = base64.b64decode(value, validate=True)
    if len(raw) != size:
        raise ValueError('配對資料長度不對')
    return raw


def _forget(url, reply):
    """Remove the device a refused pairing brought, with its own token, so it does not take a place."""
    try:
        PortalClient(url, reply['name'], token=reply['token']).remove_device(reply['device']['id'])
    except (PortalError, KeyError, TypeError):
        pass


def start(url, name, label):
    """The new device's side: begin joining `name`'s devices. Show `code` to the person."""
    private, random = X25519PrivateKey.generate(), os.urandom(RANDOM_BYTES)
    pairing_key = public(private)
    reply = _anonymous(url)._call('POST', '/v1/pairings', {
        'name': name, 'label': label, 'pairing_key': _b64(pairing_key), 'commitment': _b64(commit(pairing_key, random))})
    return Pairing(url, name, reply['id'], reply['code'], reply['secret'], reply['expires_at'], private, random)


@dataclass
class Approval:
    """The approving device's side, on one of the person's own devices."""
    client: PortalClient
    code: str
    label: str
    pairing_key: bytes
    commitment: bytes
    private: X25519PrivateKey
    random: bytes
    shown: str | None = None
    confirmed: bool = False

    @classmethod
    def begin(cls, client, code):
        """Look the pairing up and send this device's key and random. `label` is the new device's name."""
        info = client._call('GET', f'/v1/pairings/{code}')
        private, random = X25519PrivateKey.generate(), os.urandom(RANDOM_BYTES)
        client._call('POST', f'/v1/pairings/{code}/join',
                     {'approver_key': _b64(public(private)), 'approver_random': _b64(random)})
        return cls(client, code, info['label'], _exact(info['pairing_key'], 32), _exact(info['commitment'], 32),
                   private, random)

    def digits(self, *, timeout=120.0, poll=2.0, sleep=time.sleep, clock=time.monotonic):
        """The digits to compare, once the new device revealed its random; checks its commitment first."""
        deadline = clock() + timeout
        while clock() < deadline:
            info = self.client._call('GET', f'/v1/pairings/{self.code}')
            if info.get('new_random'):
                new_random = _exact(info['new_random'], RANDOM_BYTES)
                check_revealed(self.pairing_key, self.commitment, new_random)
                self.shown = sas(self.pairing_key, public(self.private), new_random, self.random)
                return self.shown
            sleep(poll)
        raise TimeoutError('新裝置沒有回應，請在新裝置上重新開始')

    def confirm(self):
        """The person said the new device shows the same digits."""
        if self.shown is None:
            raise ValueError('there are no digits to confirm yet')
        self.confirmed = True

    def approve(self):
        """Hand this person's keys to the new device, after `confirm`."""
        if not self.confirmed:
            raise ValueError('比對碼還沒經本人確認，不能交出金鑰')
        keys = self.client.keys
        retired, pins = keys.handover()
        bundle = seal_bundle(self.private, self.pairing_key, self.code, self.client.name, keys.private_key(),
                             retired=retired, pins=pins, sign_key=keys.signing_key, signers=keys.signer_records())
        return self.client._call('POST', f'/v1/pairings/{self.code}/approve', {'bundle': _b64(bundle)})
