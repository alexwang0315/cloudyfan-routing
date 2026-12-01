import atexit
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from cloudyfami_portal.http_link import PortalClient, PortalUnreachable
from cloudyfami_portal.identity import Registry, Role
from cloudyfami_portal.keys import KeyStore
from cloudyfami_portal.transfer import DEFAULT_CHUNK, Manifest

SRC = Path(__file__).resolve().parents[1] / 'src'
# Clients started by the tests keep their acknowledged ids here, never in the real home folder.
STATE_DIR = tempfile.mkdtemp(prefix='cloudyfami-portal-state-')
atexit.register(shutil.rmtree, STATE_DIR, ignore_errors=True)


OPERATOR = '營運'
CAST = ('甲', '乙', '丙')
HOUSEHOLD = '測試戶'


class Accounts:
    """The principals of one portal's database, registered the first time a test names them.

    A name is registered as a client unless a role is given on first use. '營運' is the operator, and
    the usual cast of clients, 甲, 乙 and 丙, is registered up front so anyone can write to them.
    Clients share the household HOUSEHOLD unless another `customer` is given, so they may message each
    other; tests of messaging permission (#98) put clients in households of their own.

    A client that talks to this portal directly gets a key in `state_dir`, published here at once;
    one homed at a base publishes at its base instead, so only `publish` puts it here. By default all
    tests share one state folder with the command-line clients they start, so each name has one key,
    as on one device; a test that changes keys passes a folder of its own.
    """

    def __init__(self, db, url=None, *, state_dir=None, at_base=False, cast=CAST):
        self.registry = Registry(db, at_base=at_base)
        self.url = url
        self.state_dir = state_dir or STATE_DIR
        self._tokens = {}
        self.token(OPERATOR, Role.OPERATOR)
        for name in cast:
            self.token(name)

    def token(self, name, role=Role.CLIENT, home=None, **flags):
        """`flags` are `Registry.add`'s customer, external and service, used on first use only."""
        if name not in self._tokens:
            if Role(role) is Role.CLIENT:
                flags.setdefault('customer', HOUSEHOLD)
            self._tokens[name] = self.registry.add(name, role, home, **flags)
            if Role(role) is Role.CLIENT and home is None:
                self.publish(name)
        return self._tokens[name]

    def keys(self, name):
        store = KeyStore(self.state_dir, name)
        store.create()
        return store

    def publish(self, name):
        self.registry.keys.put(name, self.keys(name).public_key)

    def client(self, name, *, url=None, **options):
        return PortalClient(url or self.url, name, token=self.token(name), keys=self.keys(name), **options)

    def close(self):
        self.registry.close()


def opaque_manifest(path, sender, recipient, *, chunk_size=DEFAULT_CHUNK, created_at=0):
    """A manifest for the file's bytes as they are, for tests of the platform, which never opens a chunk."""
    data = Path(path).read_bytes()
    chunks = tuple(hashlib.sha256(data[at:at + chunk_size]).hexdigest() for at in range(0, len(data), chunk_size))
    return Manifest(os.urandom(16), sender, recipient, created_at, len(data), hashlib.sha256(data).hexdigest(),
                    chunk_size, chunks)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def clean_env(**extra):
    env = {key: value for key, value in os.environ.items() if not key.startswith('CLOUDYFAMI_')}
    return {**env, 'PYTHONPATH': str(SRC), 'HOME': extra.pop('HOME', env.get('HOME', '')),
            'CLOUDYFAMI_PORTAL_STATE_DIR': STATE_DIR, **extra}


def start_server(db, port, *args):
    process = subprocess.Popen(
        [sys.executable, '-B', '-m', 'cloudyfami_portal', 'serve', '--db', str(db), '--port', str(port), *args],
        env=clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    probe = PortalClient(f'http://127.0.0.1:{port}', 'probe', token=None, timeout=1, retry_delays=())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            probe._call('GET', '/health')
            return process
        except PortalUnreachable:
            time.sleep(0.1)
    process.kill()
    raise AssertionError('relay did not start')
