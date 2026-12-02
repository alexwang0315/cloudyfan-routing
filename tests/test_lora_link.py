import random

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from cloudyfami_portal import DeliveryPolicy, Envelope, Kind, Relay
from cloudyfami_portal.lora_link import FRAME_MAX_BYTES, SEGMENT_BYTES, LinkPolicy, LoRaLink, RefusedOnLink
from cloudyfami_portal.lora_sim import Channel, LossyAir
from cloudyfami_portal.sealing import Pair, open_sealed, public_bytes, seal
from cloudyfami_portal.transfer import Manifest

DEFAULT = LinkPolicy()


class Endpoint:
    def __init__(self, name, policy=DEFAULT):
        self.received, self.delivered, self.failed = [], [], []
        self.link = LoRaLink(name, policy=policy, on_message=lambda envelope, hops: self.received.append(envelope),
                             on_delivered=self.delivered.append,
                             on_failed=lambda envelope, reason: self.failed.append((envelope, reason)))


def pair(policy=DEFAULT, **air):
    a, b = Endpoint('基地-甲', policy), Endpoint('基地-乙', policy)
    channel = Channel([a.link, b.link], LossyAir(random.Random(air.pop('seed', 1)), **air))
    return a, b, channel


def message_of(segments, kind=Kind.TEXT):
    overhead = len(Envelope.new('基地-甲', '乙', b'', kind).to_compact())
    return Envelope.new('基地-甲', '乙', b'x' * (segments * SEGMENT_BYTES - overhead - 10), kind)


def segments_on_air(channel, envelope):
    return [frame for _, _, frame in channel.on_air if frame[0] & 0x0F == 1 and frame[1:7] == envelope.message_id[:6]]


def test_a_single_packet_message_arrives_unchanged():
    a, b, channel = pair()
    sent = Envelope.new('基地-甲', '乙', '需要協助', Kind.SIGNAL)
    a.link.send(sent)
    channel.run_until_idle()
    assert b.received == [sent] and a.delivered == [sent]
    assert len(segments_on_air(channel, sent)) == 1


def test_a_three_segment_message_arrives_unchanged():
    a, b, channel = pair()
    sent = message_of(3)
    a.link.send(sent)
    channel.run_until_idle()
    assert b.received == [sent]
    assert len(segments_on_air(channel, sent)) == 3
    assert all(len(frame) <= FRAME_MAX_BYTES for _, _, frame in channel.on_air)


@pytest.mark.parametrize('seed', range(30))
def test_with_30_percent_loss_duplicates_and_reordering_a_message_arrives_once_or_fails_clearly(seed):
    a, b, channel = pair(LinkPolicy(max_rounds=8), loss=0.3, duplicate=0.2, reorder=0.5, seed=seed)
    sent = message_of(4)
    a.link.send(sent)
    channel.run_until_idle()
    if a.delivered:
        assert b.received == [sent] and a.failed == []
    else:
        assert len(b.received) <= 1 and b.received in ([], [sent])
        [(envelope, reason)] = a.failed
        assert envelope == sent and 'no receipt after 8 rounds' in reason
    assert all(envelope == sent for envelope in b.received)


def test_most_messages_get_through_30_percent_loss():
    delivered = 0
    for seed in range(30):
        a, _, channel = pair(LinkPolicy(max_rounds=8), loss=0.3, duplicate=0.2, reorder=0.5, seed=seed)
        a.link.send(message_of(4))
        channel.run_until_idle()
        delivered += bool(a.delivered)
    assert delivered >= 28


def test_only_missing_segments_are_sent_again():
    a, b, channel = pair()
    sent = message_of(5)
    dropped = []

    class DropSegmentTwoOnce(LossyAir):
        def carry(self, packets):
            kept = []
            for packet in packets:
                if packet[0] & 0x0F == 1 and packet[7] == 2 and not dropped:
                    dropped.append(packet)
                    continue
                kept.append(packet)
            return kept

    channel.air = DropSegmentTwoOnce(random.Random(0))
    a.link.send(sent)
    channel.run_until_idle()
    assert b.received == [sent]
    assert sorted(frame[7] for frame in segments_on_air(channel, sent)) == [0, 1, 2, 2, 3, 4]
    assert [entry['detail'] for entry in a.link.log if entry['event'] == 'retransmit'] == ['round 2: segments [2]']


def test_a_message_that_never_gets_through_fails_with_the_reason_logged():
    a, _, channel = pair(LinkPolicy(max_rounds=3), loss=1.0)
    sent = message_of(2)
    a.link.send(sent)
    channel.run_until_idle()
    [(envelope, reason)] = a.failed
    assert envelope == sent and reason == 'no receipt after 3 rounds; 2 of 2 segments missing'
    assert [entry['event'] for entry in a.link.log] == ['queued', 'retransmit', 'retransmit', 'failed']


def test_a_short_signal_goes_out_before_a_text_queued_earlier():
    a, b, channel = pair()
    text, signal = message_of(3), Envelope.new('基地-甲', '乙', '需要協助', Kind.SIGNAL)
    a.link.send(text)
    a.link.send(signal)
    channel.run_until_idle()
    first = next(frame for _, sender, frame in channel.on_air if sender == '基地-甲')
    assert first[1:7] == signal.message_id[:6]
    assert b.received == [signal, text]


def test_a_file_transfer_and_an_oversized_message_are_refused_with_a_reason():
    a, _, _ = pair(LinkPolicy(max_message_bytes=600))
    manifest = Manifest(b'\1' * 16, '基地-甲', '乙', 0, 10, 'a' * 64, 64 * 1024, ('b' * 64,), b'sealed')
    with pytest.raises(RefusedOnLink, match='file transfers wait for the internet'):
        a.link.send(manifest.envelope())
    big = Envelope.new('基地-甲', '乙', b'x' * 700)
    with pytest.raises(RefusedOnLink, match='exceeds the LoRa limit of 600 bytes'):
        a.link.send(big)
    assert [entry['event'] for entry in a.link.log] == ['refused', 'refused']
    assert a.link.pending() == 0


def test_a_duplicate_of_a_finished_message_is_not_delivered_twice():
    a, b, channel = pair(duplicate=1.0, reorder=1.0)
    sent = message_of(3)
    a.link.send(sent)
    channel.run_until_idle()
    channel.run(20)
    assert b.received == [sent]


def test_the_relay_carries_messages_over_lora_without_any_change(tmp_path):
    base_a = Relay(tmp_path / 'a.sqlite3', policy=DeliveryPolicy(ack_timeout=30))
    base_b = Relay(tmp_path / 'b.sqlite3')
    try:
        link_a = LoRaLink('基地-甲', on_delivered=lambda envelope: base_a.ack('乙', envelope.message_id, 'lora'))
        link_b = LoRaLink('基地-乙', on_message=lambda envelope, hops: base_b.submit(envelope, 'lora'))
        channel = Channel([link_a, link_b], LossyAir(random.Random(7), loss=0.3, duplicate=0.2, reorder=0.5))
        sent = [Envelope.new('甲', '乙', f'第 {n} 則，' + '內容' * 60) for n in range(3)]
        for envelope in sent:
            base_a.submit(envelope, 'http')
        for envelope in base_a.claim('乙', 'lora'):
            link_a.send(envelope)
        channel.run_until_idle()
        arrived = base_b.claim('乙', 'http')
        assert sorted(arrived, key=lambda envelope: envelope.id) == sorted(sent, key=lambda envelope: envelope.id)
        assert all(base_a.status(envelope.message_id)['state'] == 'acked' for envelope in sent)
        assert {item['link'] for item in base_b.transmissions() if item['to'] == 'queued'} == {'lora'}
    finally:
        base_a.close()
        base_b.close()


def test_link_policy_rejects_limits_that_cannot_work():
    with pytest.raises(ValueError):
        LinkPolicy(max_message_bytes=SEGMENT_BYTES * 255 + 1)
    with pytest.raises(ValueError):
        LinkPolicy(max_rounds=0)


@pytest.mark.parametrize('seed', range(10))
def test_a_sealed_signal_crosses_lossy_air_at_most_once_and_opens(seed):
    alice, bob = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    a, b, channel = pair(loss=0.3, duplicate=0.2, reorder=0.5, seed=seed)
    written = Envelope.new('alice', 'bob', '跌倒，需要協助', Kind.SIGNAL)
    a.link.send(seal(Pair(alice, public_bytes(bob), True), written))
    channel.run_until_idle()
    assert len(b.received) <= 1 and (b.received or a.failed)
    for arrived in b.received:
        assert open_sealed([Pair(bob, public_bytes(alice), False)], arrived)[0] == written


def test_sealing_leaves_124_bytes_of_text_in_one_packet_between_alice_and_bob():
    pairing = Pair(X25519PrivateKey.generate(), public_bytes(X25519PrivateKey.generate()), True)

    def frames(size):
        a, _, channel = pair()
        a.link.send(seal(pairing, Envelope.new('alice', 'bob', b'x' * size, Kind.SIGNAL)))
        channel.run_until_idle()
        return len([frame for _, _, frame in channel.on_air if frame[0] & 0x0F == 1])

    assert frames(124) == 1 and frames(125) == 2


def test_a_message_its_base_forgot_still_goes_out_but_leaves_nothing_in_the_log():
    link = LoRaLink('乙基地')
    envelope = Envelope.new('alice', 'carol', b'x' * 400)
    link.send(envelope, 0, hops=2)
    link.forget(envelope.id)
    sent = [frame for now in range(60) for frame in link.poll(now)]
    assert sent and all(entry['id'] != envelope.id for entry in link.log)


def test_a_link_ignores_every_frame_of_another_network():
    """#109: a research link and a normal one in range neither take nor acknowledge each other's frames."""
    a, b, channel = pair()
    b.link.network = 1
    sent = message_of(2)
    a.link.send(sent, 0)
    channel.run(60)
    assert b.received == [] and a.delivered == [] and [envelope for envelope, _ in a.failed] == [sent]
    assert not any(sender == b.link.name for _, sender, _ in channel.on_air)


def test_a_network_is_one_of_sixteen():
    with pytest.raises(ValueError):
        LoRaLink('基地-甲', network=16)


def test_a_message_the_receiver_does_not_keep_leaves_room_for_the_next_copy():
    """#109: someone else's copy under a message's id, dropped by the base, must not stop the real one."""
    a, b, channel = pair()
    kept = []
    b.link.on_message = lambda envelope, hops: kept.append(envelope) or envelope.body == b'real'
    fake = Envelope.new('基地-甲', '乙', b'fake')
    real = Envelope(fake.message_id, '基地-甲', '乙', fake.created_at, Kind.TEXT, b'real')
    a.link.send(fake, 0)
    channel.run_until_idle()
    a.link.send(real, channel.now)
    channel.run_until_idle()
    a.link.send(real, channel.now)
    channel.run_until_idle()
    assert [envelope.body for envelope in kept] == [b'fake', b'real']


def test_between_bases_only_a_message_a_known_base_signed_is_taken():
    """#110: a copy signed by no base, or by a key no base knows, does not take the real message's id."""
    from cloudyfami_portal import receipt as receipts

    sender_key, stranger_key = receipts.new_key(), receipts.new_key()
    trusted = [receipts.public_bytes(sender_key)]
    a, b, mallory = Endpoint('基地-甲'), Endpoint('基地-乙'), Endpoint('mallory')
    a.link.signing_key = sender_key
    b.link.trusted_keys = trusted
    channel = Channel([a.link, b.link, mallory.link], LossyAir(random.Random(1)))
    real = Envelope.new('基地-甲', '乙', '真的')
    for key in (None, stranger_key):
        mallory.link.signing_key = key
        mallory.link.send(Envelope(real.message_id, '基地-甲', '乙', real.created_at, Kind.TEXT, b'fake'), channel.now)
        channel.run(60)
    assert b.received == []
    a.link.send(real, channel.now)
    channel.run_until_idle()
    assert b.received == [real] and a.delivered == [real]
    receipt = Envelope.new('乙', '基地-甲', bytes(16), Kind.RECEIPT)
    mallory.link.send(receipt, channel.now)
    channel.run_until_idle()
    assert b.received[-1] == receipt


def test_the_signature_counts_against_the_lora_size_limit():
    from cloudyfami_portal import receipt as receipts

    link = LoRaLink('基地-甲', policy=LinkPolicy(max_message_bytes=200), signing_key=receipts.new_key())
    overhead = 1 + len(Envelope.new('基地-甲', '乙', b'').to_compact(limit=None))
    assert link.accepts(Envelope.new('基地-甲', '乙', b'x' * (200 - overhead - 64)))
    assert not link.accepts(Envelope.new('基地-甲', '乙', b'x' * (200 - overhead - 63)))
    assert link.accepts(Envelope.new('基地-甲', '乙', b'x' * (200 - overhead), Kind.RECEIPT))


def test_a_copy_claiming_another_number_of_segments_does_not_hold_up_the_real_one():
    """#110 review: a small frame that claims 255 segments, sent again and again, never completes; the
    real message under the same tag is put together on its own."""
    a, b, channel = pair()
    real = Envelope.new('基地-甲', '乙', '真的')
    tag = real.message_id[:6]
    for _ in range(3):
        b.link.receive(bytes([1]) + tag + bytes([0, 255]) + b'x' * 10, channel.now)
        a.link.send(real, channel.now)
        channel.run(40)
    assert b.received == [real]
