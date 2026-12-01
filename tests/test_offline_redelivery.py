import signal
import time

import pytest
from support import Accounts, free_port, start_server

from cloudyfami_portal import Connectivity, DeliveryPolicy, Envelope, Mode, Relay
from cloudyfami_portal.http_link import HttpLink, PortalClient, PortalUnreachable


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def relay(tmp_path, clock):
    relay = Relay(tmp_path / 'portal.sqlite3', clock=clock,
                  policy=DeliveryPolicy(ack_timeout=30, max_attempts=3, ttl=3600))
    yield relay
    relay.close()


@pytest.fixture
def portal(relay, tmp_path):
    accounts = Accounts(tmp_path / 'portal.sqlite3')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    yield accounts
    link.stop()
    accounts.close()


def test_messages_sent_while_the_recipient_is_offline_arrive_in_order_once_it_returns(portal):
    alice = portal.client('甲')
    sent = [alice.send('乙', f'第 {n} 則') for n in range(10)]
    bob = portal.client('乙')
    received = []
    while batch := bob.receive(limit=4):
        for envelope in batch:
            bob.ack(envelope)
        received.extend(batch)
    assert [envelope.id for envelope in received] == [envelope.id for envelope in sent]


def test_a_message_resent_three_times_reaches_the_recipient_once(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    sent = Envelope.new('甲', '乙', '重送三次')
    sealed = alice.seal(sent)
    for _ in range(4):
        alice.resend(sealed)
    assert bob.receive() == [sent]
    assert bob.receive() == []


def test_sender_retries_while_the_portal_is_down_without_creating_a_second_message(tmp_path):
    port = free_port()
    relay, accounts = Relay(tmp_path / 'portal.sqlite3'), Accounts(tmp_path / 'portal.sqlite3')
    accounts.url = f'http://127.0.0.1:{port}'
    started = []

    def portal_comes_back(_delay):
        if not started:
            started.append(HttpLink(relay, port=port, registry=accounts.registry).start())

    alice = accounts.client('甲', retry_delays=(0, 0), sleep=portal_comes_back)
    sent = alice.send('乙', '平台剛恢復')
    try:
        assert accounts.client('乙').receive() == [sent]
        assert [item['to'] for item in accounts.client('營運').transmissions()] == ['queued', 'delivered']
    finally:
        started[0].stop()
        relay.close()
        accounts.close()


def test_an_unacknowledged_message_is_handed_out_again_after_the_ack_timeout(relay, clock):
    sent = Envelope.new('甲', '乙', '沒回條')
    relay.submit(sent, 'test')
    assert relay.claim('乙', 'test') == [sent]
    clock.now += 29
    assert relay.claim('乙', 'test') == []
    clock.now += 2
    assert relay.claim('乙', 'test') == [sent]
    relay.ack('乙', sent.message_id, 'test')
    record = relay.status(sent.message_id)
    assert record['state'] == 'acked' and record['attempts'] == 2


def test_a_message_that_is_never_acknowledged_fails_after_the_last_attempt(relay, clock):
    sent = Envelope.new('甲', '乙', '一直沒回條')
    relay.submit(sent, 'test')
    for _ in range(3):
        assert relay.claim('乙', 'test') == [sent]
        clock.now += 31
    assert relay.claim('乙', 'test') == []
    record = relay.status(sent.message_id)
    assert record['state'] == 'failed' and record['attempts'] == 3
    assert record['history'][-1]['link'] == 'relay'


def test_an_expired_message_is_not_delivered_but_stays_in_the_log(relay, clock):
    sent = Envelope.new('甲', '乙', '太久沒人領')
    relay.submit(sent, 'test')
    clock.now += 3600
    assert relay.claim('乙', 'test') == []
    assert relay.status(sent.message_id)['state'] == 'expired'
    assert [(item['from'], item['to']) for item in relay.transmissions()] == [
        (None, 'queued'), ('queued', 'expired')]


def test_a_lost_acknowledgement_does_not_show_the_recipient_a_duplicate(portal, relay, clock):
    alice, bob = portal.client('甲'), portal.client('乙')
    sent = alice.send('乙', '回條在路上掉了')
    [received] = bob.receive()
    bob.acked.add(received.id)
    clock.now += 31
    assert bob.receive() == []
    assert relay.status(sent.message_id)['state'] == 'acked'


def test_connectivity_needs_three_failures_to_go_offline_and_two_successes_to_come_back():
    state = Connectivity(mode=Mode.ONLINE)
    for probe_ok, expected in [(False, Mode.ONLINE), (False, Mode.ONLINE), (True, Mode.ONLINE),
                               (False, Mode.ONLINE), (False, Mode.ONLINE), (False, Mode.OFFLINE),
                               (True, Mode.OFFLINE), (False, Mode.OFFLINE), (True, Mode.OFFLINE),
                               (True, Mode.ONLINE)]:
        state = state.observe(probe_ok)
        assert state.mode is expected


def test_client_reports_offline_only_after_three_failed_calls():
    client = PortalClient(f'http://127.0.0.1:{free_port()}', '甲', token='x', timeout=1, retry_delays=())
    for attempt in range(3):
        assert client.online
        with pytest.raises(PortalUnreachable):
            client.receive()
    assert not client.online


def test_killing_the_relay_mid_delivery_loses_nothing_and_shows_nothing_twice(tmp_path):
    db, port = tmp_path / 'portal.sqlite3', free_port()
    url = f'http://127.0.0.1:{port}'
    server = start_server(db, port, '--ack-timeout', '0.5')
    accounts = Accounts(db, url)
    try:
        alice = accounts.client('甲')
        sent = [alice.send('乙', f'第 {n} 則') for n in range(10)]
        bob = accounts.client('乙', retry_delays=())
        first = bob.receive(limit=5)
        for envelope in first[:3]:
            bob.ack(envelope)
        server.send_signal(signal.SIGKILL)
        server.wait()
        for envelope in first[3:]:
            with pytest.raises(PortalUnreachable):
                bob.ack(envelope)

        server = start_server(db, port, '--ack-timeout', '0.5')
        shown = list(first)
        deadline = time.monotonic() + 10
        while len(shown) < 10 and time.monotonic() < deadline:
            for envelope in bob.receive(wait=1):
                bob.ack(envelope)
                shown.append(envelope)
        assert [envelope.id for envelope in shown] == [envelope.id for envelope in sent]
        time.sleep(0.6)
        assert bob.receive(wait=1) == []
        for envelope in sent:
            assert alice.status(envelope.id, until=None)['state'] == 'acked'
    finally:
        server.kill()
        server.wait()
        accounts.close()


def test_a_handler_that_replies_then_fails_does_not_reply_twice_when_rerun(portal, relay, clock):
    alice, bob = portal.client('甲'), portal.client('乙')
    alice.send('乙', 'PING')
    runs = []

    def handler_that_fails_after_replying(envelope):
        runs.append(envelope.id)
        bob.reply(envelope, '甲', f'PONG run {len(runs)}')
        if len(runs) == 1:
            raise RuntimeError('network dropped after the reply went out')

    import threading
    stop = threading.Event()

    def listen_once():
        bob.listen(handler_that_fails_after_replying, stop=stop, wait=0, backoff=(0.05,))

    worker = threading.Thread(target=listen_once)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not runs and time.monotonic() < deadline:
            time.sleep(0.02)
        clock.now += 31
        while len(runs) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        stop.set()
        worker.join(timeout=5)
    assert len(runs) == 2 and runs[0] == runs[1]
    replies = alice.receive()
    assert [reply.body for reply in replies] == [b'PONG run 1']
