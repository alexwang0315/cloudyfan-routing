"""A client's own keys and the peer keys it has pinned, kept in `<state_dir>/keys/`.

    <name>.key          the current private key, 32 raw bytes, readable only by this user
    <name>.old/         private keys retired by `rotate`, kept so messages sealed to them still open
    <name>.peers.json   peer name -> that peer's whole public key (hex), recorded the first time it is used
    <name>.sign         this person's Ed25519 signing key (ADR 0045), shared by their devices like the key
    <name>.signers.json peer name -> that peer's signing public key (hex), recorded the first time it is seen

A signing key vouches for a new key (`endorsement`): the person's own when they replace their key, a
family member's when all their devices are gone. A peer whose key changed is accepted again without a
fingerprint read aloud when someone this client already knows by signing key vouched for the new one.

Pinning is trust on first use: the first key the directory returns for a peer is believed. If it
later returns a different one, nothing more is sent to or accepted from that peer until `trust`,
which takes the fingerprint the peer gave in person or by phone and accepts only a key that has it.

Files written before whole keys were kept hold the 8-byte `sealing.fingerprint` instead; a matching
key replaces it on its next use.
"""
import json
import os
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
        if pins:
            known = self._pins()
            self._save_pins({**{peer: key for peer, key in pins.items()}, **known})
        if sign_key is not None:
            _write_signing(self._sign, sign_key)
        if signers:
            self._save(self._signers, {**signers, **self._load(self._signers)})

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
        """This person's signing key, made the first time it is asked for."""
        try:
            return Ed25519PrivateKey.from_private_bytes(self._sign.read_bytes())
        except FileNotFoundError:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            key = Ed25519PrivateKey.generate()
            _write_signing(self._sign, key)
            return key

    @property
    def sign_public(self):
        return self.signing_key.public_key().public_bytes_raw()

    def signers(self):
        """peer -> signing public key (hex) of every peer known by signing key."""
        return self._load(self._signers)

    def pin_signer(self, peer, sign_public):
        """Record `peer`'s signing key the first time it is seen. True if it is the one recorded."""
        known = self._load(self._signers)
        if peer not in known:
            self._save(self._signers, {**known, peer: sign_public.hex()})
            return True
        return known[peer] == sign_public.hex()

    def accept(self, peer, public_key, sign_public):
        """Take `peer`'s new keys, vouched for by someone this client trusts (see `endorsement`)."""
        self._save_pins({**self._pins(), peer: public_key.hex()})
        if sign_public is not None:
            self._save(self._signers, {**self._load(self._signers), peer: sign_public.hex()})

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
