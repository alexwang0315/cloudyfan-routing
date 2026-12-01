"""Messaging permission (#98) through HTTP: who may message whom, and how consents are given."""
import json
from urllib import error, parse, request

import pytest
from support import Accounts

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.http_link import AccessLog, HttpLink, NotPermitted
from cloudyfami_portal.identity import Role
from cloudyfami_portal.transfer import Transfers


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    log = AccessLog(tmp_path / 'access.log')
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool'),
                    access_log=log).start()
    accounts.url, accounts.relay, accounts.log_path = link.url, relay, tmp_path / 'access.log'
    for name, customer in (('王一', '王家'), ('王二', '王家'), ('李一', '李家'), ('陳一', '陳家')):
        accounts.token(name, customer=customer)
    accounts.token('王家代理', customer='王家', external=True)
    accounts.token('mrc', customer=None, service=True)
    yield accounts
    link.stop()
    relay.close()
    log.close()
    accounts.close()


def call(portal, method, path, who, body=None):
    """One request with the token of `who`; returns (status, decoded JSON)."""
    headers = {'Content-Type': 'application/json', 'Authorization': f'Bearer {portal.token(who)}'}
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(portal.url + parse.quote(path), data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read())
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def consent(portal, client, peer, *, who=None, withdraw=False):
    return call(portal, 'DELETE' if withdraw else 'PUT', f'/v1/contacts/{client}/{peer}', who or client)


def test_contacts_list_whom_a_client_may_message_and_the_requests_waiting(portal):
    assert consent(portal, '王一', '李一')[1]['relation'] == 'i_asked'
    consent(portal, '陳一', '王一')
    status, listing = call(portal, 'GET', '/v1/contacts/王一', '王一')
    assert status == 200
    assert listing == {'client': '王一', 'household': '王家', 'asked_me': ['陳一'], 'i_asked': ['李一'],
                       'contacts': [{'name': 'mrc', 'reason': 'service'},
                                    {'name': '王二', 'reason': 'same_household'},
                                    {'name': '王家代理', 'reason': 'same_household'}]}
    status, reply = consent(portal, '李一', '王一')
    assert (status, reply['relation'], reply['consented']) == (200, 'mutual', True)
    assert {'name': '王一', 'reason': 'mutual'} in call(portal, 'GET', '/v1/contacts/李一', '李一')[1]['contacts']
    status, reply = consent(portal, '李一', '王一', withdraw=True)
    assert (status, reply['relation'], reply['consented']) == (200, 'asked_me', False)


def test_only_the_client_or_its_base_may_read_or_change_its_contacts(portal):
    portal.token('甲基地', Role.BASE)
    portal.token('alice', Role.CLIENT, home='甲基地', customer='艾家')
    for who in ('王二', '甲基地', '營運'):
        assert call(portal, 'GET', '/v1/contacts/王一', who)[1]['code'] == 'forbidden'
        assert consent(portal, '王一', '李一', who=who)[1]['code'] == 'forbidden'
    assert consent(portal, 'alice', '李一', who='甲基地')[1]['relation'] == 'i_asked'
    assert call(portal, 'GET', '/v1/contacts/alice', '甲基地')[1]['i_asked'] == ['李一']


def test_a_consent_to_ones_household_or_a_service_has_no_effect_and_says_so(portal):
    status, reply = consent(portal, '王一', '王二')
    assert (status, reply['relation']) == (200, 'same_household') and '沒有作用' in reply['note']
    assert '沒有作用' in consent(portal, '李一', 'mrc')[1]['note']


def test_consents_with_external_agents_unknown_names_or_oneself_are_refused(portal):
    for client, peer in (('王家代理', '李一'), ('李一', '王家代理')):
        status, reply = consent(portal, client, peer)
        assert (status, reply['code'], reply['reason']) == (403, 'not_permitted', 'external')
    assert consent(portal, '王家代理', '王一')[0] == 200
    for peer in ('nobody', '王一', '營運'):
        assert consent(portal, '王一', peer)[0] == 400
    assert consent(portal, '王家代理', '李一', withdraw=True)[0] == 200


def test_only_bases_and_operators_read_the_whole_directory(portal):
    consent(portal, '王一', '李一')
    assert call(portal, 'GET', '/v1/directory', '王一')[1]['code'] == 'forbidden'
    portal.token('甲基地', Role.BASE)
    for who in ('甲基地', '營運'):
        status, directory = call(portal, 'GET', '/v1/directory', who)
        assert status == 200 and directory['consents'] == [{'granter': '王一', 'peer': '李一'}]
        clients = {item['name']: item for item in directory['clients']}
        assert clients['mrc'] == {'name': 'mrc', 'customer': None, 'external': False, 'service': True, 'hca': False,
                                  'research': False, 'home': None}
        assert clients['王家代理']['external'] and '甲基地' not in clients and '營運' not in clients


def test_only_a_base_may_submit_a_receipt(portal):
    portal.token('甲基地', Role.BASE)
    receipt = Envelope.new('王二', '王一', bytes(16), Kind.RECEIPT)
    status, reply = call(portal, 'POST', '/v1/messages', '王二', receipt.to_json())
    assert (status, reply['code']) == (403, 'forbidden') and not portal.relay.exists(receipt.message_id)
    assert call(portal, 'POST', '/v1/messages', '甲基地', receipt.to_json())[0] == 200


def refused_send(portal, sender, recipient):
    """Send as `sender`, expecting a refusal; returns the NotPermitted raised."""
    with pytest.raises(NotPermitted) as refused:
        portal.client(sender).send(recipient, '試試看')
    return refused.value


def delivered(portal, sender, recipient, text):
    sent = portal.client(sender).send(recipient, text)
    received = portal.client(recipient).receive()
    assert [envelope.id for envelope in received] == [sent.id]
    portal.client(recipient).ack(received[0])
    return received[0]


def test_clients_of_one_household_message_each_other(portal):
    assert delivered(portal, '王一', '王二', '同一戶').body == '同一戶'.encode()
    delivered(portal, '王二', '王一', '回覆')
    delivered(portal, '王家代理', '王一', '外部代理在自己家裡照常')


def test_across_households_both_must_consent_and_either_can_end_it(portal, tmp_path):
    attempt = Envelope.new('王一', '李一', 'x')
    status, reply = call(portal, 'POST', '/v1/messages', '王一', attempt.to_json())
    assert (status, reply['code'], reply['reason']) == (403, 'not_permitted', 'no_consent')
    assert '還沒同意的是 王一、李一' in reply['error'] and not portal.relay.exists(attempt.message_id)
    rows = [json.loads(line) for line in portal.log_path.read_text(encoding='utf-8').splitlines()]
    assert rows[-1] == {**rows[-1], 'status': 403, 'principal': '王一', 'not_permitted': 'no_consent'}

    consent(portal, '王一', '李一')
    refused = refused_send(portal, '李一', '王一')
    assert refused.reason == 'no_consent' and '還沒同意的是 李一' in str(refused)
    source = tmp_path / '檔案.bin'
    source.write_bytes(b'x' * 100)
    with pytest.raises(NotPermitted):
        portal.client('李一').send_file('王一', source)
    assert portal.client('王一').receive() == []

    consent(portal, '李一', '王一')
    delivered(portal, '王一', '李一', '雙方都同意了')
    delivered(portal, '李一', '王一', '回覆')
    for withdrawing, other in (('李一', '王一'), ('王一', '李一')):
        consent(portal, withdrawing, other, withdraw=True)
        for sender, recipient in ((withdrawing, other), (other, withdrawing)):
            assert refused_send(portal, sender, recipient).reason == 'no_consent'
        consent(portal, withdrawing, other)
        delivered(portal, withdrawing, other, '又同意了')


def test_an_external_agent_cannot_reach_another_household(portal):
    for sender, recipient in (('王家代理', '李一'), ('李一', '王家代理')):
        assert refused_send(portal, sender, recipient).reason == 'external'
    consent(portal, '李一', '陳一')
    consent(portal, '陳一', '李一')
    delivered(portal, '陳一', '李一', '還不是外部代理')
    portal.registry.set('陳一', external=True)
    assert refused_send(portal, '陳一', '李一').reason == 'external'


def test_a_service_is_reachable_from_any_household_and_answers_any(portal):
    portal.token('無家', customer=None)
    for sender in ('王一', '李一', '陳一', '王家代理', '無家'):
        question = delivered(portal, sender, 'mrc', f'{sender} 問')
        portal.client('mrc').reply(question, sender, '答')
        [answer] = portal.client(sender).receive()
        assert answer.body == '答'.encode()


def test_an_unknown_recipient_is_refused(portal):
    attempt = Envelope.new('王一', 'nobody', 'x')
    status, reply = call(portal, 'POST', '/v1/messages', '王一', attempt.to_json())
    assert (status, reply['code'], reply['reason']) == (403, 'not_permitted', 'unknown')
    assert 'nobody 沒有登記' in reply['error'] and not portal.relay.exists(attempt.message_id)
