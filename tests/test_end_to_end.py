"""The platform and anyone on the way see who, when and how big, never content (#97)."""
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from support import Accounts
from test_offline_redelivery import Clock

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.http_link import AccessLog, HttpLink, PortalClient
from cloudyfami_portal.identity import Role
from cloudyfami_portal.keys import KeyChanged, KeyStore
from cloudyfami_portal.sealing import Pair, seal
from cloudyfami_portal.transfer import Transfers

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
    assert bob.receive(wait=2) == []
    assert [item['id'] for item in bob.refused] == [sent.id] and 'does not open' in bob.refused[0]['reason']
    assert portal.relay.status(sent.message_id)['state'] == 'acked'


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

    bob.keys.trust('甲', bob.directory_key('甲'))
    bob = portal.client('乙')
    bob.send('甲', '確認過指紋了')
    after = alice.send('乙', '這次是信任過的金鑰')
    assert bob.receive(wait=2) == [after]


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
