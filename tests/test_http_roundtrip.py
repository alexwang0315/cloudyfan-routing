import threading

import pytest
from support import Accounts

from cloudyfami_portal import Kind, Relay, State
from cloudyfami_portal.http_link import AccessLog, HttpLink, PortalClient, PortalError
from cloudyfami_portal.sealing import OVERHEAD


@pytest.fixture
def portal(tmp_path):
    relay, accounts = Relay(tmp_path / 'portal.sqlite3'), Accounts(tmp_path / 'portal.sqlite3')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def test_two_clients_complete_a_round_trip_with_receipts(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    sent = alice.send('乙', '你好')
    [received] = bob.receive(wait=2)
    assert received == sent and received.sha256 == sent.sha256
    bob.ack(received)
    assert alice.status(sent.id, until=State.ACKED, wait=2)['state'] == 'acked'

    reply = bob.send('甲', '收到了')
    [answer] = alice.receive(wait=2)
    assert answer.body.decode('utf-8') == '收到了'
    alice.ack(answer)
    assert bob.status(reply.id, until=State.ACKED, wait=2)['state'] == 'acked'


def test_a_waiting_recipient_gets_the_message_as_soon_as_it_is_sent(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    inbox = []
    listener = threading.Thread(target=lambda: inbox.extend(bob.receive(wait=5)))
    listener.start()
    sent = alice.send('乙', '長輪詢')
    listener.join(timeout=5)
    assert inbox == [sent]


def test_binary_content_arrives_unchanged(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    payload = bytes(range(256)) * 64
    sent = alice.send('乙', payload, Kind.FILE)
    [received] = bob.receive(wait=2)
    assert received.body == payload and received.sha256 == sent.sha256


def test_transmission_log_records_who_what_and_each_state(portal):
    alice, bob = portal.client('甲'), portal.client('乙')
    sent = alice.send('乙', '紀錄')
    bob.ack(bob.receive(wait=2)[0])
    log = [item for item in portal.client('營運').transmissions() if item['id'] == sent.id]
    assert [item['to'] for item in log] == ['queued', 'delivered', 'acked']
    assert {(item['sender'], item['recipient'], item['size'], item['link']) for item in log} == {
        ('甲', '乙', 1 + sent.size + OVERHEAD, 'http')}


def test_malformed_and_unknown_requests_are_reported_not_swallowed(portal):
    client = portal.client('甲')
    with pytest.raises(PortalError, match='404'):
        client.status('00' * 16)
    with pytest.raises(PortalError, match='400'):
        client.status('not-hex')
    with pytest.raises(PortalError, match='400'):
        client._call('POST', '/v1/messages', {'id': 'broken'})


def test_unreachable_portal_is_an_explicit_error():
    with pytest.raises(PortalError, match='cannot reach'):
        PortalClient('http://127.0.0.1:1', '甲', token='x', timeout=1, retry_delays=()).receive()


def test_access_log_records_the_caller_address_behind_a_tunnel(tmp_path):
    import json
    from urllib import request

    relay, accounts = Relay(tmp_path / 'portal.sqlite3'), Accounts(tmp_path / 'portal.sqlite3')
    log_path = tmp_path / 'access.log'
    log = AccessLog(log_path)
    link = HttpLink(relay, registry=accounts.registry, access_log=log).start()
    try:
        request.urlopen(request.Request(link.url + '/health', headers={'CF-Connecting-IP': '203.0.113.7'}))
        accounts.client('乙', url=link.url).receive()
    finally:
        link.stop()
        relay.close()
        log.close()
        accounts.close()
    rows = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()]
    assert [(row['ip'], row['method'], row['path'], row['status'], row['principal']) for row in rows] == [
        ('203.0.113.7', 'GET', '/health', 200, None), ('127.0.0.1', 'PUT', '/v1/keys/乙', 200, '乙'),
        ('127.0.0.1', 'GET', '/v1/inbox/乙', 200, '乙')]


def test_requests_sharing_one_connection_do_not_leak_into_each_other(portal):
    import http.client
    import json
    from urllib import parse

    alice, bob = portal.client('甲'), portal.client('乙')
    sent = alice.send('乙', '同一條連線')
    [received] = bob.receive()
    connection = http.client.HTTPConnection(parse.urlsplit(portal.url).netloc, timeout=5)
    try:
        inbox = parse.quote('乙')
        connection.request('POST', f'/v1/inbox/{inbox}/{received.id}/ack', body=b'{}',
                           headers={'Content-Type': 'application/json',
                                    'Authorization': f'Bearer {portal.token("乙")}'})
        assert connection.getresponse().read() and True
        connection.request('GET', f'/v1/messages/{sent.id}',
                           headers={'Authorization': f'Bearer {portal.token("甲")}'})
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())['state'] == 'acked'
    finally:
        connection.close()


def test_the_web_console_is_served_at_the_root(portal):
    from urllib import request

    for path in ('/', '/console'):
        with request.urlopen(portal.url + path) as response:
            assert response.headers['Content-Type'] == 'text/html; charset=utf-8'
            page = response.read().decode('utf-8')
        assert '<title>Cloudyfami 平台主控台</title>' in page and "fetch(PLATFORM + url, options)" in page
    with request.urlopen(portal.url + '/home') as response:
        page = response.read().decode('utf-8')
    assert '<title>Cloudyfami</title>' in page and "fetch(PLATFORM + url, options)" in page


def test_the_household_page_asks_for_nothing_an_operator_alone_may_read():
    """A household member's token is refused there (403), and the page would ask every few seconds."""
    from cloudyfami_portal.http_link import HOME
    page = HOME.read_text(encoding='utf-8')
    for operator_only in ('/v1/clients', '/v1/transmissions', '/v1/directory', "'/v1/keys'"):
        assert operator_only not in page


def test_the_household_page_speaks_without_the_platform_s_words():
    import re
    from cloudyfami_portal.http_link import HOME
    page = HOME.read_text(encoding='utf-8')
    visible = re.sub(r'<script>.*</script>|<style>.*</style>', '', page, flags=re.S)
    script = re.search(r'<script>(.*)</script>', page, re.S).group(1)
    strings = re.findall(r"'([^'\n]*[\u4e00-\u9fff][^'\n]*)'|`([^`\n]*[\u4e00-\u9fff][^`\n]*)`", script)
    words = visible + ''.join(a + b for a, b in strings)
    for jargon in ('憑證', '金鑰', '指紋', '回條', '客戶端', 'MRC', 'Scout', '密文', '雜湊'):
        assert jargon not in words, jargon


def test_the_household_page_offers_no_compute_worker_to_write_to():
    """A plain message to scout-compute was acknowledged and dropped without a word (2026-12-02)."""
    from cloudyfami_portal.http_link import HOME
    page = HOME.read_text(encoding='utf-8')
    assert "item.reason !== 'service' && !item.name.endsWith('-compute')" in page


def test_the_household_page_asks_its_hca_never_the_compute_service():
    """2026-12-04: HCA asks MRC with the household's context and tools; a phone asking MRC has neither."""
    from cloudyfami_portal.http_link import HOME
    page = HOME.read_text(encoding='utf-8')
    assert 'cloudyfami.compute.request' not in page
    assert "type: 'cloudyfami.hca.request'" in page


def test_a_message_handed_to_a_connection_already_gone_is_due_again_at_once(portal):
    """12-04: after mrc restarted, its old process's long poll was still open; the first question was handed
    to it, marked delivered, and only came back after the 60 s ack timeout."""
    import socket
    import time
    from urllib import parse

    alice, bob = portal.client('甲'), portal.client('乙')
    bob.receive(wait=0)  # publishes bob's key
    host, port = parse.urlsplit(portal.url).netloc.split(':')
    old = socket.create_connection((host, int(port)))
    old.sendall(f'GET /v1/inbox/{parse.quote("乙")}?wait=5 HTTP/1.1\r\nHost: {host}\r\n'
                f'Authorization: Bearer {portal.token("乙")}\r\n\r\n'.encode())
    time.sleep(0.3)  # the platform is now waiting on that poll
    old.close()      # the old process is gone
    sent = alice.send('乙', '重開後第一題')
    time.sleep(1.0)  # the platform hands it out on the poll that is still waiting
    started = time.monotonic()
    received = bob.receive(wait=3)
    assert received == [sent] and time.monotonic() - started < 2
    # The hand-out on the dead connection reached no one, so it does not use up one of the message's attempts
    # (2026-12-07: pages cutting their polls used three of five on one answer); its time to live still ends it.
    assert alice.status(sent.id)['attempts'] == 1
