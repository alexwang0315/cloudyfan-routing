"""本名 (2026-12-09): a person's own name on the family roster, kept by themselves or their family's host and read
by each household's HCA (hca-agent kinship, `full_name`); what each household calls them is never kept here."""
import sqlite3
import threading

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.http_link import DeviceRefused, HttpLink
from cloudyfami_portal.identity import FULL_NAME_MAX, Registry, Role
from cloudyfami_portal.operator_console import OperatorConsole


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.db = link.url, db
    registry = accounts.registry
    registry.add_family('王家族')
    registry.add_family('李家族')
    for name, household in (('王爺爺', '王家老家'), ('王舅公', '舅公家'), ('王小妹', '舅公家')):
        accounts.token(name, customer=household)
        registry.place(name, family='王家族')
    accounts.token('hca-舅公家', customer='舅公家', hca=True)
    registry.place('hca-舅公家', family='王家族')
    accounts.token('李阿姨', customer='李家')
    registry.place('李阿姨', family='李家族')
    registry.set_host('王家族', '王舅公')
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def roster(client):
    return {member['name']: member.get('full_name') for member in client.me()['members']}


def test_the_person_or_the_host_writes_it_and_every_home_reads_it(portal):
    assert portal.client('王爺爺').set_full_name('王爺爺', '  王  大明 ') == {'name': '王爺爺', 'full_name': '王 大明'}
    portal.client('王舅公').set_full_name('王小妹', '王小美')
    hca = roster(portal.client('hca-舅公家'))
    assert (hca['王爺爺'], hca['王小妹'], hca['王舅公']) == ('王 大明', '王小美', None)
    me = portal.client('王小妹').me()
    assert (me['full_name'], me['host']) == ('王小美', '王舅公')
    family = {member['name']: member['full_name'] for member in portal.client('王小妹')._call('GET', '/v1/family')['members']}
    assert family['王爺爺'] == '王 大明'
    portal.client('王小妹').set_full_name('王小妹', '')      # an empty name clears it
    assert roster(portal.client('王爺爺'))['王小妹'] is None


def test_no_one_else_writes_it(portal):
    with pytest.raises(DeviceRefused, match='本人或家族主持人'):
        portal.client('王小妹').set_full_name('王爺爺', '王大明')     # same family, not the host
    with pytest.raises(DeviceRefused, match='本人或家族主持人'):
        portal.client('李阿姨').set_full_name('王小妹', '王小美')     # another family
    with pytest.raises(DeviceRefused, match='本人或家族主持人'):
        portal.client('王舅公').set_full_name('李阿姨', '李美華')     # a host, of another family
    with pytest.raises(DeviceRefused, match='只有家族裡的人有本名'):
        portal.client('王舅公').set_full_name('hca-舅公家', '舅公家的 HCA')
    with pytest.raises(DeviceRefused, match=f'最多 {FULL_NAME_MAX} 個字'):
        portal.client('王爺爺').set_full_name('王爺爺', '王' * (FULL_NAME_MAX + 1))
    assert set(roster(portal.client('王爺爺')).values()) == {None}


def test_the_operator_sees_it(portal):
    portal.client('王爺爺').set_full_name('王爺爺', '王大明')
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        people = {person['name']: person for person in call(console, 'GET', '/api/people')[1]['people']}
    finally:
        console.shutdown()
    assert people['王爺爺']['full_name'] == '王大明' and people['王小妹']['full_name'] is None


def test_a_database_from_before_gets_the_column(tmp_path):
    db = tmp_path / 'old.sqlite3'
    with sqlite3.connect(db) as old:
        old.execute('CREATE TABLE principals (name TEXT PRIMARY KEY, role TEXT NOT NULL, home TEXT,'
                    ' token_sha256 TEXT UNIQUE, disabled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,'
                    ' rotated_at REAL)')
        old.execute("INSERT INTO principals (name, role, created_at) VALUES ('甲', 'client', 0)")
    registry = Registry(db)
    try:
        assert registry.get('甲').full_name is None
        registry.set_full_name('甲', '陳甲一')
        assert registry.get('甲').full_name == '陳甲一' and registry.get('甲').role is Role.CLIENT
    finally:
        registry.close()
