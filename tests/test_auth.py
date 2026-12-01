import json
import os
from urllib import error, parse, request

import pytest
from support import Accounts, opaque_manifest

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.http_link import AccessLog, Forbidden, HttpLink, PortalClient, Unauthorized
from cloudyfami_portal.identity import Role
from cloudyfami_portal.transfer import CHUNK_MIN, Transfers


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    log = AccessLog(tmp_path / 'access.log')
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool'),
                    access_log=log).start()
    accounts.url, accounts.relay, accounts.log_path = link.url, relay, tmp_path / 'access.log'
    yield accounts
    link.stop()
    relay.close()
    log.close()
    accounts.close()


def call(portal, method, path, token=None, body=None):
    """One raw request; returns (status, decoded JSON or None)."""
    headers = {'Content-Type': 'application/json'}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    req = request.Request(portal.url + path, data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status, None
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def file_between(portal, tmp_path, sender, recipient):
    source = tmp_path / f'{sender}-{recipient}.bin'
    source.write_bytes(os.urandom(CHUNK_MIN + 10))
    return portal.client(sender).send_file(recipient, source, chunk_size=CHUNK_MIN)[0]


def access_rows(portal):
    return [json.loads(line) for line in portal.log_path.read_text(encoding='utf-8').splitlines()]


def test_requests_without_a_valid_token_are_refused_and_logged(portal, tmp_path):
    sent = portal.client('甲').send('乙', '有憑證才收得到')
    manifest = file_between(portal, tmp_path, '甲', '乙')
    inbox = parse.quote('乙')
    routes = [
        ('POST', '/v1/messages', Envelope.new('甲', '乙', 'x').to_json()),
        ('GET', f'/v1/messages/{sent.id}', None),
        ('GET', f'/v1/inbox/{inbox}', None),
        ('POST', f'/v1/inbox/{inbox}/{sent.id}/ack', {}),
        ('GET', '/v1/clients', None),
        ('GET', '/v1/transmissions', None),
        ('POST', '/v1/transfers', manifest.to_json()),
        ('GET', f'/v1/transfers/{manifest.id}', None),
        ('PUT', f'/v1/transfers/{manifest.id}/chunks/0', b'\0' * 10),
        ('GET', f'/v1/transfers/{manifest.id}/chunks/0', None),
    ]
    before = len(access_rows(portal))
    for token in (None, '', 'cfp_not-a-real-token'):
        for method, path, body in routes:
            status, payload = call(portal, method, path, token, body)
            assert (status, payload['code']) == (401, 'unauthorized'), (token, method, path)
    refused = access_rows(portal)[before:]
    assert len(refused) == 3 * len(routes)
    assert all(row['status'] == 401 and row['principal'] is None for row in refused)
    assert portal.relay.status(sent.message_id)['state'] == 'queued'
    assert call(portal, 'GET', '/health')[0] == 200 and call(portal, 'GET', '/console')[0] == 200


def test_a_client_cannot_send_under_another_name(portal, tmp_path):
    forged = Envelope.new('乙', '丙', '我是乙（其實是甲）')
    status, payload = call(portal, 'POST', '/v1/messages', portal.token('甲'), forged.to_json())
    assert (status, payload['code']) == (403, 'forbidden')
    assert not portal.relay.exists(forged.message_id)
    source = tmp_path / 'forged.bin'
    source.write_bytes(b'x' * 100)
    with pytest.raises(Forbidden):
        portal.client('甲').upload_chunks(opaque_manifest(source, '乙', '丙', chunk_size=CHUNK_MIN), source.read_bytes)
    assert portal.client('丙').receive() == []


def test_a_client_cannot_touch_messages_or_files_between_others(portal, tmp_path):
    sent = portal.client('乙').send('丙', '乙給丙的私訊')
    manifest = file_between(portal, tmp_path, '乙', '丙')
    intruder = portal.client('甲', retry_delays=())
    for attempt in (lambda: intruder._call('GET', f'/v1/inbox/{parse.quote("丙")}'),
                    lambda: intruder._call('POST', f'/v1/inbox/{parse.quote("丙")}/{sent.id}/ack', {}),
                    lambda: intruder.status(sent.id),
                    lambda: intruder.transfer(manifest.id),
                    lambda: intruder.download_chunk(manifest.id, 0)):
        with pytest.raises(Forbidden):
            attempt()
    assert portal.relay.status(sent.message_id)['state'] == 'queued'
    assert {envelope.id for envelope in portal.client('丙').receive()} == {sent.id, manifest.id}
    assert portal.client('乙').status(sent.id)['state'] == 'delivered'


def test_only_an_operator_sees_the_client_list_and_the_transmission_log(portal):
    portal.client('甲').send('乙', 'hi')
    for path in ('/v1/clients', '/v1/transmissions'):
        status, payload = call(portal, 'GET', path, portal.token('甲'))
        assert (status, payload['code']) == (403, 'forbidden')
        assert call(portal, 'GET', path, portal.token('營運'))[0] == 200
    assert {item['name'] for item in portal.client('營運').clients()} == {'甲'}


def test_rotating_a_token_keeps_the_identity_and_its_history(portal):
    old = portal.client('甲')
    sent = old.send('乙', '換憑證前送出')
    new = PortalClient(portal.url, '甲', token=portal.registry.rotate('甲'), keys=portal.keys('甲'))
    with pytest.raises(Unauthorized):
        old.status(sent.id)
    assert [step['state'] for step in new.status(sent.id)['history']] == ['queued']
    assert new.send('乙', '換憑證後送出').sender == '甲'
    assert len(portal.client('乙').receive()) == 2


def test_a_disabled_client_is_refused_everywhere_until_enabled(portal):
    alice = portal.client('甲')
    sent = alice.send('乙', '停用前')
    portal.registry.disable('甲')
    for attempt in (lambda: alice.send('乙', '停用後'), alice.receive, lambda: alice.status(sent.id)):
        with pytest.raises(Unauthorized):
            attempt()
    portal.registry.enable('甲')
    assert alice.status(sent.id)['state'] == 'queued'


def test_a_base_collects_only_for_the_clients_homed_at_it(portal):
    base_token = portal.token('甲基地', Role.BASE)
    portal.token('alice', Role.CLIENT, home='甲基地')
    portal.token('bob', Role.CLIENT, home='乙基地')
    portal.publish('alice')
    portal.publish('bob')
    dave = portal.client('dave')
    to_alice, to_bob = dave.send('alice', '給 alice'), dave.send('bob', '給 bob')
    as_alice = PortalClient(portal.url, 'alice', token=base_token)
    [got] = as_alice.receive()
    assert got.id == to_alice.id and to_alice.body not in got.body
    as_alice.ack(got)
    assert dave.status(to_alice.id)['state'] == 'acked'
    as_bob = PortalClient(portal.url, 'bob', token=base_token)
    with pytest.raises(Forbidden):
        as_bob.receive()
    with pytest.raises(Forbidden):
        as_bob.status(to_bob.id)
    assert portal.relay.status(to_bob.message_id)['state'] == 'queued'


def test_tokens_never_reach_the_database_or_the_access_log(portal, tmp_path):
    tokens = [portal.token(name) for name in ('甲', '乙')] + [portal.token('營運')]
    tokens.append(portal.registry.rotate('甲'))
    PortalClient(portal.url, '甲', token=tokens[-1], keys=portal.keys('甲')).send('乙', 'hi')
    portal.client('乙').receive()
    call(portal, 'GET', '/v1/clients', tokens[2])
    call(portal, 'GET', '/v1/clients', 'cfp_wrong-token-value')
    stored = b''.join(path.read_bytes() for path in tmp_path.glob('portal.sqlite3*'))
    logged = portal.log_path.read_text(encoding='utf-8')
    for token in [*tokens, 'cfp_wrong-token-value']:
        assert token.encode() not in stored and token not in logged
    assert '甲' in logged
