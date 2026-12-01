import base64
import dataclasses
import os
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from support import clean_env, opaque_manifest
from test_offline_redelivery import Clock

from cloudyfami_portal import DeliveryPolicy, Envelope, Relay
from cloudyfami_portal.cli import _keep_tidy
from cloudyfami_portal.http_link import AccessLog
from cloudyfami_portal.relay import Conflict, NotFound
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


def test_content_is_gone_once_a_message_settles_and_its_metadata_stays(tmp_path, relay, clock):
    acked, expired = Envelope.new('甲', '乙', '收到就刪'), Envelope.new('甲', '丙', '沒人來領')
    for envelope in (acked, expired):
        relay.submit(envelope, 'test')
    relay.claim('乙', 'test')
    relay.ack('乙', acked.message_id, 'test')
    clock.now += HOUR + 1
    relay.sweep()
    for envelope, state in ((acked, 'acked'), (expired, 'expired')):
        record = relay.status(envelope.message_id)
        assert (record['state'], record['sender'], record['size'], record['sha256']) == (
            state, '甲', envelope.size, envelope.sha256)
    assert relay.submit(acked, 'test').value == 'acked'
    with sqlite3.connect(tmp_path / 'portal.sqlite3') as db:
        assert db.execute('SELECT COUNT(*) FROM messages WHERE length(body) > 0').fetchone()[0] == 0
    db.close()
    _keep_tidy(relay, Transfers(relay, tmp_path / 'spool'), 0, done())
    stored = b''.join(path.read_bytes() for path in tmp_path.glob('portal.sqlite3*'))
    assert acked.message_id in stored and acked.body not in stored and expired.body not in stored


def done():
    stop = threading.Event()
    stop.set()
    return stop


def test_content_settled_before_this_version_is_cleared_when_the_database_opens(tmp_path, clock):
    path = tmp_path / 'old.sqlite3'
    relay = Relay(path, clock=clock)
    old = Envelope.new('甲', '乙', '舊版就結束的')
    relay.submit(old, 'test')
    relay.claim('乙', 'test')
    relay.ack('乙', old.message_id, 'test')
    with relay.transaction() as db:
        db.execute('UPDATE messages SET body = ? WHERE message_id = ?', (old.body, old.message_id))
    relay.close()
    reopened = Relay(path, clock=clock)
    try:
        with reopened.transaction() as db:
            assert db.execute('SELECT body FROM messages').fetchone()['body'] == b''
        assert reopened.status(old.message_id)['state'] == 'acked'
    finally:
        reopened.close()


def test_a_finished_transfer_keeps_who_and_a_hash_but_not_its_sealed_file_details(tmp_path, relay, clock):
    transfers = Transfers(relay, tmp_path / 'spool')
    source = tmp_path / 'small.bin'
    source.write_bytes(os.urandom(CHUNK_MIN))
    manifest = dataclasses.replace(opaque_manifest(source, '甲', '乙', chunk_size=CHUNK_MIN, created_at=int(clock())),
                                   sealed=os.urandom(120))
    transfers.create(manifest, 'test')
    transfers.put_chunk(manifest.transfer_id, 0, source.read_bytes(), 'test')
    [envelope] = relay.claim('乙', 'test')
    relay.ack('乙', envelope.message_id, 'test')
    kept = transfers.manifest(manifest.transfer_id)
    assert (kept.sender, kept.recipient, kept.size) == ('甲', '乙', manifest.size)
    assert kept.sealed != manifest.sealed and len(kept.sealed) == 32
    with relay.transaction() as db:
        stored = b''.join(bytes(row['manifest']) for row in db.execute('SELECT manifest FROM transfers'))
    assert base64.b64encode(manifest.sealed) not in stored
    assert transfers.create(manifest, 'test')['state'] == 'done'
    with pytest.raises(Conflict):
        transfers.create(dataclasses.replace(manifest, sealed=b'other' * 10), 'test')



def test_metadata_is_kept_for_365_days_by_default_and_then_forgotten(relay, clock):
    from cloudyfami_portal.cli import build_parser

    days = build_parser().parse_args(['serve', '--db', 'x']).retention_days
    assert days == 365
    acked = Envelope.new('甲', '乙', '一年後就忘')
    relay.submit(acked, 'test')
    relay.claim('乙', 'test')
    relay.ack('乙', acked.message_id, 'test')
    clock.now += days * 86400 - 60
    assert relay.prune(days * 86400) == 0
    clock.now += 120
    assert relay.prune(days * 86400) == 1
    with pytest.raises(NotFound):
        relay.status(acked.message_id)


def test_the_access_log_holds_neither_tokens_nor_content(tmp_path):
    from support import Accounts

    from cloudyfami_portal.http_link import HttpLink

    db = tmp_path / 'portal.sqlite3'
    relay, accounts, log = Relay(db), Accounts(db), AccessLog(tmp_path / 'access.log')
    link = HttpLink(relay, registry=accounts.registry, access_log=log).start()
    accounts.url = link.url
    try:
        accounts.client('甲').send('乙', '不該出現在紀錄裡的內容')
        accounts.client('乙').receive(wait=2)
    finally:
        link.stop()
        log.close()
        relay.close()
    written = (tmp_path / 'access.log').read_text(encoding='utf-8')
    assert '/v1/messages' in written
    for name in ('甲', '乙'):
        assert accounts.token(name) not in written
    assert 'cfp_' not in written and '不該出現' not in written
    accounts.close()


def test_a_transfer_that_never_finished_uploading_loses_its_sealed_details_at_the_next_cleanup(tmp_path, relay, clock):
    transfers = Transfers(relay, tmp_path / 'spool')
    source = tmp_path / 'small.bin'
    source.write_bytes(os.urandom(CHUNK_MIN))
    manifest = dataclasses.replace(opaque_manifest(source, '甲', '乙', chunk_size=CHUNK_MIN, created_at=int(clock())),
                                   sealed=os.urandom(120))
    transfers.create(manifest, 'test')
    clock.now += HOUR + 1
    assert transfers.record(manifest.transfer_id)['state'] == 'expired'
    _keep_tidy(relay, transfers, 0, done())
    assert len(transfers.manifest(manifest.transfer_id).sealed) == 32


def test_emptying_the_write_ahead_log_does_not_wait_for_a_reader(tmp_path, relay):
    relay.submit(Envelope.new('甲', '乙', 'x'), 'test')
    reader = sqlite3.connect(tmp_path / 'portal.sqlite3')
    try:
        reader.execute('BEGIN')
        reader.execute('SELECT COUNT(*) FROM messages').fetchone()
        started = time.monotonic()
        assert relay.checkpoint() is False and time.monotonic() - started < 1
    finally:
        reader.close()
    assert relay.checkpoint() is True
