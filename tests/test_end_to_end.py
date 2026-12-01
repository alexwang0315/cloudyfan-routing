"""The platform and anyone on the way see who, when and how big, never content (#97)."""
import dataclasses
import hashlib
import os
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from support import Accounts
from test_offline_redelivery import Clock

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.http_link import AccessLog, FileCorrupted, HttpLink, PortalClient, PortalError
from cloudyfami_portal.identity import Role
from cloudyfami_portal.keys import KeyChanged, KeyStore
from cloudyfami_portal.relay import DEFAULT_POLICY
from cloudyfami_portal.sealing import CHUNK, Pair, SealError, seal, seal_chunk
from cloudyfami_portal.transfer import (
    CHUNK_MIN,
    FileChanged,
    Manifest,
    Transfers,
    open_file_info,
)

SECRET = '藏在客廳第三格抽屜的備用鑰匙'


class Portal(Accounts):
    def __init__(self, tmp_path):
        self.db = tmp_path / 'portal.sqlite3'
        super().__init__(self.db, state_dir=tmp_path / 'devices')
        self.clock = Clock()
        self.relay = Relay(self.db, clock=self.clock)
        self.spool = tmp_path / 'spool'
        self.log_path = tmp_path / 'access.log'
        self.access_log = AccessLog(self.log_path)
        self.link = HttpLink(self.relay, registry=self.registry, transfers=Transfers(self.relay, self.spool),
                             access_log=self.access_log).start()
        self.url = self.link.url

    def stored(self):
        """Every byte the platform keeps: database, spool and access log."""
        files = [*self.db.parent.glob('portal.sqlite3*'), *self.spool.rglob('*'), self.log_path]
        return b''.join(path.read_bytes() for path in files if path.is_file())

    def close(self):
        self.link.stop()
        self.relay.close()
        self.access_log.close()
        super().close()


@pytest.fixture
def portal(tmp_path):
    portal = Portal(tmp_path)
    yield portal
    portal.close()


def test_the_platform_keeps_no_plaintext_and_the_recipient_reads_it(portal):
    sent = portal.client('甲').send('乙', SECRET)
    bob = portal.client('乙')
    assert [envelope.body.decode() for envelope in bob.receive(wait=2)] == [SECRET]
    stored = portal.stored()
    assert sent.message_id in stored
    assert SECRET.encode() not in stored and SECRET not in portal.log_path.read_text(encoding='utf-8')


def test_a_body_altered_on_the_platform_is_refused_and_never_handed_on(portal):
    sent = portal.client('甲').send('乙', SECRET)
    with portal.relay.transaction() as db:
        body = bytearray(db.execute('SELECT body FROM messages WHERE message_id = ?', (sent.message_id,)).fetchone()[0])
        body[20] ^= 0x01
        db.execute('UPDATE messages SET body = ? WHERE message_id = ?', (bytes(body), sent.message_id))
    bob = portal.client('乙')
    for _ in range(DEFAULT_POLICY.max_attempts):
        assert bob.receive() == []
        portal.clock.now += DEFAULT_POLICY.ack_timeout + 1
    assert [item['id'] for item in bob.refused] == [sent.id] and 'does not open' in bob.refused[0]['reason']
    assert sent.id not in bob.acked
    record = portal.relay.status(sent.message_id)
    assert (record['state'], record['attempts']) == ('failed', DEFAULT_POLICY.max_attempts)


def test_a_base_sending_under_a_clients_name_is_refused(portal):
    base = PortalClient(portal.url, '甲', token=portal.token('甲基地', Role.BASE))
    bob = portal.client('乙')
    forged = Envelope.new('甲', '乙', '我是甲，請開門')
    base.resend(seal(Pair(X25519PrivateKey.generate(), portal.keys('乙').public_key, True), forged))
    plain = Envelope.new('甲', '乙', '沒封裝的假訊息')
    base.resend(plain)
    handled = []
    bob.listen(handled.append, until=time.monotonic() + 1, wait=0.5)
    assert handled == []
    assert [item['id'] for item in bob.refused] == [forged.id, plain.id]


def test_a_changed_key_is_refused_until_trusted(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    alice.send('乙', '第一次聯絡')
    assert len(bob.receive(wait=2)) == 1
    new_phone = KeyStore(portal.state_dir / 'new-phone', '甲')
    new_phone.create()
    alice = PortalClient(portal.url, '甲', token=portal.token('甲'), keys=new_phone)
    before = alice.send('乙', '換了手機')

    bob = portal.client('乙')
    with pytest.raises(KeyChanged) as changed:
        bob.send('甲', '給甲')
    assert changed.value.peer == '甲'
    assert bob.receive(wait=2) == [] and [item['id'] for item in bob.refused] == [before.id]
    assert 'changed' in bob.refused[0]['reason']

    bob.keys.trust('甲', bob.directory_key('甲'), new_phone.fingerprint)
    bob = portal.client('乙')
    bob.send('甲', '確認過指紋了')
    after = alice.send('乙', '這次是信任過的金鑰')
    assert bob.receive(wait=2) == [after]
    bob.ack(after)
    portal.clock.now += DEFAULT_POLICY.ack_timeout + 1
    assert bob.receive() == [before]


def test_a_sender_whose_clock_is_days_behind_still_gets_through(portal):
    alice, now = portal.client('甲'), time.time()
    slow = Envelope.new('甲', '乙', '時鐘慢了九天', clock=lambda: now - 9 * 24 * 3600)
    alice.resend(alice.seal(slow))
    bob = portal.client('乙')
    assert bob.receive(wait=2) == [slow] and not bob.refused


def test_a_running_client_notices_a_peers_new_key_and_opens_its_messages_once_trusted(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    alice.send('乙', '換金鑰前')
    [first] = bob.receive(wait=2)
    bob.ack(first)
    alice.keys.rotate()
    alice.publish_key()
    after = alice.send('乙', '換金鑰後')
    assert bob.receive(wait=2) == [] and 'changed' in bob.refused[-1]['reason']
    bob.keys.trust('甲', bob.directory_key('甲'), alice.keys.fingerprint)
    portal.clock.now += DEFAULT_POLICY.ack_timeout + 1
    assert bob.receive() == [after]


def test_a_message_sealed_before_the_recipient_rotated_still_opens(portal):
    sent = portal.client('甲').send('乙', '換金鑰前送出')
    bob = portal.client('乙')
    bob.keys.rotate()
    bob.publish_key()
    assert bob.receive(wait=2) == [sent]


def test_a_sender_whose_key_is_not_known_here_yet_waits_instead_of_being_refused(portal):
    portal.token('丁', Role.CLIENT, home='丁基地')
    base = PortalClient(portal.url, '丁', token=portal.token('丁基地', Role.BASE))
    stranger = KeyStore(portal.state_dir, '丁')
    stranger.create()
    early = Envelope.new('丁', '乙', '金鑰還沒同步到這裡')
    base.resend(seal(stranger.sending(portal.keys('乙').public_key), early))
    bob = portal.client('乙')
    assert bob.receive(wait=1) == [] and not bob.refused
    assert portal.relay.status(early.message_id)['state'] == 'delivered'
    portal.publish('丁')
    portal.clock.now += 61
    assert bob.receive() == [early]


def a_file(tmp_path, name='家中平面圖-機密.bin'):
    source = tmp_path / name
    source.write_bytes(SECRET.encode() + os.urandom(2 * CHUNK_MIN))
    return source


def test_a_file_crosses_the_platform_sealed_and_arrives_whole(portal, tmp_path):
    source = a_file(tmp_path)
    manifest, sent = portal.client('甲').send_file('乙', source, chunk_size=CHUNK_MIN)
    bob = portal.client('乙')
    [envelope] = bob.receive(wait=2)
    info = bob.fetch(envelope, tmp_path / 'received.bin')
    assert info == sent and info.name == source.name
    assert (tmp_path / 'received.bin').read_bytes() == source.read_bytes()
    stored = portal.stored()
    assert manifest.transfer_id in stored
    assert SECRET.encode() not in stored and source.name.encode() not in stored
    assert source.read_bytes()[CHUNK_MIN:CHUNK_MIN + 64] not in stored


def test_a_chunk_replaced_together_with_its_hash_does_not_open(portal, tmp_path, monkeypatch):
    portal.client('甲').send_file('乙', a_file(tmp_path), chunk_size=CHUNK_MIN)
    bob = portal.client('乙')
    [envelope] = bob.receive(wait=2)
    manifest = Manifest.from_envelope(envelope)
    original = bob._download_chunk
    forged = os.urandom(manifest.chunk_length(1))

    def swap_chunk_one(transfer_id, index):
        return forged if index == 1 else original(transfer_id, index)

    chunks = (*manifest.chunks[:1], hashlib.sha256(forged).hexdigest(), *manifest.chunks[2:])
    altered = dataclasses.replace(envelope, body=dataclasses.replace(manifest, chunks=chunks).to_bytes())
    monkeypatch.setattr(bob, '_download_chunk', swap_chunk_one)
    with pytest.raises(FileCorrupted, match='chunk 1 does not open'):
        bob.fetch(altered, tmp_path / 'received.bin')
    assert not (tmp_path / 'received.bin').exists() and not (tmp_path / 'received.bin.part').exists()


def test_a_transfer_whose_sealed_details_were_altered_is_refused(portal, tmp_path):
    manifest, _ = portal.client('甲').send_file('乙', a_file(tmp_path), chunk_size=CHUNK_MIN)
    sealed = bytearray(manifest.sealed)
    sealed[-1] ^= 0x01
    altered = dataclasses.replace(manifest, sealed=bytes(sealed)).to_bytes()
    with portal.relay.transaction() as db:
        db.execute('UPDATE messages SET body = ? WHERE message_id = ?', (altered, manifest.transfer_id))
    bob = portal.client('乙')
    assert bob.receive(wait=2) == [] and [item['id'] for item in bob.refused] == [manifest.id]


def test_a_file_changed_after_it_was_prepared_is_not_sealed_again(portal, tmp_path):
    source = a_file(tmp_path)
    alice = portal.client('甲')
    manifest, _ = alice.prepare_file('乙', source, chunk_size=CHUNK_MIN)
    data = source.read_bytes()
    source.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(FileChanged):
        alice.upload(manifest, source)


def test_a_file_a_base_reposts_under_another_clients_name_is_refused(portal, tmp_path):
    base = PortalClient(portal.url, '基地', token=portal.token('基地', Role.BASE))
    carol, source = portal.client('丙'), a_file(tmp_path)
    manifest, _ = carol.prepare_file('乙', source, chunk_size=CHUNK_MIN)
    pair = carol._keys().sending(carol.peer_key('乙'))
    info, _ = open_file_info([pair], manifest)
    key, data = pair.key(manifest.transfer_id, CHUNK), source.read_bytes()
    forged = dataclasses.replace(manifest, sender='甲')
    base.upload_chunks(forged, lambda index: seal_chunk(key, manifest.transfer_id, index,
                                                        data[index * info.chunk_size:(index + 1) * info.chunk_size]))
    with pytest.raises(PortalError, match='400'):
        base.resend(forged.envelope())
    bob = portal.client('乙')
    assert bob.receive(wait=2) == [] and [item['id'] for item in bob.refused] == [manifest.id]
    for read in (bob.file_info, lambda envelope: bob.fetch(envelope, tmp_path / 'received.bin')):
        with pytest.raises(SealError, match='does not open'):
            read(forged.envelope())
