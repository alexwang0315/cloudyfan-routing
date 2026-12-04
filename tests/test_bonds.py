"""Family bonds (ADR 0045): two families joined by the consent of one member of each, broken by either."""
import threading
from urllib.parse import quote

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.http_link import DeviceRefused, HttpLink
from cloudyfami_portal.operator_console import OperatorConsole


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.db = link.url, db
    for family, people in (('王家族', ('王先生', '王媽媽')), ('林家族', ('林小姐', '林爸爸')), ('陳家族', ('陳一',))):
        accounts.registry.add_family(family)
        for name in people:
            accounts.token(name, customer=family[0] + '家')
            accounts.registry.place(name, family=family)
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def api(portal, who, method, path, body=None):
    return portal.client(who)._call(method, path, body)


def test_a_couple_bonds_their_families_and_either_can_break_it(portal):
    asked = api(portal, '王先生', 'POST', '/v1/bonds', {'with': '林小姐'})
    assert asked['state'] == 'asked' and api(portal, '林爸爸', 'GET', '/v1/family')['bonded'] == []
    with pytest.raises(DeviceRefused, match='找不到給你的'):
        api(portal, '林爸爸', 'POST', f'/v1/bonds/{asked["id"]}/accept')
    api(portal, '林小姐', 'POST', f'/v1/bonds/{asked["id"]}/accept')
    bonded = api(portal, '林爸爸', 'GET', '/v1/family')['bonded']
    assert [item['family'] for item in bonded] == ['王家族']
    assert {member['name'] for member in bonded[0]['members']} == {'王先生', '王媽媽'}
    assert api(portal, '陳一', 'GET', '/v1/family')['bonded'] == []
    with pytest.raises(DeviceRefused, match='只有建立這條紐帶的兩個人'):
        api(portal, '王媽媽', 'DELETE', f'/v1/bonds/{asked["id"]}')
    api(portal, '林小姐', 'DELETE', f'/v1/bonds/{asked["id"]}')
    assert api(portal, '王先生', 'GET', '/v1/family')['bonded'] == []
    [bond] = api(portal, '王媽媽', 'GET', '/v1/bonds')['bonds']
    assert [entry['event'] for entry in bond['log']] == ['asked', 'accepted', 'broken']


def test_bonds_do_not_chain(portal):
    first = api(portal, '王先生', 'POST', '/v1/bonds', {'with': '林小姐'})
    api(portal, '林小姐', 'POST', f'/v1/bonds/{first["id"]}/accept')
    second = api(portal, '林爸爸', 'POST', '/v1/bonds', {'with': '陳一'})
    api(portal, '陳一', 'POST', f'/v1/bonds/{second["id"]}/accept')
    assert [item['family'] for item in api(portal, '王媽媽', 'GET', '/v1/family')['bonded']] == ['林家族']
    assert sorted(item['family'] for item in api(portal, '林爸爸', 'GET', '/v1/family')['bonded']) == ['王家族', '陳家族']


def test_asks_that_make_no_sense_are_refused(portal):
    with pytest.raises(DeviceRefused, match='同一個家族'):
        api(portal, '王先生', 'POST', '/v1/bonds', {'with': '王媽媽'})
    with pytest.raises(DeviceRefused, match='找不到這位成員'):
        api(portal, '王先生', 'POST', '/v1/bonds', {'with': '沒有這個人'})
    asked = api(portal, '王先生', 'POST', '/v1/bonds', {'with': '林小姐'})
    with pytest.raises(DeviceRefused, match='已經有'):
        api(portal, '林爸爸', 'POST', '/v1/bonds', {'with': '王媽媽'})
    api(portal, '林小姐', 'POST', f'/v1/bonds/{asked["id"]}/decline')
    assert api(portal, '王先生', 'GET', '/v1/family')['bonded'] == []


def test_the_operator_sees_every_bond_and_can_break_one(portal):
    asked = api(portal, '王先生', 'POST', '/v1/bonds', {'with': '林小姐'})
    api(portal, '林小姐', 'POST', f'/v1/bonds/{asked["id"]}/accept')
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        [bond] = call(console, 'GET', '/api/bonds')[1]['bonds']
        assert bond['state'] == 'bonded'
        assert call(console, 'POST', f'/api/bonds/{bond["id"]}/break')[0] == 200
    finally:
        console.shutdown()
    assert api(portal, '王先生', 'GET', '/v1/family')['bonded'] == []


def test_with_phase_one_closed_a_family_and_its_bonds_may_message_each_other(portal):
    portal.registry.set_phase_one_open(False)
    assert portal.registry.permission('王先生', '王媽媽').reason == 'same_household'
    portal.token('王阿公', customer='王老家')   # another household of the same family
    portal.registry.place('王阿公', family='王家族')
    assert portal.registry.permission('王先生', '王阿公').reason == 'same_family'
    assert portal.registry.permission('王先生', '林爸爸').reason == 'no_consent'
    asked = api(portal, '王先生', 'POST', '/v1/bonds', {'with': '林小姐'})
    api(portal, '林小姐', 'POST', f'/v1/bonds/{asked["id"]}/accept')
    assert portal.registry.permission('王阿公', '林爸爸').reason == 'bonded'
    assert portal.registry.permission('王阿公', '陳一').reason == 'no_consent'
    api(portal, '王先生', 'DELETE', f'/v1/bonds/{asked["id"]}')
    assert portal.registry.permission('王阿公', '林爸爸').reason == 'no_consent'


def test_with_phase_one_open_what_the_family_rules_would_refuse_is_logged_not_blocked(tmp_path):
    import json

    from cloudyfami_portal.http_link import AccessLog

    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    log = AccessLog(tmp_path / 'access.log')
    link = HttpLink(relay, registry=accounts.registry, access_log=log).start()
    accounts.url = link.url
    try:
        accounts.registry.set_phase_one_open(True)
        accounts.registry.add_family('王家族')
        for name, household in (('王先生', '王家'), ('王阿公', '王老家')):
            accounts.token(name, customer=household)
            accounts.registry.place(name, family='王家族')
        accounts.token('路人', customer='路人家')
        accounts.client('王先生').send('王阿公', '同家族')
        accounts.client('王先生').send('路人', '別家族')
        rows = [json.loads(line) for line in (tmp_path / 'access.log').read_text(encoding='utf-8').splitlines()]
        sends = [row for row in rows if row['path'] == '/v1/messages' and row['status'] == 200]
        assert [row.get('would_refuse') for row in sends[-2:]] == [None, 'no_consent']
    finally:
        link.stop()
        relay.close()
        log.close()
        accounts.close()


def test_a_platform_service_learns_whom_to_serve_first(portal):
    portal.token('hca-王家', customer='王家')
    portal.registry.place('hca-王家', family='王家族')
    portal.token('mrc', customer=None, service=True)
    portal.token('路人', customer='路人家')
    tiers = {name: api(portal, 'mrc', 'GET', f'/v1/clients/{quote(name)}/affiliation')['tier']
             for name in ('hca-王家', '王先生', '路人')}
    assert tiers == {'hca-王家': 1, '王先生': 2, '路人': 3}
    with pytest.raises(Exception, match='403'):
        api(portal, '王先生', 'GET', f'/v1/clients/{quote("路人")}/affiliation')


def test_a_base_carries_its_familys_messages_for_others_before_strangers(tmp_path):
    from cloudyfami_portal import Envelope
    from cloudyfami_portal.gateway import Base, BaseConfig
    from cloudyfami_portal.identity import Registry, Role
    from cloudyfami_portal.lora_link import Priority

    registry = Registry(tmp_path / 'base.sqlite3', at_base=True)
    registry.add_family('王家族')
    registry.add_family('林家族')
    for name, family in (('王先生', '王家族'), ('王阿公', '王家族'), ('林小姐', '林家族'), ('陳一', None)):
        registry.add(name, Role.CLIENT, 'base-王' if name == '王先生' else None, customer=name[0] + '家')
        if family:
            registry.place(name, family=family)
    bond = registry.bonds.ask('王先生', '王家族', '林小姐', '林家族')
    registry.bonds.answer(bond.id, '林小姐', True)
    base = Base.__new__(Base)
    base.registry = registry
    base.config = BaseConfig('base-王', homes={'王先生': 'base-王', '王阿公': 'base-阿公', '林小姐': 'base-林', '陳一': 'base-陳'})
    assert base._lora_priority(Envelope.new('王先生', '陳一', 'x')) is None
    assert base._lora_priority(Envelope.new('王阿公', '陳一', 'x')) is Priority.FAMILY
    assert base._lora_priority(Envelope.new('林小姐', '陳一', 'x')) is Priority.BONDED
    assert base._lora_priority(Envelope.new('陳一', '陳一', 'x')) is Priority.OTHERS
    registry.close()
