"""Each client's limits (#105, ADR 0039 decision 2, rule 15)."""
import json
import os
import subprocess
import sys
import time

import pytest
from support import Accounts, clean_env

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.http_link import AccessLog, HttpLink, OverQuota, PortalError, Unauthorized
from cloudyfami_portal.identity import Role
from cloudyfami_portal.quota import DEFAULT_QUOTA, RateLimiter
from cloudyfami_portal.transfer import CHUNK_MIN, Transfers


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts, log = Relay(db), Accounts(db), AccessLog(tmp_path / 'access.log')
    accounts.clock = Clock()
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool'),
                    access_log=log, rate=RateLimiter(clock=accounts.clock)).start()
    accounts.url, accounts.log_path = link.url, tmp_path / 'access.log'
    yield accounts
    link.stop()
    log.close()
    relay.close()
    accounts.close()


def test_over_the_messages_a_minute_is_refused_and_the_next_minute_is_fine(portal):
    portal.registry.set_quota('甲', per_minute=3)
    alice = portal.client('甲')
    first = alice.resend(alice.seal(Envelope.new('甲', '乙', '第 1 則')))
    for n in (2, 3):
        alice.send('乙', f'第 {n} 則')
    with pytest.raises(OverQuota) as over:
        alice.send('乙', '第 4 則')
    assert over.value.code == 'rate_limited' and '這一分鐘已經送了 3 則' in str(over.value)
    assert alice.resend(first) is first
    assert portal.client('乙').send('甲', '乙不受甲的上限影響')
    portal.clock.now += 61
    assert alice.send('乙', '下一分鐘')
    logged = [json.loads(line) for line in portal.log_path.read_text(encoding='utf-8').splitlines()]
    assert [entry['status'] for entry in logged if entry.get('quota') == 'rate_limited'] == [429]


def test_a_message_over_the_size_limit_is_refused(portal):
    portal.registry.set_quota('甲', max_message_bytes=100)
    with pytest.raises(OverQuota) as over:
        portal.client('甲').send('乙', 'x' * 200)
    assert over.value.code == 'too_large'
    assert portal.client('甲').send('乙', 'x' * 10)
    logged = [json.loads(line) for line in portal.log_path.read_text(encoding='utf-8').splitlines()]
    assert [entry['status'] for entry in logged if entry.get('quota') == 'too_large'] == [413]


def test_one_client_filling_its_spool_leaves_room_for_the_others(portal, tmp_path):
    portal.registry.set_quota('甲', spool_bytes=CHUNK_MIN + 1000)
    big = tmp_path / 'big.bin'
    big.write_bytes(os.urandom(CHUNK_MIN))
    alice, bob = portal.client('甲'), portal.client('乙')
    alice.send_file('丙', big, chunk_size=CHUNK_MIN)
    with pytest.raises(OverQuota) as over:
        alice.send_file('丙', big, chunk_size=CHUNK_MIN)
    assert over.value.code == 'over_quota'
    assert bob.send_file('丙', big, chunk_size=CHUNK_MIN)


def test_a_disabled_client_is_refused_everything(portal):
    portal.registry.disable('甲')
    alice = portal.client('甲')
    for attempt in (lambda: alice.send('乙', 'x'), lambda: alice.receive(), lambda: alice.contacts(),
                    lambda: alice.status('00' * 16)):
        with pytest.raises(Unauthorized):
            attempt()


def test_the_operator_sets_and_resets_a_clients_limits(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    accounts = Accounts(db)
    accounts.close()

    def admin(*args):
        return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'admin', 'quota', *args,
                               '--db', str(db)], check=False, capture_output=True, text=True, timeout=30,
                              env=clean_env())

    changed = json.loads(admin('甲', '--per-minute', '600', '--spool-mb', '2048').stdout)
    assert changed == {'name': '甲', 'per_minute': 600, 'max_message_bytes': DEFAULT_QUOTA.max_message_bytes,
                       'spool_bytes': 2048 * 1024 * 1024}
    assert json.loads(admin('甲', '--reset').stdout) == {'name': '甲', **DEFAULT_QUOTA.to_json()}
    assert admin('甲', '--per-minute', '0').returncode == 2


def test_files_registered_at_once_cannot_together_pass_the_senders_spool(portal, tmp_path, monkeypatch):
    import threading

    from support import opaque_manifest

    portal.registry.set_quota('甲', spool_bytes=CHUNK_MIN + 1000)
    alice, results = portal.client('甲'), []
    manifests = []
    for n in range(6):
        source = tmp_path / f'{n}.bin'
        source.write_bytes(os.urandom(CHUNK_MIN))
        manifests.append(opaque_manifest(source, '甲', '乙', chunk_size=CHUNK_MIN, created_at=n))

    def register(manifest):
        try:
            alice._call('POST', '/v1/transfers', manifest.to_json())
            results.append('ok')
        except OverQuota:
            results.append('over')

    # Widen the gap between checking the spool and reserving it, so a check outside the transaction loses.
    original = Transfers._in_use

    def slow_in_use(db, sender):
        used = original(db, sender)
        time.sleep(0.05)
        return used

    monkeypatch.setattr(Transfers, '_in_use', staticmethod(slow_in_use))
    threads = [threading.Thread(target=register, args=(manifest,)) for manifest in manifests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ['ok'] + ['over'] * 5


def test_a_transfer_kind_envelope_cannot_come_in_as_a_message(portal):
    portal.registry.set_quota('甲', max_message_bytes=100)
    alice = portal.client('甲')
    sneaky = Envelope.new('甲', '乙', b'x' * 5000, Kind.TRANSFER)
    with pytest.raises(PortalError, match='400'):
        alice._call('POST', '/v1/messages', sneaky.to_json())


def test_a_disabled_client_homed_at_a_base_is_refused_even_when_its_base_sends_for_it(portal):
    portal.token('甲基地', Role.BASE)
    portal.token('住基地的', home='甲基地')
    portal.registry.disable('住基地的')
    assert portal.registry.permission('住基地的', '乙').reason == 'disabled'
    assert portal.registry.permission('乙', '住基地的').reason == 'disabled'
