"""Custom clients (ADR 0047): a family member registers one with no wait and gets the official client's
capabilities; the rest come from approvals the operator signs, which an HCA checks for itself."""
import base64
import hashlib
import threading
from urllib.parse import quote

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.custom_clients import BLOCKED, NOT_APPROVED, NOT_HCA, allowed, load_catalogue, verify
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.http_link import CustomClientRefused, DeviceRefused, Forbidden, HttpLink
from cloudyfami_portal.operator_console import OperatorConsole

DEFAULTS = ['answer_relay', 'ask', 'confirm', 'proactive']
PROGRAM = '捷徑：讀我挑的備忘錄，交給 hca-王家'.encode()
VERSION = hashlib.sha256(PROGRAM).hexdigest()


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.db = link.url, db
    for family, households in (('王家族', {'王家': ('王媽媽', '王先生')}), ('林家族', {'林家': ('林小姐',)})):
        accounts.registry.add_family(family)
        for household, people in households.items():
            for name in (*people, f'hca-{household}'):
                accounts.token(name, customer=household, hca=name.startswith('hca-'))
                accounts.registry.place(name, family=family)
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


@pytest.fixture
def console(portal):
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    yield console
    console.shutdown()


def register(portal, owner='王媽媽', name='王媽媽的捷徑'):
    registered = portal.client(owner).register_custom_client(name)
    portal._tokens[name] = registered['token']
    return registered


def declaration(**changes):
    return {'version': VERSION, 'program': base64.b64encode(PROGRAM).decode(),
            'capabilities': [{'code': 'import.notes', 'purpose': '把我挑的備忘錄交給家裡的 HCA'},
                             {'code': 'files', 'purpose': '備忘錄附的圖'},
                             {'code': 'location', 'purpose': '問附近的店'},
                             {'code': 'read.family', 'purpose': '同步到我自己的伺服器'}],
            'data_leaves': '會同步到開發者的伺服器 example.invalid', 'key_custody': '存在 iPhone 的鑰匙圈',
            **changes}


def verdict(portal, sender, recipient, kind=Kind.TEXT):
    return portal.registry.permission(sender, recipient, kind)


def test_a_member_registers_one_and_it_starts_with_what_the_official_client_has(portal):
    registered = register(portal)
    assert registered['name'] == '王媽媽的捷徑' and registered['token'] and registered['allowed'] == DEFAULTS
    family = portal.client('王先生')._call('GET', '/v1/family')['members']
    entry = next(item for item in family if item['name'] == '王媽媽的捷徑')
    assert (entry['custom_of'], entry['household'], entry['hca']) == ('王媽媽', '王家', False)
    assert next(item for item in family if item['name'] == '王媽媽')['custom_of'] is None
    seen = portal.client('hca-王家').custom_client('王媽媽的捷徑')
    assert (seen['owner'], seen['approval'], seen['allowed']) == ('王媽媽', None, DEFAULTS)
    assert [item['name'] for item in portal.client('王媽媽').custom_clients()] == ['王媽媽的捷徑']
    with pytest.raises(Forbidden):
        portal.client('王先生').custom_client('王媽媽的捷徑')
    with pytest.raises(Forbidden):
        portal.client('hca-林家').custom_client('王媽媽的捷徑')


def test_names_and_registrants_that_make_no_sense_are_refused(portal):
    register(portal)
    for name in ('hca-王家2', '王先生', '王媽媽的捷徑', ''):
        with pytest.raises(CustomClientRefused, match='不能用或已經有人用了'):
            portal.client('王媽媽').register_custom_client(name)
    with pytest.raises(CustomClientRefused, match='只有家族裡的人'):
        portal.client('hca-王家').register_custom_client('HCA 的捷徑')
    with pytest.raises(Forbidden, match='專屬客戶端'):
        portal.client('王媽媽的捷徑').register_custom_client('捷徑的捷徑')
    for number in range(2, 6):
        register(portal, name=f'王媽媽的捷徑{number}')
    with pytest.raises(CustomClientRefused, match='最多登記 5 個'):
        portal.client('王媽媽').register_custom_client('第六個')


def test_it_talks_with_its_own_households_hca_and_no_one_else_even_in_phase_one(portal):
    register(portal)
    assert verdict(portal, '王媽媽的捷徑', 'hca-王家').allowed
    assert verdict(portal, 'hca-王家', '王媽媽的捷徑').allowed
    portal.registry.set_phase_one_open(True)
    for other in ('王媽媽', '王先生', 'hca-林家', '林小姐'):
        for sender, recipient in (('王媽媽的捷徑', other), (other, '王媽媽的捷徑')):
            refused = verdict(portal, sender, recipient)
            assert (refused.allowed, refused.reason) == (False, NOT_HCA)
    assert verdict(portal, '王媽媽', '林小姐').allowed   # phase one still opens everyone else


def test_a_custom_client_does_not_act_as_a_family_member(portal):
    register(portal)
    custom = portal.client('王媽媽的捷徑')
    for method, path, body in (('POST', '/v1/bonds', {'with': '林小姐'}),
                               ('POST', '/v1/member-requests', {'name': '新的人'})):
        with pytest.raises(Forbidden, match='專屬客戶端'):
            custom._call(method, path, body)
    with pytest.raises(DeviceRefused, match='找不到這位成員'):
        portal.client('林小姐')._call('POST', '/v1/bonds', {'with': '王媽媽的捷徑'})


def test_the_operator_decides_each_capability_and_the_hca_checks_the_signature(portal, console):
    register(portal)
    custom = portal.client('王媽媽的捷徑')
    with pytest.raises(CustomClientRefused, match='SHA-256'):
        custom.submit_custom_client('王媽媽的捷徑', declaration(version='0' * 64))
    with pytest.raises(CustomClientRefused, match='不用送審'):
        custom.submit_custom_client('王媽媽的捷徑', declaration(capabilities=[{'code': 'ask'}]))
    filed = portal.client('王媽媽').submit_custom_client('王媽媽的捷徑', declaration())
    with pytest.raises(CustomClientRefused, match='已經有一份'):
        custom.submit_custom_client('王媽媽的捷徑', declaration())
    with pytest.raises(Forbidden):
        portal.client('王先生').submit_custom_client('王媽媽的捷徑', declaration())

    status, listed = call(console, 'GET', '/api/custom-clients')
    assert status == 200 and [item['id'] for item in listed['pending']] == [filed['id']]
    status, full = call(console, 'GET', f'/api/custom-clients/submissions/{filed["id"]}')
    assert base64.b64decode(full['program']) == PROGRAM
    status, refused = call(console, 'POST', f'/api/custom-clients/submissions/{filed["id"]}/decide',
                           {'decisions': {'files': {'result': 'approve'}}, 'days': 365})
    assert status == 400 and '每一項能力都要給結果' in refused['error']
    decisions = {'import.notes': {'result': 'approve'}, 'files': {'result': 'approve'},
                 'location': {'result': 'more', 'reason': '請說明位置會不會存下來'},
                 'read.family': {'result': 'block', 'reason': '資料會同步到開發者的伺服器'}}
    status, approval = call(console, 'POST', f'/api/custom-clients/submissions/{filed["id"]}/decide',
                            {'decisions': decisions, 'days': 365})
    assert status == 200 and approval['approved'] == ['files', 'import.notes']
    assert approval['blocked'] == {'read.family': '資料會同步到開發者的伺服器'}

    seen = portal.client('hca-王家').custom_client('王媽媽的捷徑')
    assert seen['approval'] == approval and verify(seen['approval'], console.operator_public)
    assert not verify({**approval, 'approved': [*approval['approved'], 'read.family']}, console.operator_public)
    assert not verify(approval, Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    assert seen['submissions'][0]['decisions']['location']['reason'] == '請說明位置會不會存下來'
    # Approved for a version the client has not said it runs: still the defaults, and no files.
    assert seen['allowed'] == DEFAULTS
    assert verdict(portal, '王媽媽的捷徑', 'hca-王家', Kind.FILE).reason == NOT_APPROVED
    custom.report_version(VERSION)
    assert portal.client('王媽媽').custom_clients()[0]['allowed'] == sorted([*DEFAULTS, 'files', 'import.notes'])
    assert verdict(portal, '王媽媽的捷徑', 'hca-王家', Kind.FILE).allowed
    custom.report_version('1' * 64)   # a new version, not looked at yet
    assert verdict(portal, '王媽媽的捷徑', 'hca-王家', Kind.FILE).reason == NOT_APPROVED


def test_the_operator_blocks_one_capability_later_and_can_give_it_back(portal, console):
    register(portal)
    custom = portal.client('王媽媽的捷徑')
    filed = custom.submit_custom_client('王媽媽的捷徑', declaration(capabilities=[{'code': 'files', 'purpose': '圖'}]))
    call(console, 'POST', f'/api/custom-clients/submissions/{filed["id"]}/decide',
         {'decisions': {'files': {'result': 'approve'}}, 'days': 30})
    custom.report_version(VERSION)
    status, refused = call(console, 'POST', f'/api/custom-clients/{quote("王媽媽的捷徑")}/amend', {'block': ['files']})
    assert status == 400 and '理由' in refused['error']
    status, blocked = call(console, 'POST', f'/api/custom-clients/{quote("王媽媽的捷徑")}/amend',
                           {'block': ['files', 'ask'], 'reason': '短時間大量傳檔'})
    assert status == 200 and blocked['serial'] > 1 and verify(blocked, console.operator_public)
    refused = verdict(portal, '王媽媽的捷徑', 'hca-王家', Kind.FILE)
    assert (refused.reason, '已被停用' in refused.explanation) == (BLOCKED, True)
    assert portal.client('hca-王家').custom_client('王媽媽的捷徑')['allowed'] == ['answer_relay', 'confirm',
                                                                                'proactive']
    custom.report_version('2' * 64)   # blocks hold whatever version it says it runs
    assert verdict(portal, '王媽媽的捷徑', 'hca-王家', Kind.FILE).reason == BLOCKED
    custom.report_version(VERSION)
    status, back = call(console, 'POST', f'/api/custom-clients/{quote("王媽媽的捷徑")}/amend', {'unblock': ['ask']})
    assert status == 200 and back['blocked'] == {'files': '短時間大量傳檔'} and back['approved'] == []
    assert 'ask' in portal.client('hca-王家').custom_client('王媽媽的捷徑')['allowed']
    status, missing = call(console, 'POST', f'/api/custom-clients/{quote("王媽媽")}/amend', {'block': ['files'], 'reason': 'x'})
    assert status == 404


def test_what_a_client_may_use_follows_version_expiry_and_blocks():
    catalogue = load_catalogue()
    defaults = set(DEFAULTS)
    approval = {'version': VERSION, 'approved': ['files', 'gone.from.catalogue'], 'blocked': {'ask': '停用'},
                'expires_at': 1000}
    assert allowed(catalogue, None, None, 0) == defaults
    assert allowed(catalogue, approval, VERSION, 999) == (defaults - {'ask'}) | {'files'}
    assert allowed(catalogue, approval, VERSION, 1000) == defaults - {'ask'}
    assert allowed(catalogue, approval, 'other', 0) == defaults - {'ask'}
    assert catalogue['files'].kinds == {Kind.FILE, Kind.TRANSFER}
    assert {code for code, item in catalogue.items() if item.default} == defaults
