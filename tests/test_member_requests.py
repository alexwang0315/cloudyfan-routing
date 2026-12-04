"""A family asks Cloudyfami to add a member; the operator approves or turns it down (ADR 0045)."""
import threading

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay, joining
from cloudyfami_portal.http_link import DeviceRefused, HttpLink, PortalClient
from cloudyfami_portal.operator_console import OperatorConsole


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.db = link.url, db
    accounts.registry.add_family('王家族')
    accounts.token('爸爸', customer='王家')
    accounts.registry.place('爸爸', family='王家族')
    accounts.token('外人', customer='李家')
    console = OperatorConsole(db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    accounts.console = console
    yield accounts
    console.shutdown()
    link.stop()
    relay.close()
    accounts.close()


def ask(portal, who, **fields):
    return portal.client(who)._call('POST', '/v1/member-requests', fields)


def requests_of(portal, who):
    return portal.client(who)._call('GET', '/v1/member-requests')['requests']


def test_an_approved_member_joins_the_family_with_an_invite_the_asker_sees_once(portal):
    filed = ask(portal, '爸爸', name='阿嬤', title='阿嬤', note='住在樓下')
    assert filed['status'] == 'pending' and filed['household'] == '王家'
    [pending] = call(portal.console, 'GET', '/api/member-requests')[1]['pending']
    status, approved = call(portal.console, 'POST', f'/api/member-requests/{pending["id"]}/approve')
    assert status == 200 and approved['name'] == '阿嬤'
    [seen] = requests_of(portal, '爸爸')
    assert seen['status'] == 'approved' and seen['invite_code'] == approved['code']
    assert 'invite_code' not in requests_of(portal, '爸爸')[0], 'the asker sees the code once'
    name, token = joining.redeem(portal.url, approved['code'], '阿嬤的手機')
    me = PortalClient(portal.url, name, token=token)._call('GET', '/v1/me')
    assert (me['name'], me['family'], me['title'], me['household']) == ('阿嬤', '王家族', '阿嬤', '王家')
    assert [device['label'] for device in me['devices']] == ['阿嬤的手機']


def test_a_request_turned_down_says_why(portal):
    filed = ask(portal, '爸爸', name='表哥')
    status, body = call(portal.console, 'POST', f'/api/member-requests/{filed["id"]}/reject', {'reason': ''})
    assert status == 400 and '原因' in body['error']
    assert call(portal.console, 'POST', f'/api/member-requests/{filed["id"]}/reject',
                {'reason': '請本人先電話確認'})[0] == 200
    [seen] = requests_of(portal, '爸爸')
    assert (seen['status'], seen['reason']) == ('rejected', '請本人先電話確認')
    assert portal.registry.get('表哥') is None


def test_only_a_family_member_may_ask_and_names_must_be_free(portal):
    with pytest.raises(DeviceRefused, match='不屬於任何家族'):
        ask(portal, '外人', name='朋友')
    with pytest.raises(DeviceRefused, match='已經有人用了'):
        ask(portal, '爸爸', name='外人')
    ask(portal, '爸爸', name='阿公')
    with pytest.raises(DeviceRefused, match='在等審核'):
        ask(portal, '爸爸', name='阿公')
    assert requests_of(portal, '外人') == []


def test_only_people_may_ask_for_their_own_family_s_households_and_hca_names_are_kept(portal):
    portal.token('hca-王家', customer='王家')
    portal.registry.place('hca-王家', family='王家族')
    with pytest.raises(DeviceRefused, match='只有家族裡的人'):
        ask(portal, 'hca-王家', name='新的人')
    with pytest.raises(DeviceRefused, match='不能用'):
        ask(portal, '爸爸', name='hca-李家')
    with pytest.raises(DeviceRefused, match='不是你們家族的戶'):
        ask(portal, '爸爸', name='阿姨', household='李家')
    assert ask(portal, '爸爸', name='阿姨', household='王家')['household'] == '王家'
