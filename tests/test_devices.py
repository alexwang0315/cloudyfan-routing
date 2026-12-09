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
from cloudyfami_portal.pairing import (
    PairingError,
    check_revealed,
    commit,
    open_bundle,
    public,
    sas,
    seal_bundle,
)
from cloudyfami_portal.transfer import Transfers


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    # A folder of its own: these tests change 爸爸's key, which the shared one would carry to other tests.
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool')).start()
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
    pairing = joining.start(portal.url, name, label)
    assert pairing.step() is None
    approval = joining.Approval.begin(portal.client(name), pairing.code)
    assert approval.label == label
    moved = pairing.step()
    assert moved == ('compare', approval.digits())
    pairing.confirm()
    approval.confirm()
    approval.approve()
    _, joined_as, token, private_key, retired, pins, sign_key, signers = pairing.step()
    keys = KeyStore(tmp_path / f'new-{label}', joined_as)
    keys.install(private_key, retired, pins, sign_key=sign_key, signers=signers)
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
    pairing = joining.start(portal.url, '爸爸', '新手機')
    wrong = joining.Pairing(pairing.url, '爸爸', pairing.id, pairing.code, 'not-the-secret', pairing.expires_at,
                            pairing.private, pairing.random)
    with pytest.raises(DeviceRefused, match='找不到這次配對'):
        wrong.step()
    approval = joining.Approval.begin(portal.client('爸爸'), pairing.code)
    with pytest.raises(DeviceRefused, match='另一台裝置'):
        joining.Approval.begin(portal.client('爸爸'), pairing.code)
    with pytest.raises(ValueError, match='還沒經本人確認'):
        approval.approve()
    pairing.step()
    approval.digits()
    pairing.confirm()
    approval.confirm()
    approval.approve()
    with pytest.raises(DeviceRefused, match='找不到這個配對碼'):
        approval.approve()
    assert pairing.step()[1] == '爸爸'
    with pytest.raises(DeviceRefused, match='不能再領一次'):
        pairing.step()


def test_only_the_named_persons_devices_can_find_or_approve_a_pairing(portal):
    pairing = joining.start(portal.url, '爸爸', '爸爸的新手機')
    with pytest.raises(DeviceRefused, match='找不到這個配對碼'):
        joining.Approval.begin(portal.client('媽媽'), pairing.code)
    nobody = joining.start(portal.url, '沒有這個人', '手機')   # accepted, so it does not tell who is registered
    with pytest.raises(DeviceRefused, match='找不到這個配對碼'):
        joining.Approval.begin(portal.client('爸爸'), nobody.code)


def test_the_new_device_opens_nothing_before_the_person_confirms_the_digits(portal):
    pairing = joining.start(portal.url, '爸爸', '新手機')
    pairing.step()
    approval = joining.Approval.begin(portal.client('爸爸'), pairing.code)
    pairing.step()
    approval.digits()
    approval.confirm()
    approval.approve()   # what a platform could do on its own: send a bundle the person never confirmed
    with pytest.raises(ValueError, match='確認比對碼之前'):
        pairing.step()
    assert [device.label for device in portal.registry.devices.list('爸爸')] == ['第一台裝置'], \
        'the device it brought is removed'


def test_a_new_device_gets_the_peers_and_retired_keys_its_person_already_has(portal, tmp_path):
    dad = portal.client('爸爸')
    portal.client('媽媽').send('爸爸', '先認得我的金鑰')
    dad.receive(wait=2)
    portal.keys('爸爸').rotate()
    computer = pair(portal, tmp_path)
    assert computer.keys.peers() == portal.keys('爸爸').peers() and '媽媽' in computer.keys.peers()
    [(_, retired_here)] = portal.keys('爸爸').handover()[0]
    [(_, retired_there)] = computer.keys.handover()[0]
    assert public(retired_here) == public(retired_there), 'the retired key still opens older messages there'


def test_a_key_swapped_in_the_middle_shows_different_digits_or_fails_the_commitment():
    """What a platform in the middle could try: swap the new device's pairing key for its own."""
    new, new_random = X25519PrivateKey.generate(), bytes(16)
    approver, approver_random = X25519PrivateKey.generate(), bytes([1]) * 16
    honest = sas(public(new), public(approver), new_random, approver_random)
    forged = X25519PrivateKey.generate()
    # It must commit before the approving device sends its random, so revealing the real random fails...
    with pytest.raises(PairingError, match='承諾不符'):
        check_revealed(public(forged), commit(public(new), new_random), new_random)
    # ...and committing to its own key and random gives the approving device other digits.
    forged_random = bytes([2]) * 16
    check_revealed(public(forged), commit(public(forged), forged_random), forged_random)
    assert sas(public(forged), public(approver), forged_random, approver_random) != honest


def test_following_a_pairing_is_not_limited_like_starting_one(portal):
    pairing = joining.start(portal.url, '爸爸', '新手機')
    for _ in range(30):
        assert pairing.step() is None


def test_a_pairing_expires(tmp_path):
    clock = [1_800_000_000.0]
    registry = Registry(tmp_path / 'other.sqlite3', clock=lambda: clock[0])
    registry.add('爸爸', Role.CLIENT, customer='王家')
    pairing_id, code, secret, _ = registry.devices.start_pairing('爸爸', '新手機', bytes(32), bytes(32))
    clock[0] += 11 * 60
    with pytest.raises(DeviceError, match='過期'):
        registry.devices.join(code, '爸爸', bytes(32), bytes(16))
    with pytest.raises(DeviceError, match='過期'):
        registry.devices.follow(pairing_id, secret)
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
    code, _ = portal.registry.devices.invite('爸爸')
    with pytest.raises(DeviceRefused, match=str(MAX_DEVICES)):
        joining.redeem(portal.url, code, '第六台')
    portal.registry.devices.remove('爸爸', portal.registry.devices.list('爸爸')[-1].id)
    assert joining.redeem(portal.url, code, '第五台')[0] == '爸爸', 'a refused redeem keeps the invite'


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
    body = json.dumps({'name': '爸爸', 'label': '試', 'pairing_key': base64.b64encode(bytes(32)).decode(),
                       'commitment': base64.b64encode(bytes(32)).decode()}).encode()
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


# One fixed pairing, so client.js can be checked against the same bytes.
VECTOR = {
    'pairing_private': '58' * 32,
    'approver_private': '68' * 32,
    'box_private': '78' * 32,
    'new_random': '11' * 16,
    'approver_random': '22' * 16,
    'nonce': '01' * 12,
    'code': '123456',
    'name': '爸爸',
    'commitment': 'e5e6c1c5705acf00c380c379010f59891f33511bbbc779f22fad33f7d8749962',
    'digits': '878949',
    'bundle': '010101010101010101010101551c2ebb73568f6b9fdc78e661c5eb81054506edf28f3ecd92163dab8ccca076f72f5c10e3179ebd'
              '9ced71c0b3957a2922bddbfafb9aa1c8853099cb1c046aa5d0c5956eca2a5b68eb8512523d65a1a96cca8c83fc9a205c91b180a'
              '28f',
}


def test_the_bundle_opens_only_with_its_pairing_and_matches_the_vector():
    pairing_private = X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR['pairing_private']))
    approver_private = X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR['approver_private']))
    box = X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTOR['box_private']))
    new_random, approver_random = bytes.fromhex(VECTOR['new_random']), bytes.fromhex(VECTOR['approver_random'])
    bundle = seal_bundle(approver_private, public(pairing_private), VECTOR['code'], VECTOR['name'], box,
                         nonce=bytes.fromhex(VECTOR['nonce']))
    name, opened, retired, pins, sign_key, signers = open_bundle(pairing_private, public(approver_private),
                                                                 VECTOR['code'], bundle)
    assert name == '爸爸' and opened.private_bytes_raw() == box.private_bytes_raw()
    assert (retired, pins, sign_key, signers) == ([], {}, None, {})
    assert (commit(public(pairing_private), new_random).hex(),
            sas(public(pairing_private), public(approver_private), new_random, approver_random), bundle.hex()) == (
        VECTOR['commitment'], VECTOR['digits'], VECTOR['bundle'])
    with pytest.raises(PairingError):
        open_bundle(pairing_private, public(approver_private), '654321', bundle)
    with pytest.raises(PairingError):
        open_bundle(X25519PrivateKey.generate(), public(approver_private), VECTOR['code'], bundle)
    with pytest.raises(PairingError):
        open_bundle(pairing_private, bytes(32), VECTOR['code'], bundle)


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
            [sys.executable, '-B', '-m', 'cloudyfami_portal', 'pair', '--url', accounts.url, '--name', '爸爸',
             '--label', 'Scout', '--state-dir', str(new_state)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=clean_env())
        code = joining_process.stdout.readline().split('配對碼 ')[1].split('。')[0]
        joining_process.stdin.write('y\n')
        joining_process.stdin.flush()
        base = [sys.executable, '-B', '-m', 'cloudyfami_portal']
        env = clean_env(CLOUDYFAMI_PORTAL_TOKEN=accounts.token('爸爸'))
        approved = subprocess.run([*base, 'approve', code, '--url', accounts.url, '--name', '爸爸', '--state-dir',
                                   str(old_state)], check=False, input='y\n', capture_output=True, text=True,
                                  timeout=60, env=env)
        assert approved.returncode == 0, approved.stderr
        out, err = joining_process.communicate(timeout=30)
        assert joining_process.returncode == 0, err
        digits = approved.stdout.split('這邊的比對碼是 ')[1][:6]
        assert f'比對碼 {digits}' in out, 'both sides showed the same digits'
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


def test_once_its_random_went_out_the_new_device_takes_no_other_key(monkeypatch):
    """A platform that answers the reveal with an error, to offer another key that matches, gets nowhere."""
    from cloudyfami_portal.http_link import OverQuota

    pairing = joining.Pairing('http://platform', '爸爸', 'id', '123456', 'secret', 2e9, X25519PrivateKey.generate(),
                              bytes(16))
    first, second = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    calls = []

    class Platform:
        def _call(self, method, path, payload=None):
            calls.append(path)
            if path.endswith('/reveal'):
                raise OverQuota('slow down', 'rate_limited')
            key = first if len(calls) == 1 else second
            return {'waiting': True, 'name': '爸爸', 'approver_key': base64.b64encode(public(key)).decode(),
                    'approver_random': base64.b64encode(bytes(16)).decode()}

    monkeypatch.setattr(joining, '_anonymous', lambda url: Platform())
    with pytest.raises(ValueError, match='作廢'):
        pairing.step()
    with pytest.raises(ValueError, match='作廢'):
        pairing.wait(lambda digits: True, sleep=lambda seconds: None)
    assert pairing.approver_key == public(first) and calls == ['/v1/pairings/id/follow', '/v1/pairings/id/reveal']



def test_each_of_a_persons_devices_gets_its_own_copy_and_any_one_acknowledges_for_the_sender(portal, tmp_path):
    computer = pair(portal, tmp_path)
    phone = portal.client('爸爸')
    sent = portal.client('媽媽').send('爸爸', '兩台都要收到')
    [on_phone] = phone.receive(wait=2)
    phone.ack(on_phone)
    assert portal.relay.status(sent.message_id)['state'] == 'acked'
    [on_computer] = computer.receive(wait=2)
    assert on_computer.id == sent.id and on_computer.body == '兩台都要收到'.encode()
    assert phone.receive(wait=0.5) == [], 'a device does not get again what it acknowledged'
    computer.ack(on_computer)
    [row] = portal.relay._db.execute('SELECT length(body) AS n FROM messages WHERE message_id = ?',
                                     (sent.message_id,)).fetchall()
    assert row['n'] == 0, 'the content goes once every device has it'


def test_a_reply_reaches_the_device_that_asked_even_with_another_one_listening(portal, tmp_path):
    computer = pair(portal, tmp_path)
    phone = portal.client('爸爸')
    question = computer.send('媽媽', '晚餐吃什麼？')
    [arrived] = portal.client('媽媽').receive(wait=2)
    portal.client('媽媽').reply(arrived, '爸爸', '火鍋')
    phone.receive(wait=2)   # the other device takes its copy first
    replies = computer.receive(wait=2)
    assert [envelope.body for envelope in replies] == ['火鍋'.encode()] and question.id


def test_a_device_added_later_still_gets_what_is_waiting_but_nothing_waits_for_it(portal, tmp_path):
    before = portal.client('媽媽').send('爸爸', '配對前')
    computer = pair(portal, tmp_path)
    after = portal.client('媽媽').send('爸爸', '配對後')
    assert {envelope.id for envelope in computer.receive(wait=2)} == {before.id, after.id}
    phone = portal.client('爸爸')
    for envelope in phone.receive(wait=2):
        phone.ack(envelope)
    [row] = portal.relay._db.execute('SELECT length(body) AS n FROM messages WHERE message_id = ?',
                                     (before.message_id,)).fetchall()
    assert row['n'] == 0, 'the device that came later is not waited for'


def test_messages_waiting_when_the_operator_issues_a_new_token_still_arrive(portal, tmp_path):
    waiting = portal.client('媽媽').send('爸爸', '換登入碼前寄的')
    token = portal.registry.rotate('爸爸')
    fresh = PortalClient(portal.url, '爸爸', token=token, keys=portal.keys('爸爸'))
    assert [envelope.id for envelope in fresh.receive(wait=2)] == [waiting.id]


def test_a_file_goes_to_one_device(portal, tmp_path):
    computer = pair(portal, tmp_path)
    source = tmp_path / '錄製.bin'
    source.write_bytes(b'radar' * 1000)
    portal.client('媽媽').send_file('爸爸', source)
    phone = portal.client('爸爸')
    [notice] = phone.receive(wait=2)
    phone.fetch(notice, tmp_path / 'received.bin')
    phone.ack(notice)
    assert (tmp_path / 'received.bin').read_bytes() == source.read_bytes()
    assert computer.receive(wait=0.5) == [], 'its chunks are gone once one device has it'


def test_content_kept_for_a_device_that_never_acknowledges_goes_after_the_time_to_live(tmp_path):
    clock = [1_800_000_000.0]
    registry = Registry(tmp_path / 'portal.sqlite3', clock=lambda: clock[0])
    registry.add('爸爸', Role.CLIENT, customer='王家')
    registry.devices.add('爸爸', '電腦', 'operator')
    relay = Relay(tmp_path / 'portal.sqlite3', clock=lambda: clock[0], per_device=True)
    from cloudyfami_portal import Envelope
    clock[0] += 1
    envelope = Envelope.new('媽媽', '爸爸', 'x', clock=lambda: int(clock[0]))
    relay.submit(envelope, 'test')
    phone, computer = [device.id for device in registry.devices.list('爸爸')]
    relay.claim('爸爸', 'test', device=phone)
    relay.ack('爸爸', envelope.message_id, 'test', phone)
    relay.close()
    relay = Relay(tmp_path / 'portal.sqlite3', clock=lambda: clock[0], per_device=True)
    assert len(relay.claim('爸爸', 'test', device=computer)) == 1, 'kept for the other device across a restart'
    clock[0] += relay.policy.ttl + 1
    relay.sweep()
    assert relay.claim('爸爸', 'test', device=computer) == []
    relay.close()
    registry.close()


def test_a_new_device_that_typed_what_home_calls_the_person_is_told_so(portal):
    # 2026-12-10: the top of /home shows what the family calls a person; a new device typed that for the name.
    portal.registry.add_family('測試家族')
    portal.registry.place('爸爸', family='測試家族', title='老爸')
    typed = joining.start(portal.url, '老爸', '主畫面')
    with pytest.raises(DeviceRefused, match='新裝置上填的名稱是「老爸」，那是家裡的叫法.*改填「爸爸」'):
        joining.Approval.begin(portal.client('爸爸'), typed.code)
    with pytest.raises(DeviceRefused, match='找不到這個配對碼.*名稱是「媽媽」'):
        joining.Approval.begin(portal.client('媽媽'), typed.code)   # not what home calls 媽媽: nothing said
