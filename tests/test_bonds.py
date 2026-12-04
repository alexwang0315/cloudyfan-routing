"""Family bonds (ADR 0045): two families joined by the consent of one member of each, broken by either."""
import threading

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
