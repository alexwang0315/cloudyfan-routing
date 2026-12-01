"""Research mode (#104, ADR 0039 decision 2, rule 14): open among research clients, cut off from the rest."""
import hashlib
import subprocess
import sys

import pytest
from support import Accounts, clean_env, free_port
from test_messaging_permission import call

from cloudyfami_portal import Relay
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.http_link import HttpLink, NotPermitted
from cloudyfami_portal.identity import RegistryError
from cloudyfami_portal.permission import Party, permitted
from cloudyfami_portal.transfer import Transfers


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool')).start()
    accounts.url, accounts.relay = link.url, relay
    accounts.token('研究手機', customer='研究者家', research=True)
    accounts.token('錄製搬運', customer='實驗室', research=True)
    accounts.token('王一', customer='王家')
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def test_research_clients_move_a_raw_recording_between_them_without_any_consent(portal, tmp_path):
    recording = tmp_path / 'rc5-radar.bin'
    recording.write_bytes(bytes(range(256)) * 4000)
    mover, phone = portal.client('錄製搬運'), portal.client('研究手機')
    _, info = mover.send_file('研究手機', recording)
    [arrived] = phone.receive(wait=2)
    assert arrived.kind is Kind.TRANSFER
    saved = tmp_path / 'saved.bin'
    phone.fetch(arrived, saved)
    assert hashlib.sha256(saved.read_bytes()).hexdigest() == info.sha256
    assert phone.send('錄製搬運', '收到了')


@pytest.mark.parametrize(('sender', 'recipient'), [('研究手機', '王一'), ('王一', '研究手機')])
def test_nothing_crosses_between_research_and_other_clients_either_way(portal, sender, recipient):
    with pytest.raises(NotPermitted) as refused:
        portal.client(sender).send(recipient, '越界')
    assert refused.value.reason == 'research_boundary'
    status, reply = call(portal, 'PUT', f'/v1/contacts/{sender}/{recipient}', sender)
    assert (status, reply['code']) == (403, 'not_permitted')


def test_the_rule_puts_research_before_every_other_check():
    research = Party('研究HCA', '研究者家', research=True)
    assert permitted(research, Party('搬運', '別家', research=True), set(), Kind.TRANSFER).reason == 'research'
    for other in (Party('mrc', None, service=True), Party('王一', '研究者家'), Party('代理', '研究者家', external=True)):
        assert permitted(research, other, set()).reason == 'research_boundary'
        assert permitted(other, research, set()).reason == 'research_boundary'


def test_only_the_operator_sets_research_mode(portal):
    for method, path in (('POST', '/v1/principals/王一'), ('PUT', '/v1/research/王一'), ('PUT', '/v1/clients/王一')):
        assert call(portal, method, path, '王一', {'research': True})[0] in (404, 405)
    assert not portal.registry.get('王一').research
    with pytest.raises(RegistryError):
        portal.registry.set('王一', hca=True, research=True)
    assert portal.registry.set('王一', research=True).research


def serve(db, *extra):
    return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'serve', '--db', str(db),
                           '--port', str(free_port()), *extra],
                          check=False, capture_output=True, text=True, timeout=30, env=clean_env())


def test_research_clients_need_their_own_instance_and_database(tmp_path):
    mixed = tmp_path / 'mixed.sqlite3'
    accounts = Accounts(mixed)
    accounts.token('研究手機', research=True)
    accounts.close()
    normal = serve(mixed)
    assert normal.returncode != 0 and '研究模式的客戶端' in normal.stderr and '研究手機' in normal.stderr
    research = serve(mixed, '--research')
    assert research.returncode != 0 and '一般客戶端' in research.stderr
