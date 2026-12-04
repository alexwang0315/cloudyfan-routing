"""Vouching for a person's new key (ADR 0045): their own old signing key, a family member, or the operator,
and what a platform that went bad cannot do with it."""
import threading

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.endorsement import Endorsement
from cloudyfami_portal.endorsement import fingerprint as both_keys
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


def verify_in_person(portal, who, peer):
    """`who` compares `peer`'s two keys in person (`keys trust` with the combined fingerprint)."""
    theirs = portal.keys(peer)
    portal.keys(who).verify(peer, theirs.public_key, theirs.sign_public, both_keys(theirs.public_key, theirs.sign_public))


def new_fingerprint(client):
    return both_keys(client.keys.public_key, client.keys.sign_public)


def rotate_own(client):
    replaced = client.keys.public_key
    client.keys.rotate()
    client.publish_key()
    client.endorse_own(replaced)


def test_a_key_replaced_on_a_device_one_still_has_is_taken_on_its_own_word(portal):
    knows(portal, '媽媽', '爸爸')
    rotate_own(portal.client('爸爸'))
    mom = portal.client('媽媽')
    mom.send('爸爸', '換鑰後')
    assert mom.endorsed['爸爸'] == '爸爸 用自己原本的金鑰確認'
    assert mom.keys.vouched()['爸爸']['label'] == '爸爸 用自己原本的金鑰確認', 'kept, to show later'


def test_a_family_member_vouches_for_a_new_key_after_comparing_both_keys(portal, tmp_path):
    knows(portal, '小明', '媽媽')
    verify_in_person(portal, '小明', '媽媽')
    knows(portal, '小明', '爸爸')
    knows(portal, '媽媽', '爸爸')
    knows(portal, '李一', '爸爸')
    new = lost_every_device(portal, tmp_path)
    with pytest.raises(FingerprintMismatch):
        portal.client('媽媽').endorse('爸爸', new.keys.fingerprint)   # only the encryption key: not enough
    portal.client('媽媽').endorse('爸爸', new_fingerprint(new))
    sibling = portal.client('小明')
    sibling.send('爸爸', '你換手機了？')
    assert sibling.endorsed['爸爸'] == '由家人 媽媽 確認'
    assert [envelope.body for envelope in new.receive(wait=2)][-1] == '你換手機了？'.encode()
    with pytest.raises(KeyChanged):   # 李一 does not know 媽媽 by signing key
        portal.client('李一').send('爸爸', '還是要唸指紋')


def test_only_the_person_or_their_family_may_vouch(portal, tmp_path):
    knows(portal, '李一', '爸爸')
    new = lost_every_device(portal, tmp_path)
    with pytest.raises(Forbidden):
        portal.client('李一').endorse('爸爸', new_fingerprint(new))


def test_own_word_is_given_only_for_the_key_on_this_device(portal, tmp_path):
    dad = portal.client('爸爸')
    replaced = dad.keys.public_key
    dad.keys.rotate()
    dad.publish_key()
    attacker = KeyStore(tmp_path / 'attacker', '爸爸')
    attacker.create()
    portal.registry.keys.put('爸爸', attacker.public_key)   # the directory now says another key
    with pytest.raises(FingerprintMismatch):
        dad.endorse_own(replaced)


def test_a_signing_key_swapped_in_the_directory_is_caught_by_the_fingerprint(portal, tmp_path):
    knows(portal, '媽媽', '爸爸')
    new = lost_every_device(portal, tmp_path)
    shown = new_fingerprint(new)
    attacker = KeyStore(tmp_path / 'attacker', '爸爸')
    with portal.registry._lock:   # as a platform that went bad could, past what put() allows
        portal.registry._db.execute('UPDATE public_keys SET sign_key = ? WHERE name = ?', (attacker.sign_public, '爸爸'))
    with pytest.raises(FingerprintMismatch):
        portal.client('媽媽').endorse('爸爸', shown)


def test_a_signing_key_is_never_taken_from_the_directory_for_a_peer_pinned_before(portal, tmp_path):
    late = KeyStore(tmp_path / 'late', '小明')
    late.create()
    late.pin('爸爸', portal.keys('爸爸').public_key)   # as a client from before signing keys did
    client = PortalClient(portal.url, '小明', token=portal.token('小明'), keys=late)
    client.send('爸爸', '舊的聯絡人')
    assert '爸爸' not in late.signers()
    rotate_own(portal.client('爸爸'))
    with pytest.raises(KeyChanged):
        PortalClient(portal.url, '小明', token=portal.token('小明'), keys=late).send('爸爸', '要核對指紋')


def test_an_old_endorsement_cannot_bring_back_a_replaced_key(portal):
    mom = knows(portal, '媽媽', '爸爸')
    dad = portal.client('爸爸')
    rotate_own(dad)
    second = dad.keys.public_key
    portal.client('媽媽').send('爸爸', '第二把')
    rotate_own(dad)
    portal.client('媽媽').send('爸爸', '第三把')
    portal.registry.keys.put('爸爸', second)   # a platform serving the second key again, with its endorsement
    with pytest.raises(KeyChanged):
        portal.client('媽媽').send('爸爸', '不能退回')
    assert mom


def test_an_endorsement_signed_by_anyone_else_is_refused_and_ignored(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    replaced = portal.keys('爸爸').public_key
    new = lost_every_device(portal, tmp_path)
    stranger = KeyStore(tmp_path / 'stranger', '媽媽').signing_key
    forged = Endorsement.make(stranger, '爸爸', '媽媽', 'member', replaced, new.keys.public_key, new.keys.sign_public, 1)
    with pytest.raises((BadRequest, PortalError)):
        portal.client('媽媽')._call('POST', '/v1/keys/%E7%88%B8%E7%88%B8/endorsements', forged.to_json())
    portal.registry.keys.endorse(forged)   # as a platform that went bad could
    with pytest.raises(KeyChanged):
        portal.client('小明').send('爸爸', '不接受')


def test_the_operator_vouches_only_for_clients_that_chose_to_trust_it(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    knows(portal, '李一', '爸爸')
    new = lost_every_device(portal, tmp_path)
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        status, body = call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/endorse', {'fingerprint': 'ffff'})
        assert status == 409 and '不一樣' in body['error']
        assert call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/endorse',
                    {'fingerprint': new_fingerprint(new)})[0] == 200
    finally:
        console.shutdown()
    portal.keys('小明').trust_operator(console.operator_public)
    sibling = portal.client('小明')
    sibling.send('爸爸', '營運端確認過了')
    assert sibling.endorsed['爸爸'] == '由 Cloudyfami 營運端確認'
    with pytest.raises(KeyChanged):   # 李一 never set the operator's key
        portal.client('李一').send('爸爸', '沒設營運端公鑰')


def test_a_new_device_by_pairing_gets_the_signing_key_and_who_it_knows(portal, tmp_path):
    from test_devices import pair

    knows(portal, '爸爸', '媽媽')
    computer = pair(portal, tmp_path)
    assert computer.keys.sign_public == portal.keys('爸爸').sign_public
    assert computer.keys.signers()['媽媽'] == portal.keys('爸爸').signers()['媽媽']


def test_a_signing_key_only_recorded_at_first_contact_cannot_vouch_for_someone_else(portal, tmp_path):
    knows(portal, '小明', '李一')   # 李一's signing key recorded, never compared in person
    knows(portal, '小明', '爸爸')
    replaced = portal.keys('爸爸').public_key
    new = lost_every_device(portal, tmp_path)
    li = portal.keys('李一')
    forged = Endorsement.make(li.signing_key, '爸爸', '李一', 'member', replaced, new.keys.public_key,
                              new.keys.sign_public, 1)
    portal.registry.keys.endorse(forged)   # a platform that went bad files it anyway
    with pytest.raises(KeyChanged):
        portal.client('小明').send('爸爸', '不接受')


def test_a_member_endorsement_by_the_person_themselves_does_not_change_their_signing_key(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    replaced = portal.keys('爸爸').public_key
    old_signer = portal.keys('爸爸').signing_key
    new = lost_every_device(portal, tmp_path)
    sneaky = Endorsement.make(old_signer, '爸爸', '爸爸', 'member', replaced, new.keys.public_key,
                              new.keys.sign_public, 1)
    portal.registry.keys.endorse(sneaky)
    with pytest.raises(KeyChanged):
        portal.client('小明').send('爸爸', '不接受')


def test_trusting_by_the_encryption_key_alone_forgets_the_old_signing_key(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    new = lost_every_device(portal, tmp_path)
    portal.keys('小明').trust('爸爸', new.keys.public_key, new.keys.fingerprint)
    assert '爸爸' not in portal.keys('小明').signers()


def test_the_endorser_takes_the_new_keys_too(portal, tmp_path):
    knows(portal, '媽媽', '爸爸')
    new = lost_every_device(portal, tmp_path)
    mom = portal.client('媽媽')
    mom.endorse('爸爸', new_fingerprint(new))
    mom.send('爸爸', '我確認過了')
    assert portal.keys('媽媽').signer('爸爸') == (new.keys.sign_public, True)


def test_an_endorsement_with_values_out_of_range_is_ignored_not_a_crash(portal, tmp_path):
    knows(portal, '小明', '爸爸')
    replaced = portal.keys('爸爸').public_key
    new = lost_every_device(portal, tmp_path)
    record = Endorsement.make(portal.keys('媽媽').signing_key, '爸爸', '媽媽', 'member', replaced,
                              new.keys.public_key, new.keys.sign_public, 1).to_json()
    portal.registry.keys.endorse(Endorsement.from_json({**record, 'at': 2**70}))
    with pytest.raises(KeyChanged):
        portal.client('小明').send('爸爸', '格式不對')


def test_a_self_endorsement_still_names_who_first_vouched_for_the_signing_key(portal, tmp_path):
    knows(portal, '小明', '媽媽')
    verify_in_person(portal, '小明', '媽媽')
    knows(portal, '小明', '爸爸')
    knows(portal, '媽媽', '爸爸')
    new = lost_every_device(portal, tmp_path)
    portal.client('媽媽').endorse('爸爸', new_fingerprint(new))
    portal.client('小明').send('爸爸', '家人確認')
    rotate_own(new)
    portal.client('小明').send('爸爸', '又換了')
    assert portal.keys('小明').vouched()['爸爸']['label'] == '爸爸 用自己原本的金鑰確認；這把簽章金鑰先前由家人 媽媽 確認'


def test_a_verified_signing_key_handed_over_does_not_attach_to_another_key_pinned_here(tmp_path):
    keys = KeyStore(tmp_path / 'new', '小明')
    keys.create()
    other = KeyStore(tmp_path / 'other', '爸爸')
    other.create()
    keys.pin('爸爸', other.public_key)   # this device pinned some key for 爸爸 on its own
    handed = {'爸爸': {'key': (b'\x01' * 32).hex(), 'verified': True}}
    keys.install(keys.private_key(), [], {'爸爸': (b'\x02' * 32).hex()}, signers=handed)
    assert keys.signer('爸爸') is None


def test_the_first_signing_key_published_for_a_key_stays(portal, tmp_path):
    dad = portal.keys('爸爸')
    first = portal.registry.keys.get('爸爸').sign_key
    other = KeyStore(tmp_path / 'other-device', '爸爸')
    other.install(dad.private_key())   # a device paired before signing keys: same key, its own signing key
    PortalClient(portal.url, '爸爸', token=portal.token('爸爸'), keys=other).publish_key()
    assert portal.registry.keys.get('爸爸').sign_key == first
    dad.rotate()
    portal.client('爸爸').publish_key()   # a new encryption key may come with a new signing key
    assert portal.registry.keys.get('爸爸').sign_key == dad.sign_public
