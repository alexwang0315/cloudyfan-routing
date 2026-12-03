"""Phase one open (#129, ADR 0043): registered clients message each other without the phase two rules
on permission, HCA files and labels, research separation and MCP recipients. Tokens, registration and
end-to-end encryption still hold."""
import json
import subprocess
import sys
import time
from urllib import error, parse, request

import pytest
from support import Accounts, clean_env
from test_cli import admin
from test_home_gate import DAY, PURPOSE, homes  # noqa: F401
from test_mcp import McpClient, refusal
from test_mcp import portal as mcp_portal  # noqa: F401

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.envelope import Category, Kind
from cloudyfami_portal.http_link import Forbidden, HttpLink, NotPermitted
from cloudyfami_portal.identity import Registry
from cloudyfami_portal.permission import (
    HCA_FILE,
    NO_CONSENT,
    PHASE_ONE_OPEN,
    RESEARCH_BOUNDARY,
    Party,
    permitted,
)
from cloudyfami_portal.transfer import Transfers


@pytest.mark.parametrize(('sender', 'recipient', 'kind', 'closed'), [
    (Party('王一', '王家'), Party('李一', '李家'), Kind.TEXT, NO_CONSENT),
    (Party('hca-王家', '王家', hca=True), Party('李一', '李家'), Kind.FILE, HCA_FILE),
    (Party('研究', None, research=True), Party('王一', '王家'), Kind.TEXT, RESEARCH_BOUNDARY),
    (Party('王家代理', '王家', external=True), Party('李一', '李家'), Kind.TEXT, 'external'),
])
def test_the_rule_lets_everything_through_only_while_phase_one_is_open(sender, recipient, kind, closed):
    assert permitted(sender, recipient, set(), kind).reason == closed
    assert permitted(sender, recipient, set(), kind, phase_one_open=True).reason == PHASE_ONE_OPEN


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool')).start()
    accounts.url, accounts.relay = link.url, relay
    accounts.token('hca-王家', customer='王家', hca=True)
    accounts.token('王一', customer='王家')
    accounts.token('李一', customer='李家')
    accounts.token('王家代理', customer='王家', external=True)
    accounts.registry.set_phase_one_open(True)
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def delivered(portal, sender, recipient, text, **options):
    sent = portal.client(sender).send(recipient, text, **options)
    receiver = portal.client(recipient)
    assert receiver.receive(wait=2) == [sent] and not receiver.refused
    return sent


def test_registered_clients_of_different_households_message_without_consent(portal):
    delivered(portal, '王一', '李一', '不用先互加')
    delivered(portal, '李一', '王一', '回覆')
    delivered(portal, '王家代理', '李一', '外部代理也一樣')
    assert {item['name']: item['reason'] for item in portal.client('李一').contacts()['contacts']} == {
        'hca-王家': PHASE_ONE_OPEN, '王一': PHASE_ONE_OPEN, '王家代理': PHASE_ONE_OPEN, '甲': PHASE_ONE_OPEN,
        '乙': PHASE_ONE_OPEN, '丙': PHASE_ONE_OPEN}


def test_hca_sends_files_and_unlabelled_messages_to_any_household(portal, tmp_path):
    delivered(portal, 'hca-王家', '李一', '沒有標示的摘要')
    recording = tmp_path / 'rc1.bin'
    recording.write_bytes(b'radar' * 100)
    _, info = portal.client('hca-王家').send_file('李一', recording)
    receiver = portal.client('李一')
    [arrived] = receiver.receive(wait=2)
    assert receiver.file_info(arrived).sha256 == info.sha256 and not receiver.refused


def test_switching_it_off_brings_back_the_phase_two_rules_without_a_restart(portal):
    portal.registry.set_phase_one_open(False)
    with pytest.raises(NotPermitted) as refused:
        portal.client('王一').send('李一', '要先互加')
    assert refused.value.reason == NO_CONSENT
    family = portal.client('王一')
    family.hca_recheck_seconds = 0
    portal.client('hca-王家').send('王一', '沒有標示')
    assert family.receive(wait=2) == [] and '不合格' in family.refused[0]['reason']


def test_an_hca_message_is_judged_by_the_setting_when_it_arrives(portal):
    family = portal.client('王一')
    family.hca_recheck_seconds = 0
    delivered(portal, 'hca-王家', '王一', '全開時沒有標示也收')
    portal.registry.set_phase_one_open(False)
    portal.client('hca-王家').send('王一', '關掉後沒有標示')
    assert family.receive(wait=2) == [] and '不合格' in family.refused[0]['reason']
    portal.registry.set_phase_one_open(True)
    sent = portal.client('hca-王家').send('王一', '又全開了')
    assert sent in family.receive(wait=2)


def raw(portal, method, path, token, body=None):
    headers = {'Content-Type': 'application/json'} | ({'Authorization': f'Bearer {token}'} if token else {})
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(portal.url + parse.quote(path), data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status
    except error.HTTPError as exc:
        return exc.code


def test_requests_without_a_valid_token_are_still_refused(portal):
    for token in (None, 'cfp_not-a-real-token'):
        assert raw(portal, 'GET', '/v1/inbox/王一', token) == 401
        assert raw(portal, 'GET', '/v1/contacts/王一', token) == 401


def test_unregistered_and_disabled_clients_are_still_refused(portal):
    assert portal.registry.permission('王一', '沒登記的人').reason == 'unknown'
    portal.registry.disable('李一')
    with pytest.raises(NotPermitted) as refused:
        portal.client('王一').send('李一', 'x')
    assert refused.value.reason == 'disabled'
    assert '李一' not in {item['name'] for item in portal.client('王一').contacts()['contacts']}


def test_a_client_still_cannot_send_as_another_or_read_anothers_inbox(portal):
    forged = Envelope.new('李一', '王一', '冒名')
    assert raw(portal, 'POST', '/v1/messages', portal.token('王一'), forged.to_json()) == 403
    assert not portal.relay.exists(forged.message_id)
    with pytest.raises(Forbidden):
        portal.client('王一')._call('GET', '/v1/inbox/' + parse.quote('李一'))


def test_a_service_and_ones_household_keep_their_reasons_so_pages_still_find_them(portal):
    portal.token('mrc', customer=None, service=True)
    reasons = {item['name']: item['reason'] for item in portal.client('王一').contacts()['contacts']}
    assert reasons['mrc'] == 'service' and reasons['hca-王家'] == 'same_household'
    assert reasons['李一'] == PHASE_ONE_OPEN


def test_admin_switches_it_without_a_restart(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    assert '已關' in admin(db, 'phase-one', 'show').stderr
    assert '第一階段全開：' in admin(db, 'phase-one', 'on').stderr
    registry = Registry(db)
    assert registry.phase_one_open
    assert '已關' in admin(db, 'phase-one', 'off').stderr
    assert not registry.phase_one_open
    registry.close()


def test_an_agent_without_a_policy_file_sends_to_anyone_while_open(mcp_portal, tmp_path):  # noqa: F811
    mcp_portal.token('李一', customer='李家')
    process = subprocess.Popen(
        [sys.executable, '-B', '-m', 'cloudyfami_portal', 'mcp', '--url', mcp_portal.url, '--name', '甲',
         '--save-dir', str(tmp_path / 'inbox'), '--state-dir', str(tmp_path / 'state')],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=clean_env(CLOUDYFAMI_PORTAL_TOKEN=mcp_portal.token('甲')))
    client = McpClient.__new__(McpClient)
    client.process, client.next_id = process, 0
    client.initialize()
    assert '收件人名單' in refusal(client, 'portal_send', recipient='李一', text='hi')
    mcp_portal.registry.set_phase_one_open(True)
    assert client.call('portal_send', recipient='李一', text='全開')['recipient'] == '李一'
    assert '只能收、不能送' in client.close()
    [arrived] = mcp_portal.client('李一').receive(wait=2)
    assert arrived.sender == '甲'


def test_a_policy_file_still_limits_the_agent_while_open(mcp_portal, tmp_path):  # noqa: F811
    mcp_portal.registry.set_phase_one_open(True)
    client = McpClient(mcp_portal, '甲', tmp_path / 'inbox', policy='recipients = ["乙"]\n')
    client.initialize()
    assert '收件人名單' in refusal(client, 'portal_send', recipient='丙', text='hi')
    client.close()


def test_a_recall_to_another_households_hca_is_still_requested_while_open(homes):  # noqa: F811
    wang = homes.gate['王家']
    made = wang.grant('hca-李家', Category.EVENT_SUMMARY, PURPOSE, time.time() + DAY, subjects={'王一'},
                      consented_by={'王一'})
    homes.registry.set_phase_one_open(True)
    wang.revoke(made.id)
    homes.stub['王家'].step()
    assert wang.get_grant(made.id).recall == 'requested'


def test_an_hca_stays_held_to_the_rules_while_closed_even_if_unflagged(portal):
    portal.registry.set_phase_one_open(False)
    family = portal.client('王一')
    family.hca_recheck_seconds = 0
    portal.client('hca-王家').send('王一', '有標示也好，先認得金鑰', label=None)
    family.receive(wait=2)
    portal.registry.set('hca-王家', hca=False)
    portal.client('hca-王家').send('王一', '拿掉旗標後沒有標示')
    assert family.receive(wait=2) == [] and len(family.refused) == 2
