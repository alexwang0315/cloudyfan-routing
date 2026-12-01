import subprocess
import sys
from pathlib import Path

import pytest
from support import clean_env, free_port

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'cloud-tunnel'

# Stands in for cloudflared: refused with a 429 the first FAIL_TIMES starts, then reports an address.
FAKE_CLOUDFLARED = '''#!/usr/bin/env bash
n=$(cat "$COUNTER" 2>/dev/null || echo 0)
echo $((n + 1)) >"$COUNTER"
if (( n < FAIL_TIMES )); then
  echo 'ERR failed to request quick Tunnel: status_code="429 Too Many Requests"'
  exit 1
fi
echo 'INF |  https://fake-test-tunnel.trycloudflare.com  |'
exec sleep 60
'''


@pytest.fixture
def tunnel(tmp_path):
    """Run the script against the fake cloudflared, with data and port private to this test."""
    fake = tmp_path / 'cloudflared'
    fake.write_text(FAKE_CLOUDFLARED)
    fake.chmod(0o755)
    port = free_port()

    def run(command, *args, fail_times=0, delays=''):
        env = clean_env(CLOUDYFAMI_PORTAL_DATA=str(tmp_path / 'data'), CLOUDYFAMI_PORTAL_PORT=str(port),
                        PYTHON=sys.executable, CLOUDFLARED=str(fake), COUNTER=str(tmp_path / 'starts'),
                        FAIL_TIMES=str(fail_times), CLOUDYFAMI_TUNNEL_RETRY_DELAYS=delays)
        return subprocess.run(['bash', str(SCRIPT), command, *args], env=env, capture_output=True, text=True,
                              timeout=60, check=False)

    yield run
    run('stop')


def test_start_retries_after_a_rate_limit_and_reports_the_address(tmp_path, tunnel):
    result = tunnel('start', fail_times=2, delays='0 0 0')
    assert result.returncode == 0, result.stderr
    assert result.stderr.count('rate limited by Cloudflare (429); retrying') == 2
    assert 'portal: https://fake-test-tunnel.trycloudflare.com' in result.stdout
    assert (tmp_path / 'starts').read_text().strip() == '3'
    assert (tmp_path / 'data' / 'tunnel-failed.log').read_text().count('429') == 2


def test_start_gives_up_after_the_listed_retries(tmp_path, tunnel):
    result = tunnel('start', fail_times=9, delays='0')
    assert result.returncode == 1
    assert 'tunnel failed: rate limited by Cloudflare (429), 2 attempts' in result.stderr
    assert not (tmp_path / 'data' / 'tunnel.pid').exists()


def test_admin_registers_principals_in_the_relay_database(tmp_path, tunnel):
    added = tunnel('admin', 'add', '甲', '--role', 'client')
    assert added.returncode == 0 and added.stdout.startswith('cfp_'), added.stderr
    assert (tmp_path / 'data' / 'cloud.sqlite3').exists()
    assert tunnel('admin', 'list').stdout == '甲 client 還沒分戶\n'
