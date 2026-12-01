from support import Accounts
from test_cli import cli, json_lines, portal  # noqa: F401  (portal is a fixture)
from test_offline_redelivery import Clock

from cloudyfami_portal import DeliveryPolicy, Envelope, Relay
from cloudyfami_portal.acked import AckedIds
from cloudyfami_portal.http_link import HttpLink


def ids(count):
    return [Envelope.new('甲', '乙', str(n)).id for n in range(count)]


def test_acknowledged_ids_survive_a_restart(tmp_path):
    path = tmp_path / 'state' / 'acked.txt'
    first, second = ids(2)
    remembered = AckedIds(path)
    remembered.add(first)
    remembered.add(second)
    remembered.add(first)
    reloaded = AckedIds(path)
    assert first in reloaded and second in reloaded and len(reloaded) == 2
    assert path.read_text().splitlines() == [first, second]


def test_the_file_is_compacted_to_the_newest_ids(tmp_path):
    path = tmp_path / 'acked.txt'
    remembered = AckedIds(path, limit=3)
    every = ids(7)
    for message_id in every:
        remembered.add(message_id)
    assert path.read_text().splitlines() == every[4:]
    reloaded = AckedIds(path, limit=3)
    assert [message_id in reloaded for message_id in every] == [False] * 4 + [True] * 3


def test_a_line_cut_short_by_a_crash_is_skipped(tmp_path):
    path = tmp_path / 'acked.txt'
    whole, cut = ids(2)
    path.write_text(f'{whole}\n{cut[:10]}')
    reloaded = AckedIds(path)
    assert whole in reloaded and cut not in reloaded and len(reloaded) == 1
    reloaded.add(cut)
    assert cut in AckedIds(path)


def test_a_restarted_client_does_not_see_a_message_it_acknowledged_before_the_receipt_was_lost(tmp_path):
    clock = Clock()
    relay = Relay(tmp_path / 'portal.sqlite3', clock=clock, policy=DeliveryPolicy(ack_timeout=30))
    accounts = Accounts(tmp_path / 'portal.sqlite3')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    try:
        acked_file = tmp_path / 'acked-乙.txt'
        sent = accounts.client('甲').send('乙', '收件端重開前已處理')
        bob = accounts.client('乙', acked_file=acked_file)
        [received] = bob.receive()
        bob.acked.add(received.id)  # handled and remembered, then the client stopped before the receipt left
        clock.now += 31
        restarted = accounts.client('乙', acked_file=acked_file)
        assert restarted.receive() == []
        assert relay.status(sent.message_id)['state'] == 'acked'
    finally:
        link.stop()
        relay.close()
        accounts.close()


def test_listen_keeps_acknowledged_ids_in_the_state_folder(portal, tmp_path):  # noqa: F811
    here = ('--state-dir', str(tmp_path))
    assert cli(portal, '乙', 'keys init', *here).returncode == 0
    sent = json_lines(cli(portal, '甲', 'send', '乙', '記下來', '--wait-ack', '0', '--json', *here).stdout)[0]
    listened = cli(portal, '乙', 'listen', '--count', '1', '--wait', '1', *here)
    assert listened.returncode == 0, listened.stderr
    assert (tmp_path / 'acked-%E4%B9%99.txt').read_text().split() == [sent['id']]
