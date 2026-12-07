"""Pages of one person taking from one inbox (2026-12-07): a hand-out that went out on a connection already gone
does not use up the message's attempts, and the access log tells the pages apart."""
import json
from urllib import parse

from support import Accounts

from cloudyfami_portal import DeliveryPolicy, Envelope, Relay
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.http_link import AccessLog, HttpLink


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_a_message_handed_to_a_page_that_was_gone_keeps_its_attempts(tmp_path):
    clock = Clock()
    relay = Relay(tmp_path / 'portal.sqlite3', clock=clock, policy=DeliveryPolicy(ack_timeout=60, max_attempts=2, ttl=3600))
    try:
        sent = Envelope.new('甲', '乙', b'sealed', Kind.TEXT)
        relay.submit(sent, 'test')
        # Handed out three times to polls whose page had gone: more than the two attempts allowed.
        for _ in range(3):
            assert [item.message_id for item in relay.claim('乙', 'test')] == [sent.message_id]
            relay.release('乙', [sent.message_id])
        assert relay.status(sent.message_id)['attempts'] == 0
        # Due again at once, and still there for the page that reads it.
        assert [item.message_id for item in relay.claim('乙', 'test')] == [sent.message_id]
        relay.ack('乙', sent.message_id, 'test')
        assert relay.status(sent.message_id)['state'] == 'acked'
    finally:
        relay.close()


def test_the_access_log_names_the_page_and_a_poll_for_one_answer(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts, log = Relay(db), Accounts(db), AccessLog(tmp_path / 'access.log')
    link = HttpLink(relay, registry=accounts.registry, access_log=log).start()
    accounts.url = link.url
    inbox = parse.quote('乙')
    try:
        reader = accounts.client('乙')
        reader._call('GET', f'/v1/inbox/{inbox}?wait=0&limit=10&page=0a1b2c3d')
        reader._call('GET', f'/v1/inbox/{inbox}?wait=0&only={"ab" * 16}&page=0a1b2c3d')
        reader._call('GET', f'/v1/inbox/{inbox}?wait=0&page=<script>')
    finally:
        link.stop()
        log.close()
        relay.close()
        accounts.close()
    polls = [json.loads(line) for line in (tmp_path / 'access.log').read_text(encoding='utf-8').splitlines()
             if '/v1/inbox/' in line]
    assert [(item.get('page'), item.get('only')) for item in polls] == [('0a1b2c3d', None), ('0a1b2c3d', True), (None, None)]
