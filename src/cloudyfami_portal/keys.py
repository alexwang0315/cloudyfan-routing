"""A client's own keys and the peer keys it has pinned, kept in `<state_dir>/keys/`.

    <name>.key          the current private key, 32 raw bytes, readable only by this user
    <name>.old/         private keys retired by `rotate`, kept so messages sealed to them still open
    <name>.peers.json   peer name -> fingerprint (hex), recorded the first time each peer key is used

Pinning is trust on first use: the first key the directory returns for a peer is believed. If it
later returns a different one, nothing more is sent to or accepted from that peer until `trust`.
"""
import json
import os
import time
from pathlib import Path
from urllib import parse

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .sealing import Pair, fingerprint, public_bytes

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
        super().__init__(f'the key of {peer} changed: pinned {show(old_fp)}, the directory now gives '
                         f'{show(new_fp)}. Compare fingerprints with {peer} another way, then run: '
                         f'cloudyfami-portal keys trust {peer}')
        self.peer, self.old_fp, self.new_fp = peer, old_fp, new_fp


def show(fp):
    """A fingerprint as four groups of four hex digits, for reading aloud or comparing by eye."""
    text = fp.hex() if isinstance(fp, bytes) else fp
    return ' '.join(text[at:at + 4] for at in range(0, len(text), 4))


def _write_private(path, private_key):
    staging = path.with_name(path.name + '.tmp')
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as target:
        target.write(private_key.private_bytes_raw())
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
        return fingerprint(self.public_key)

    def sending(self, peer_public):
        return Pair(self._current(), peer_public, True)

    def receiving(self, peer_public):
        """The current key first, then retired ones, newest first."""
        retired = sorted(self._old.glob('*.key'), reverse=True) if self._old.exists() else []
        return [Pair(key, peer_public, False) for key in [self._current(), *map(_read_private, retired)]]

    def pin(self, peer, public_key):
        """Record `peer`'s key the first time; raise KeyChanged if it differs from the one recorded."""
        new = fingerprint(public_key).hex()
        peers = self.peers()
        if peer not in peers:
            self._save_peers({**peers, peer: new})
        elif peers[peer] != new:
            raise KeyChanged(peer, peers[peer], new)

    def trust(self, peer, public_key):
        """Accept `peer`'s key, replacing whatever was pinned. Returns the fingerprint it replaced."""
        peers = self.peers()
        self._save_peers({**peers, peer: fingerprint(public_key).hex()})
        return peers.get(peer)

    def peers(self):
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

    def _save_peers(self, peers):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = self._peers.with_name(self._peers.name + '.tmp')
        staging.write_text(json.dumps(peers, ensure_ascii=False, indent=1, sort_keys=True), encoding='utf-8')
        staging.replace(self._peers)
