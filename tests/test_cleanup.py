import os
import subprocess
import sys
import time

import pytest
from support import clean_env, opaque_manifest
from test_offline_redelivery import Clock

from cloudyfami_portal import DeliveryPolicy, Envelope, Relay
from cloudyfami_portal.http_link import AccessLog
from cloudyfami_portal.relay import NotFound
from cloudyfami_portal.transfer import CHUNK_MIN, Transfers

HOUR = 3600


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def relay(tmp_path, clock):
    relay = Relay(tmp_path / 'portal.sqlite3', clock=clock, policy=DeliveryPolicy(ack_timeout=30, ttl=HOUR))
    yield relay
    relay.close()


def test_only_messages_settled_longer_ago_than_the_retention_are_forgotten(relay, clock):
    acked = Envelope.new('甲', '乙', '早就收到')
    relay.submit(acked, 'test')
    relay.claim('乙', 'test')
    relay.ack('乙', acked.message_id, 'test')
    expired = Envelope.new('甲', '丙', '沒人來領')
    relay.submit(expired, 'test')
    clock.now += HOUR + 60
    relay.sweep()
    clock.now += HOUR
    waiting = Envelope.new('甲', '丁', '還在路上')
    relay.submit(waiting, 'test')
    clock.now += 30

    assert relay.prune(2 * HOUR) == 1
    with pytest.raises(NotFound):
        relay.status(acked.message_id)
    assert relay.status(expired.message_id)['state'] == 'expired'
    assert relay.status(waiting.message_id)['state'] == 'queued'
    assert {item['id'] for item in relay.transmissions()} == {expired.id, waiting.id}


def test_retention_shorter_than_the_time_to_live_is_refused(relay):
    with pytest.raises(ValueError, match='time to live'):
        relay.prune(HOUR - 1)


def test_finished_transfers_and_orphaned_spool_folders_are_removed_once_old(tmp_path, relay, clock):
    spool = tmp_path / 'spool'
    transfers = Transfers(relay, spool)
    source = tmp_path / 'small.bin'
    source.write_bytes(os.urandom(CHUNK_MIN))
    manifest = opaque_manifest(source, '甲', '乙', chunk_size=CHUNK_MIN, created_at=int(clock()))
    transfers.create(manifest, 'test')
    transfers.put_chunk(manifest.transfer_id, 0, source.read_bytes(), 'test')
    [envelope] = relay.claim('乙', 'test')
    relay.ack('乙', envelope.message_id, 'test')
    assert transfers.record(manifest.transfer_id)['state'] == 'done'
    old_orphan, new_orphan = spool / ('ab' * 16), spool / ('cd' * 16)
    old_orphan.mkdir()
    new_orphan.mkdir()
    long_ago = time.time() - 3 * HOUR
    os.utime(old_orphan, (long_ago, long_ago))

    assert transfers.prune(2 * HOUR) == 0
    clock.now += 2 * HOUR + 1
    assert transfers.prune(2 * HOUR) == 1
    assert transfers.list() == []
    assert not old_orphan.exists() and new_orphan.exists()


def test_the_access_log_rotates_to_one_previous_file(tmp_path):
    path = tmp_path / 'access.log'
    log = AccessLog(path, max_bytes=300)
    for n in range(20):
        log.write({'n': n, 'path': '/v1/inbox/乙'})
    log.close()
    current = path.read_text(encoding='utf-8').splitlines()
    previous = (tmp_path / 'access.log.1').read_text(encoding='utf-8').splitlines()
    assert path.stat().st_size <= 300 and (tmp_path / 'access.log.1').stat().st_size <= 300
    assert '"n": 19' in current[-1]
    numbers = [int(line.split('"n": ')[1].split(',')[0]) for line in previous + current]
    assert numbers == list(range(numbers[0], 20))


def test_serve_refuses_a_retention_shorter_than_the_time_to_live(tmp_path):
    result = subprocess.run(
        [sys.executable, '-B', '-m', 'cloudyfami_portal', 'serve', '--db', str(tmp_path / 'p.sqlite3'),
         '--retention-days', '1'], env=clean_env(), capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode != 0 and 'retention-days' in result.stderr
