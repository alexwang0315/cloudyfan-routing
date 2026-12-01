import atexit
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

SRC = Path(__file__).resolve().parents[1] / 'src'
# Clients started by the tests keep their acknowledged ids here, never in the real home folder.
STATE_DIR = tempfile.mkdtemp(prefix='cloudyfami-portal-state-')
atexit.register(shutil.rmtree, STATE_DIR, ignore_errors=True)


OPERATOR = '營運'


class Accounts:
    """The principals of one portal's database, registered the first time a test names them.

    A name is registered as a client unless a role is given on first use. '營運' is the operator.
    """

    def __init__(self, db, url=None):
        self.registry = Registry(db)
        self.url = url
        self._tokens = {}
        self.token(OPERATOR, Role.OPERATOR)

    def token(self, name, role=Role.CLIENT, home=None):
        if name not in self._tokens:
            self._tokens[name] = self.registry.add(name, role, home)
        return self._tokens[name]

    def client(self, name, *, url=None, **options):
        return PortalClient(url or self.url, name, token=self.token(name), **options)

    def close(self):
        self.registry.close()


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
