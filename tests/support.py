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

SRC = Path(__file__).resolve().parents[1] / 'src'
# Clients started by the tests keep their acknowledged ids here, never in the real home folder.
STATE_DIR = tempfile.mkdtemp(prefix='cloudyfami-portal-state-')
atexit.register(shutil.rmtree, STATE_DIR, ignore_errors=True)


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
    probe = PortalClient(f'http://127.0.0.1:{port}', 'probe', timeout=1, retry_delays=())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            probe._call('GET', '/health')
            return process
        except PortalUnreachable:
            time.sleep(0.1)
    process.kill()
    raise AssertionError('relay did not start')
