"""Devices, invites and pairing (ADR 0045): one person signs in from several devices that share keys."""
import base64
import json
import sqlite3
from urllib import error, request

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from support import Accounts

from cloudyfami_portal import Relay, joining
from cloudyfami_portal.devices import MAX_DEVICES, DeviceError
from cloudyfami_portal.http_link import DeviceRefused, HttpLink, PortalClient, Unauthorized
from cloudyfami_portal.identity import Registry, Role
from cloudyfami_portal.keys import KeyStore
from cloudyfami_portal.pairing import PairingError, check_digits, open_bundle, seal_bundle


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.relay = link.url, relay
    accounts.token('爸爸', customer='王家')
    accounts.token('媽媽', customer='王家')
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def device_client(portal, name, token, state_dir):
    return PortalClient(portal.url, name, token=token, keys=KeyStore(state_dir, name))


def pair(portal, tmp_path, name='爸爸', label='爸爸的電腦'):
    """A new device pairs with `name`'s existing device; returns the new device's client."""
    pairing = joining.start(portal.url, label)
    old = portal.client(name)
    shown, digits, pairing_key = joining.look_up(old, pairing.code)
    assert (shown, digits) == (label, pairing.check_digits)
    joining.approve(old, pairing.code, pairing_key)
    joined_as, token, private_key = pairing.collect()
    keys = KeyStore(tmp_path / f'new-{label}', joined_as)
    keys.install(private_key)
    return PortalClient(portal.url, joined_as, token=token, keys=keys)


def test_a_paired_device_signs_in_as_the_same_person_with_the_same_key(portal, tmp_path):
    computer = pair(portal, tmp_path)
    assert computer.name == '爸爸' and computer.keys.public_key == portal.keys('爸爸').public_key
    me = computer.me()
    assert me['name'] == '爸爸' and [device['label'] for device in me['devices']] == ['第一台裝置', '爸爸的電腦']
    assert me['device'] == me['devices'][1]['id']
    sent = portal.client('媽媽').send('爸爸', '晚餐好了')
    assert [envelope.body for envelope in computer.receive(wait=2)] == ['晚餐好了'.encode()]
    assert portal.client('爸爸').status(sent.id)['state'] in ('delivered', 'acked')


def test_a_pairing_is_used_once_and_only_by_its_secret(portal, tmp_path):
    pairing = joining.start(portal.url, '新手機')
    assert pairing.collect() is None
    wrong = joining.Pairing(pairing.url, pairing.id, pairing.code, 'not-the-secret', pairing.expires_at,
                            pairing.private)
    with pytest.raises(DeviceRefused, match='找不到這次配對'):
        wrong.collect()
    old = portal.client('爸爸')
    _, _, key = joining.look_up(old, pairing.code)
    joining.approve(old, pairing.code, key)
    with pytest.raises(DeviceRefused, match='用過'):
        joining.approve(portal.client('媽媽'), pairing.code, key)
    assert pairing.collect()[0] == '爸爸'
    with pytest.raises(DeviceRefused, match='不能再領一次'):
        pairing.collect()


def test_a_pairing_expires(portal, tmp_path):
    clock = [1_800_000_000.0]
    registry = Registry(tmp_path / 'other.sqlite3', clock=lambda: clock[0])
    registry.add('爸爸', Role.CLIENT, customer='王家')
    pairing_id, code, secret, _ = registry.devices.start_pairing('新手機', bytes(32))
    clock[0] += 11 * 60
    with pytest.raises(DeviceError, match='過期'):
        registry.devices.approve(code, '爸爸', b'x')
    with pytest.raises(DeviceError, match='過期'):
        registry.devices.collect(pairing_id, secret)
    registry.close()


def test_an_invite_signs_in_one_new_device_once(portal):
    code, _ = portal.registry.devices.invite('媽媽')
    name, token = joining.redeem(portal.url, code.lower()[:4] + '-' + code[4:], '媽媽的 iPad')
    assert name == '媽媽' and portal.registry.authenticate(token).name == '媽媽'
    with pytest.raises(DeviceRefused, match='用過'):
        joining.redeem(portal.url, code, '另一台')


def test_an_invite_expires(tmp_path):
    clock = [1_800_000_000.0]
    registry = Registry(tmp_path / 'portal.sqlite3', clock=lambda: clock[0])
    registry.add('爸爸', Role.CLIENT, customer='王家')
    code, _ = registry.devices.invite('爸爸')
    clock[0] += 16 * 60
    with pytest.raises(DeviceError, match='過期'):
        registry.devices.redeem(code, '新手機')
    registry.close()


def test_a_removed_device_is_refused_and_the_others_keep_working(portal, tmp_path):
    computer = pair(portal, tmp_path)
    phone = portal.client('爸爸')
    phone_id = phone.devices()['current']
    computer.remove_device(phone_id)
    with pytest.raises(Unauthorized):
        phone.me()
    assert [device['label'] for device in computer.me()['devices']] == ['爸爸的電腦']
    with pytest.raises(DeviceRefused):
        computer.remove_device(phone_id)


def test_a_person_cannot_remove_someone_elses_device(portal):
    mom_device = portal.client('媽媽').devices()['current']
    with pytest.raises(DeviceRefused):
        portal.client('爸爸').remove_device(mom_device)
    assert portal.client('媽媽').me()['name'] == '媽媽'


def test_a_person_has_at_most_five_devices(portal, tmp_path):
    for number in range(MAX_DEVICES - 1):
        portal.registry.devices.add('爸爸', f'裝置 {number}', 'operator')
    with pytest.raises(DeviceRefused, match=str(MAX_DEVICES)):
        pair(portal, tmp_path)


def test_a_new_token_from_the_operator_replaces_every_device(portal, tmp_path):
    computer = pair(portal, tmp_path)
    token = portal.registry.rotate('爸爸')
    with pytest.raises(Unauthorized):
        computer.me()
    assert [device.label for device in portal.registry.devices.list('爸爸')] == ['營運端換發的登入碼']
    assert portal.registry.authenticate(token).name == '爸爸'


def test_tokens_from_before_devices_become_each_clients_first_device(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    registry = Registry(db)
    token = registry.add('爸爸', Role.CLIENT, customer='王家')
    registry.close()
    with sqlite3.connect(db) as raw:
        raw.execute('DELETE FROM devices')
    registry = Registry(db)
    assert registry.authenticate(token).name == '爸爸'
    [device] = registry.devices.list('爸爸')
    assert (device.label, device.how) == ('原本的裝置', 'migrated')
    registry.devices.remove('爸爸', device.id)
    assert registry.authenticate(token) is None, 'a removed device stays out even with the old copy of its token'
    registry.close()


def test_operators_and_bases_keep_their_own_tokens(tmp_path):
    registry = Registry(tmp_path / 'portal.sqlite3')
    token = registry.add('營運', Role.OPERATOR)
    assert registry.authenticate_device(token) == (registry.get('營運'), None)
    assert registry.devices.list('營運') == []
    registry.close()


def test_the_family_roster_lists_its_members_and_agents(portal):
    portal.registry.add_family('王家族')
    portal.registry.place('爸爸', family='王家族', title='爸爸')
    portal.registry.place('媽媽', family='王家族')
    portal.token('hca-王家', customer='王家')
    portal.registry.place('hca-王家', family='王家族')
    portal.token('李一', customer='李家')
    family = portal.client('爸爸')._call('GET', '/v1/family')
    assert family['family'] == '王家族'
    assert {member['name']: (member['title'], member['hca']) for member in family['members']} == {
        '爸爸': ('爸爸', False), '媽媽': (None, False), 'hca-王家': (None, True)}
    with pytest.raises(Exception, match='平台服務'):
        portal.token('mrc', customer=None, service=True)
        portal.registry.place('mrc', family='王家族')


def test_device_routes_without_a_token_are_limited_per_address(portal):
    body = json.dumps({'label': '試', 'pairing_key': base64.b64encode(bytes(32)).decode()}).encode()
    statuses = []
    for _ in range(11):
        req = request.Request(portal.url + '/v1/pairings', data=body, method='POST',
                              headers={'Content-Type': 'application/json'})
        try:
            with request.urlopen(req, timeout=5) as response:
                statuses.append(response.status)
        except error.HTTPError as refused:
            statuses.append(refused.code)
    assert statuses == [200] * 10 + [429]


def test_other_routes_still_need_a_token(portal):
    req = request.Request(portal.url + '/v1/me', method='GET')
    with pytest.raises(error.HTTPError) as refused:
        request.urlopen(req, timeout=5)
    assert refused.value.code == 401


# One fixed bundle, so client.js can be checked against the same bytes.
VECTOR = {
    'pairing_private': '58' * 32,
    'ephemeral_private': '68' * 32,
    'box_private': '78' * 32,
    'nonce': '01' * 12,
    'code': '123456',
    'name': '爸爸',
    'pairing_key': '4c851fc5046a9493c0698d9ab7da0376bbb9deb6dbfcedc4dc887b5ffa279a6b',
    'check_digits': '5915',
    'bundle': 'da785d9aa3cdc88c2401760535ad5f436dc83a542e294faaf07fb2253b009416010101010101010101010101551c2ebb73568f6b'
              '9fdc78e661c5eb81054506edf28f3ecd92163dab8ccca076f72f5c10e3179ebd9ced71c0b3957a2922bddbfafb9aa1c8853099'
              'cb1c046aa5d0c5956eca2a5b68eb8512523d65a1a96cca8c83fc9a205c91b180a28f',
}


def test_the_bundle_opens_only_with_its_pairing_and_matches_the_vector():
    pairing_private = X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR['pairing_private']))
    pairing_key = pairing_private.public_key().public_bytes_raw()
    box = X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR['box_private']))
    bundle = seal_bundle(pairing_key, VECTOR['code'], VECTOR['name'], box,
                         ephemeral=X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR['ephemeral_private'])),
                         nonce=bytes.fromhex(VECTOR['nonce']))
    name, opened = open_bundle(pairing_private, VECTOR['code'], bundle)
    assert name == '爸爸' and opened.private_bytes_raw() == box.private_bytes_raw()
    assert (pairing_key.hex(), check_digits(pairing_key), bundle.hex()) == (
        VECTOR['pairing_key'], VECTOR['check_digits'], VECTOR['bundle'])
    with pytest.raises(PairingError):
        open_bundle(pairing_private, '654321', bundle)
    with pytest.raises(PairingError):
        open_bundle(X25519PrivateKey.generate(), VECTOR['code'], bundle)


def test_the_command_line_pairs_a_new_device_and_lists_and_removes_devices(tmp_path):
    import subprocess
    import sys

    from support import clean_env, free_port, start_server

    port = free_port()
    server = start_server(tmp_path / 'portal.sqlite3', port)
    accounts = Accounts(tmp_path / 'portal.sqlite3', f'http://127.0.0.1:{port}')
    try:
        accounts.token('爸爸', customer='王家')
        old_state = tmp_path / 'old'
        accounts.keys('爸爸')  # the old device has its key
        KeyStore(old_state, '爸爸').install(accounts.keys('爸爸').private_key())
        new_state = tmp_path / 'new'
        joining_process = subprocess.Popen(
            [sys.executable, '-B', '-m', 'cloudyfami_portal', 'pair', '--url', accounts.url, '--label', 'Scout',
             '--state-dir', str(new_state)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=clean_env())
        first = joining_process.stdout.readline()
        code = first.split('配對碼 ')[1].split('，')[0]
        digits = first.split('比對碼 ')[1].split('。')[0]
        base = [sys.executable, '-B', '-m', 'cloudyfami_portal']
        env = clean_env(CLOUDYFAMI_PORTAL_TOKEN=accounts.token('爸爸'))
        approved = subprocess.run([*base, 'approve', code, '--url', accounts.url, '--name', '爸爸', '--state-dir',
                                   str(old_state)], input='y\n', check=False, capture_output=True, text=True, timeout=30, env=env)
        assert approved.returncode == 0 and digits in approved.stdout, approved.stderr
        _, err = joining_process.communicate(timeout=30)
        assert joining_process.returncode == 0, err
        token_file = new_state / 'tokens' / '%E7%88%B8%E7%88%B8.token'
        assert (token_file.stat().st_mode & 0o777) == 0o600
        assert KeyStore(new_state, '爸爸').public_key == accounts.keys('爸爸').public_key
        listed = subprocess.run([*base, 'devices', 'list', '--url', accounts.url, '--name', '爸爸', '--token-file',
                                 str(token_file)], check=False, capture_output=True, text=True, timeout=30, env=clean_env())
        assert 'Scout（這台）' in listed.stdout and '第一台裝置' in listed.stdout
        first_id = listed.stdout.split()[0]
        removed = subprocess.run([*base, 'devices', 'remove', first_id, '--url', accounts.url, '--name', '爸爸',
                                  '--token-file', str(token_file)], check=False, capture_output=True, text=True, timeout=30,
                                 env=clean_env())
        assert removed.returncode == 0 and accounts.registry.authenticate(accounts.token('爸爸')) is None
    finally:
        server.kill()
        server.wait()
        accounts.close()
