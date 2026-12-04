"""Vouching for a person's new key (ADR 0045): their own old signing key, a family member, or the operator."""
import threading

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.endorsement import Endorsement
from cloudyfami_portal.http_link import BadRequest, Forbidden, HttpLink, PortalClient, PortalError
from cloudyfami_portal.keys import FingerprintMismatch, KeyChanged, KeyStore
from cloudyfami_portal.operator_console import OperatorConsole


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.relay, accounts.db = link.url, relay, db
    accounts.registry.set_phase_one_open(True)   # 李一, of another family, may message 爸爸
    accounts.registry.add_family('王家族')
    for name in ('爸爸', '媽媽', '小明'):
        accounts.token(name, customer='王家')
        accounts.registry.place(name, family='王家族')
    accounts.token('李一', customer='李家')
    for name in ('爸爸', '媽媽', '小明', '李一'):
        accounts.client(name).publish_key()   # with their signing keys
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def knows(portal, who, peer):
    """`who` messages `peer` once, so it pins `peer`'s keys."""
    client = portal.client(who)
    client.send(peer, '你好')
    return client


def lost_every_device(portal, tmp_path, name='爸爸'):
    """`name` lost all their devices: a new token from the operator, and new keys made on the new device."""
    token = portal.registry.rotate(name)
    new = PortalClient(portal.url, name, token=token, keys=KeyStore(tmp_path / 'new-device', name))
    new.keys.create()
    new.publish_key()
    return new


def test_a_key_replaced_on_a_device_one_still_has_is_taken_on_its_own_word(portal):
    mom = knows(portal, '媽媽', '爸爸')
    dad = portal.client('爸爸')
    dad.keys.rotate()
    dad.publish_key()
    dad.endorse('爸爸')
    fresh = portal.client('媽媽')
    fresh.send('爸爸', '換鑰後')
    assert fresh.endorsed['爸爸'] == '爸爸 用自己原本的金鑰確認' and mom


def test_a_family_member_vouches_for_a_new_key_after_comparing_the_fingerprint(portal, tmp_path):
    knows(portal, '小明', '媽媽')
    knows(portal, '小明', '爸爸')
    knows(portal, '李一', '爸爸')
    new = lost_every_device(portal, tmp_path)
    with pytest.raises(FingerprintMismatch):
        portal.client('媽媽').endorse('爸爸', '0000 0000')
    portal.client('媽媽').endorse('爸爸', new.keys.fingerprint)
    sibling = portal.client('小明')
    sibling.send('爸爸', '你換手機了？')
    assert sibling.endorsed['爸爸'] == '由家人 媽媽 確認'
    assert [envelope.body for envelope in new.receive(wait=2)][-1] == '你換手機了？'.encode()
    with pytest.raises(KeyChanged):   # 李一 does not know 媽媽 by signing key
        portal.client('李一').send('爸爸', '還是要唸指紋')


def test_only_the_person_or_their_family_may_vouch(portal, tmp_path):
    new = lost_every_device(portal, tmp_path)
    with pytest.raises(Forbidden):
        portal.client('李一').endorse('爸爸', new.keys.fingerprint)


def test_an_endorsement_signed_by_anyone_else_is_refused_by_the_platform_and_ignored_by_clients(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    new = lost_every_device(portal, tmp_path)
    stranger = KeyStore(tmp_path / 'stranger', '媽媽').signing_key
    forged = Endorsement.make(stranger, '爸爸', new.keys.public_key, new.keys.sign_public, 1, 'member', '媽媽')
    with pytest.raises((BadRequest, PortalError)):
        portal.client('媽媽')._call('POST', '/v1/keys/%E7%88%B8%E7%88%B8/endorsements', forged.to_json())
    portal.registry.keys.endorse(forged)   # as a platform that went bad could
    with pytest.raises(KeyChanged):
        portal.client('小明').send('爸爸', '不接受')


def test_the_operator_vouches_as_a_last_resort_and_says_so(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    new = lost_every_device(portal, tmp_path)
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        status, body = call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/endorse', {'fingerprint': 'ffff'})
        assert status == 409 and '不一樣' in body['error']
        assert call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/endorse',
                    {'fingerprint': new.keys.fingerprint})[0] == 200
    finally:
        console.shutdown()
    sibling = portal.client('小明')
    sibling.send('爸爸', '營運端確認過了')
    assert sibling.endorsed['爸爸'] == '由 Cloudyfami 營運端確認'


def test_a_new_device_by_pairing_gets_the_signing_key_and_who_it_knows(portal, tmp_path):
    from test_devices import pair

    knows(portal, '爸爸', '媽媽')
    computer = pair(portal, tmp_path)
    assert computer.keys.sign_public == portal.keys('爸爸').sign_public
    assert computer.keys.signers()['媽媽'] == portal.keys('爸爸').signers()['媽媽']
