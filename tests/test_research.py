"""Research mode (#104, ADR 0039 decision 2, rule 14): open among research clients, cut off from the rest."""
import hashlib
import subprocess
import sys

import pytest
from support import Accounts, clean_env, free_port

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.cli import SettingsError, _claim_spool
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.gateway import Base, BaseConfig
from cloudyfami_portal.http_link import HttpLink
from cloudyfami_portal.identity import Registry, RegistryError
from cloudyfami_portal.permission import Party, permitted
from cloudyfami_portal.transfer import Transfers


@pytest.fixture
def research(tmp_path):
    """A research instance: its own database and spool, research clients only."""
    db = tmp_path / 'research.sqlite3'
    relay, accounts = Relay(db), Accounts(db, cast=())
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'research.spool')).start()
    accounts.url = link.url
    accounts.token('研究手機', customer='研究者家', research=True)
    accounts.token('錄製搬運', customer='實驗室', research=True)
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def test_research_clients_move_a_raw_recording_between_them_without_any_consent(research, tmp_path):
    recording = tmp_path / 'rc5-radar.bin'
    recording.write_bytes(bytes(range(256)) * 4000)
    mover, phone = research.client('錄製搬運'), research.client('研究手機')
    _, info = mover.send_file('研究手機', recording)
    [arrived] = phone.receive(wait=2)
    assert arrived.kind is Kind.TRANSFER
    saved = tmp_path / 'saved.bin'
    phone.fetch(arrived, saved)
    assert hashlib.sha256(saved.read_bytes()).hexdigest() == info.sha256
    assert phone.send('錄製搬運', '收到了')


def test_the_rule_puts_research_before_every_other_check():
    lab = Party('研究HCA', '研究者家', research=True)
    assert permitted(lab, Party('搬運', '別家', research=True), set(), Kind.TRANSFER).reason == 'research'
    for other in (Party('mrc', None, service=True), Party('王一', '研究者家'), Party('代理', '研究者家', external=True)):
        assert permitted(lab, other, set()).reason == 'research_boundary'
        assert permitted(other, lab, set()).reason == 'research_boundary'


def test_a_database_holds_one_kind_of_instance_and_says_so(tmp_path):
    registry = Registry(tmp_path / 'normal.sqlite3')
    try:
        assert registry.research is None
        registry.add('王一', 'client', customer='王家')
        assert registry.research is False
        for attempt in (lambda: registry.add('研究手機', 'client', research=True),
                        lambda: registry.set('王一', research=True), lambda: registry.claim_mode(True)):
            with pytest.raises(RegistryError, match='一般實例'):
                attempt()
        assert not registry.get('王一').research
        registry.add('甲基地', 'base')
    finally:
        registry.close()


@pytest.mark.parametrize('base_kind', ['research', 'normal'])
def test_a_base_refuses_the_other_kind_both_ways_even_when_its_cloud_was_set_up_wrong(tmp_path, base_kind):
    """The cloud lets dave reach alice (it thinks they are alike); the base, which knows better, refuses."""
    here_research = base_kind == 'research'
    registry = Registry(tmp_path / 'base.sqlite3', at_base=True)
    relay = Relay(tmp_path / 'base.sqlite3')
    try:
        registry.add('alice', 'client', '甲基地', customer='王家', research=here_research)
        registry.replace_cloud_copy([Party('alice', '王家'), Party('dave', '王家', research=not here_research)], set())
        base = Base(BaseConfig('甲基地', {'alice': '甲基地', 'dave': 'cloud'}), relay, Transfers(relay, tmp_path / 's'),
                    registry=registry)
        incoming = Envelope.new('dave', 'alice', '從別種實例來的')
        assert base._arrived(incoming, 'cloud', 3) is False
        assert not relay.exists(incoming.message_id)
        assert registry.permission('alice', 'dave').reason == 'research_boundary'
        assert registry.permission('dave', 'alice').reason == 'research_boundary'
    finally:
        relay.close()
        registry.close()


def serve(db, *extra):
    return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'serve', '--db', str(db),
                           '--port', str(free_port()), *extra],
                          check=False, capture_output=True, text=True, timeout=30, env=clean_env())


def test_each_kind_of_instance_needs_its_own_database_and_spool(tmp_path):
    normal = tmp_path / 'normal.sqlite3'
    Accounts(normal).close()
    refused = serve(normal, '--research')
    assert refused.returncode != 0 and '一般實例' in refused.stderr and 'Traceback' not in refused.stderr
    spool = tmp_path / 'shared.spool'
    _claim_spool(spool, normal)
    _claim_spool(spool, normal)
    with pytest.raises(SettingsError, match='已經屬於'):
        _claim_spool(spool, tmp_path / 'lab.sqlite3')


def test_a_failed_registration_does_not_decide_what_kind_a_new_database_is(tmp_path):
    registry = Registry(tmp_path / 'new.sqlite3')
    try:
        with pytest.raises(RegistryError):
            registry.add('X', 'client', research=True, hca=True)
        assert registry.research is None
        registry.add('王一', 'client')
        assert registry.research is False
    finally:
        registry.close()


def test_a_research_client_at_a_base_is_refused_over_http_when_writing_to_the_other_kind(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    from cloudyfami_portal.http_link import NotPermitted
    from cloudyfami_portal.sealing import public_bytes

    db = tmp_path / 'base.sqlite3'
    # Keys of its own: other tests' alice may have pinned another dave in the shared state folder.
    relay, accounts = Relay(db), Accounts(db, at_base=True, cast=(), state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    try:
        accounts.token('alice', customer='王家', research=True)
        accounts.registry.replace_cloud_copy([Party('dave', '王家')], set())
        accounts.registry.keys.put('dave', public_bytes(X25519PrivateKey.generate()))
        with pytest.raises(NotPermitted) as refused:
            accounts.client('alice').send('dave', '越界')
        assert refused.value.reason == 'research_boundary'
    finally:
        link.stop()
        relay.close()
        accounts.close()
