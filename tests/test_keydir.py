import base64
import json
from urllib import error, parse, request

import pytest
from support import Accounts

from cloudyfami_portal import Relay
from cloudyfami_portal.http_link import HttpLink
from cloudyfami_portal.identity import Role
from cloudyfami_portal.sealing import display_fingerprint


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def call(portal, method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(portal.url + path, data=data, method=method,
                          headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'})
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read())
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def publish(portal, as_name, owner, key):
    return call(portal, 'PUT', f'/v1/keys/{parse.quote(owner)}', portal.token(as_name),
                {'public_key': base64.b64encode(key).decode()})


def test_a_client_publishes_its_own_key_and_anyone_signed_in_can_read_it(portal):
    key = bytes(range(32))
    status, record = publish(portal, '甲', '甲', key)
    assert status == 200 and record['fingerprint'] == display_fingerprint(key)
    status, record = call(portal, 'GET', f'/v1/keys/{parse.quote("甲")}', portal.token('乙'))
    assert status == 200 and base64.b64decode(record['public_key']) == key and record['name'] == '甲'
    status, record = call(portal, 'GET', f'/v1/keys/{parse.quote("丁")}', portal.token('乙'))
    assert (status, record['code']) == (404, 'not_found')


def test_publishing_the_same_key_again_changes_nothing(portal):
    key = bytes(range(32))
    first = publish(portal, '甲', '甲', key)[1]
    assert publish(portal, '甲', '甲', key)[1] == first


def test_nobody_publishes_a_key_for_a_client_it_does_not_act_for(portal):
    portal.token('甲基地', Role.BASE)
    portal.token('alice', Role.CLIENT, home='甲基地')
    portal.token('bob', Role.CLIENT, home='乙基地')
    before = portal.registry.keys.get('甲')
    for as_name, owner in (('乙', '甲'), ('甲基地', 'bob'), ('甲基地', '甲'), ('營運', '甲')):
        status, record = publish(portal, as_name, owner, bytes(32))
        assert (status, record['code']) == (403, 'forbidden'), (as_name, owner)
    assert publish(portal, '甲基地', 'alice', bytes(range(32)))[0] == 200
    assert portal.registry.keys.get('甲') == before and portal.registry.keys.get('bob') is None


def test_only_bases_and_operators_list_every_key(portal):
    portal.token('甲基地', Role.BASE)
    publish(portal, '甲', '甲', bytes(range(32)))
    assert call(portal, 'GET', '/v1/keys', portal.token('乙'))[0] == 403
    for name in ('甲基地', '營運'):
        status, record = call(portal, 'GET', '/v1/keys', portal.token(name))
        assert status == 200 and {item['name'] for item in record['keys']} == {'甲', '乙', '丙'}


@pytest.mark.parametrize('body', [{}, {'public_key': 'not base64!'}, {'public_key': base64.b64encode(b'x').decode()}])
def test_a_malformed_key_is_refused(portal, body):
    status, record = call(portal, 'PUT', f'/v1/keys/{parse.quote("甲")}', portal.token('甲'), body)
    assert (status, record['code']) == (400, 'bad_request')
