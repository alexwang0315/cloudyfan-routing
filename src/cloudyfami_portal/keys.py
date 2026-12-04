"""A client's own keys and the peer keys it has pinned, kept in `<state_dir>/keys/`.

    <name>.key          the current private key, 32 raw bytes, readable only by this user
    <name>.old/         private keys retired by `rotate`, kept so messages sealed to them still open
    <name>.peers.json   peer name -> that peer's whole public key (hex), recorded the first time it is used
    <name>.sign         this person's Ed25519 signing key (ADR 0045), shared by their devices like the key
    <name>.signers.json peer name -> that peer's signing public key: hex, or {"key": hex, "verified": true}
                        for one compared in person (see below)
    <name>.vouched.json peer name -> who vouched for the key taken for that peer, and when
    <name>.operator     Cloudyfami's operator signing key (hex), only when this person set it

A signing key vouches for a new key (`endorsement`): the person's own when they replace their key, a
family member's when all their devices are gone. A peer whose key changed is accepted again without a
fingerprint read aloud when someone this client already knows by signing key vouched for the new one.
A peer's signing key is recorded only with the first key pinned for it, by pairing, or with keys taken
on an endorsement; never on its own later, so the platform cannot slip one in. Such a key vouches only
for that same peer's own next key. To vouch for someone else, as a family member does, a signing key
must be verified: compared in person by the combined fingerprint of both keys (`verify`), or handed
over verified by pairing.

Pinning is trust on first use: the first key the directory returns for a peer is believed. If it
later returns a different one, nothing more is sent to or accepted from that peer until `trust`,
which takes the fingerprint the peer gave in person or by phone and accepts only a key that has it.

Files written before whole keys were kept hold the 8-byte `sealing.fingerprint` instead; a matching
key replaces it on its next use.
"""
import json
import os
import tempfile
import time
from pathlib import Path
from urllib import parse

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .sealing import KEY_BYTES, Pair, display_fingerprint, fingerprint, public_bytes

# Messages live at most a week on a relay; a retired key is kept twice that before it is deleted.
OLD_KEY_SECONDS = 14 * 24 * 3600


class KeyStoreError(Exception):
    pass


class NoKey(KeyStoreError):
    """This client has no key yet."""


class UnknownPeer(KeyStoreError):
    """The peer has not published a key at this client's home yet."""


class KeyChanged(KeyStoreError):
    def __init__(self, peer, old_fp, new_fp):
        super().__init__(f'the key of {peer} changed: pinned {old_fp}, the directory now gives {new_fp}. '
                         f'Ask {peer} for their fingerprint another way, then run: '
                         f'cloudyfami-portal keys trust {peer} \'FINGERPRINT\'')
        self.peer, self.old_fp, self.new_fp = peer, old_fp, new_fp


class FingerprintMismatch(KeyStoreError):
    """The key the directory gives a peer does not have the fingerprint the peer gave."""


def _pinned_fingerprint(pinned):
    if len(pinned) == 2 * KEY_BYTES:
        return display_fingerprint(bytes.fromhex(pinned))
    return ' '.join(pinned[at:at + 4] for at in range(0, len(pinned), 4))


def _compact(fingerprint_text):
    return ''.join(fingerprint_text.split()).lower()


def _write_private(path, private_key):
    staging = path.with_name(path.name + '.tmp')
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as target:
        target.write(private_key.private_bytes_raw())
    staging.replace(path)


def _write_signing(path, key):
    staging = path.with_name(path.name + '.tmp')
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as target:
        target.write(key.private_bytes_raw())
    staging.replace(path)


def _signer_hex(value):
    return value['key'] if isinstance(value, dict) else value


def _read_private(path):
    return X25519PrivateKey.from_private_bytes(path.read_bytes())


class KeyStore:
    def __init__(self, state_dir, name, *, clock=time.time):
        self.name = name
        self.folder = Path(state_dir).expanduser() / 'keys'
        stem = parse.quote(name, safe='')
        self._key = self.folder / f'{stem}.key'
        self._old = self.folder / f'{stem}.old'
        self._peers = self.folder / f'{stem}.peers.json'
        self._sign = self.folder / f'{stem}.sign'
        self._signers = self.folder / f'{stem}.signers.json'
        self._vouched = self.folder / f'{stem}.vouched.json'
        self._operator = self.folder / f'{stem}.operator'
        self._clock = clock

    @property
    def exists(self):
        return self._key.exists()

    def create(self):
        """Make this client's key unless it already has one. Returns True if it made one."""
        if self.exists:
            return False
        self._make()
        return True

    def install(self, private_key, retired=(), pins=None, *, sign_key=None, signers=None):
        """Use `private_key`, handed over from another of this client's devices (ADR 0045), with the retired
        keys that still open older messages and the peers' keys that device trusts. A different key held
        here before moves to `<name>.old/`, so messages sealed to it still open. A peer already pinned here
        keeps its pin."""
        if self.exists and public_bytes(self._current()) != public_bytes(private_key):
            self.rotate()
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.exists or public_bytes(self._current()) != public_bytes(private_key):
            _write_private(self._key, private_key)
        now = int(self._clock())
        kept = [(int(at), key) for at, key in retired if now - OLD_KEY_SECONDS <= int(at) <= now + 300]
        if kept:
            self._old.mkdir(mode=0o700, exist_ok=True)
            for at, key in kept:
                _write_private(self._old / f'{at}-{fingerprint(public_bytes(key)).hex()}.key', key)
        known_pins = self._pins()
        if pins:
            self._save_pins({**{peer: key for peer, key in pins.items()}, **known_pins})
        if sign_key is not None:   # handed over by pairing: the person's one signing key replaces any made here
            _write_signing(self._sign, sign_key)
        if signers:
            taken = {}
            for peer, value in signers.items():
                # A signing key goes with the key pinned for the same peer: one this device pinned for itself,
                # another key, keeps neither the signing key nor its verification.
                if peer in known_pins and (pins or {}).get(peer) != known_pins[peer]:
                    continue
                taken[peer] = value
            self._save(self._signers, {**taken, **self._load(self._signers)})

    def handover(self):
        """What a new device of this client gets besides the current key: retired keys still kept, as
        (time, key), and the peers' keys pinned here."""
        retired, now = [], int(self._clock())
        if self._old.exists():
            for path in sorted(self._old.glob('*.key')):
                at = path.name.split('-')[0]
                if at.isdigit() and int(at) + OLD_KEY_SECONDS >= now:
                    retired.append((int(at), _read_private(path)))
        return retired, self._pins()

    # ----- signing (ADR 0045)

    @property
    def signing_key(self):
        """This person's signing key, made the first time it is asked for. Two processes asking at once end
        up with the same one: the first to put its file in place wins."""
        try:
            return Ed25519PrivateKey.from_private_bytes(self._sign.read_bytes())
        except FileNotFoundError:
            pass
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, staging = tempfile.mkstemp(dir=self.folder, prefix='.sign-')
        try:
            with os.fdopen(fd, 'wb') as target:
                target.write(Ed25519PrivateKey.generate().private_bytes_raw())
            try:
                os.link(staging, self._sign)
            except FileExistsError:
                pass
        finally:
            os.unlink(staging)
        return Ed25519PrivateKey.from_private_bytes(self._sign.read_bytes())

    @property
    def sign_public(self):
        return self.signing_key.public_key().public_bytes_raw()

    def signers(self):
        """peer -> signing public key (hex) of every peer known by signing key."""
        return {peer: _signer_hex(value) for peer, value in self._load(self._signers).items()}

    def signer(self, peer):
        """(signing public key, verified) for `peer`, or None."""
        value = self._load(self._signers).get(peer)
        if value is None:
            return None
        return bytes.fromhex(_signer_hex(value)), isinstance(value, dict) and value.get('verified') is True

    def signer_records(self):
        """The signing keys as stored, verification included, to hand to another of this person's devices."""
        return self._load(self._signers)

    def pinned(self, peer):
        """The key pinned for `peer` (hex; an 8-byte fingerprint for pins from older files), or None."""
        return self._pins().get(peer)

    def pin_first(self, peer, public_key, sign_public=None):
        """Pin `peer`'s key, and record its signing key when this is the first key pinned for it; raise
        KeyChanged if a different key is pinned. A signing key is never recorded for a peer pinned before."""
        if peer not in self._pins() and sign_public is not None and peer not in self._load(self._signers):
            self._set_signer(peer, sign_public, verified=False)
        self.pin(peer, public_key)

    def verify(self, peer, public_key, sign_public, expected):
        """Pin `peer`'s keys as verified in person: `expected` is the combined fingerprint the peer read out
        (`endorsement.fingerprint`). Its signing key may then vouch for others' new keys."""
        from .endorsement import same_fingerprint

        if not same_fingerprint(expected, public_key, sign_public):
            raise FingerprintMismatch(f'{peer} 的兩把金鑰指紋和你核對的不一樣；什麼都沒改')
        self._save_pins({**self._pins(), peer: public_key.hex()})
        self._set_signer(peer, sign_public, verified=True)
        self._drop(self._vouched, peer)

    def accept(self, peer, public_key, sign_public, label, *, verified=False, keep_origin=False):
        """Take `peer`'s new keys, vouched for by someone this client trusts (see `endorsement`). With
        `keep_origin`, whoever vouched for the signing key before is still named."""
        self._save_pins({**self._pins(), peer: public_key.hex()})
        self._set_signer(peer, sign_public, verified=verified)
        vouched = self._load(self._vouched)
        if keep_origin and peer in vouched and '先前' not in vouched[peer]['label']:
            label = f'{label}；這把簽章金鑰先前{vouched[peer]["label"]}'
        elif keep_origin and peer in vouched:
            label = f'{label}；{vouched[peer]["label"].split("；", 1)[-1]}'
        self._save(self._vouched, {**vouched, peer: {'label': label, 'at': int(self._clock())}})

    def _set_signer(self, peer, sign_public, *, verified):
        value = {'key': sign_public.hex(), 'verified': True} if verified else sign_public.hex()
        self._save(self._signers, {**self._load(self._signers), peer: value})

    def _drop(self, path, peer):
        data = self._load(path)
        if peer in data:
            del data[peer]
            self._save(path, data)

    def vouched(self):
        """peer -> {label, at}: whose word the current key of each such peer was taken on."""
        return self._load(self._vouched)

    def trust_operator(self, public_key):
        """Take endorsements by Cloudyfami's operator from now on, with this key (got from Cloudyfami
        another way than the platform, e.g. printed by the operator console)."""
        if not isinstance(public_key, bytes) or len(public_key) != KEY_BYTES:
            raise KeyStoreError('the operator key is 32 bytes')
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._operator.write_text(public_key.hex(), encoding='utf-8')

    @property
    def operator_key(self):
        try:
            return bytes.fromhex(self._operator.read_text(encoding='utf-8').strip())
        except (FileNotFoundError, ValueError):
            return None

    def _load(self, path):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}

    def _save(self, path, data):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = path.with_name(path.name + '.tmp')
        staging.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding='utf-8')
        staging.replace(path)

    def private_key(self):
        """The current private key, to hand to another of this client's devices by pairing."""
        return self._current()

    def rotate(self):
        """Replace the key. The old one moves to `<name>.old/`, so messages sealed to it still open."""
        current = self._current()
        self._old.mkdir(mode=0o700, exist_ok=True)
        now = int(self._clock())
        _write_private(self._old / f'{now}-{fingerprint(public_bytes(current)).hex()}.key', current)
        for path in self._old.glob('*.key'):
            if int(path.name.split('-')[0]) + OLD_KEY_SECONDS < now:
                path.unlink()
        self._make()

    @property
    def public_key(self):
        return public_bytes(self._current())

    @property
    def fingerprint(self):
        return display_fingerprint(self.public_key)

    def sending(self, peer_public):
        return Pair(self._current(), peer_public, True)

    def receiving(self, peer_public):
        """The current key first, then retired ones, newest first."""
        retired = sorted(self._old.glob('*.key'), reverse=True) if self._old.exists() else []
        return [Pair(key, peer_public, False) for key in [self._current(), *map(_read_private, retired)]]

    def pin(self, peer, public_key):
        """Record `peer`'s key the first time; raise KeyChanged if it differs from the one recorded."""
        pins = self._pins()
        pinned = pins.get(peer)
        if pinned == public_key.hex():
            return
        if pinned is not None and pinned != fingerprint(public_key).hex():
            raise KeyChanged(peer, _pinned_fingerprint(pinned), display_fingerprint(public_key))
        self._save_pins({**pins, peer: public_key.hex()})

    def trust(self, peer, public_key, expected):
        """Accept `peer`'s key if its fingerprint is `expected`, the one `peer` gave, replacing whatever
        was pinned. Returns the fingerprint it replaced, or None."""
        actual = display_fingerprint(public_key)
        if _compact(expected) != _compact(actual):
            raise FingerprintMismatch(f'the directory gives {peer} a key with fingerprint {actual}, not '
                                      f'{expected.strip()}; nothing was changed')
        pins = self._pins()
        self._save_pins({**pins, peer: public_key.hex()})
        # The signing key recorded for the old key is not the peer's any more, nor is whoever vouched for it.
        self._drop(self._signers, peer)
        self._drop(self._vouched, peer)
        return _pinned_fingerprint(pins[peer]) if peer in pins else None

    def peers(self):
        """The fingerprint of each pinned peer key."""
        return {peer: _pinned_fingerprint(pinned) for peer, pinned in self._pins().items()}

    def _pins(self):
        try:
            return json.loads(self._peers.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}

    def _current(self):
        # Read every time: another process (`keys rotate`) may have replaced the key since.
        try:
            return _read_private(self._key)
        except FileNotFoundError as error:
            raise NoKey(f'{self.name} has no key yet; run: cloudyfami-portal keys init') from error

    def _make(self):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_private(self._key, X25519PrivateKey.generate())

    def _save_pins(self, peers):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = self._peers.with_name(self._peers.name + '.tmp')
        staging.write_text(json.dumps(peers, ensure_ascii=False, indent=1, sort_keys=True), encoding='utf-8')
        staging.replace(self._peers)
