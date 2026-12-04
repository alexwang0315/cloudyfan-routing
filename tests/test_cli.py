import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from support import STATE_DIR, Accounts, clean_env, free_port, start_server

from cloudyfami_portal import DeliveryPolicy, Relay
from cloudyfami_portal.cli import SettingsError, build_parser, client_settings
from cloudyfami_portal.http_link import HttpLink, PortalClient
from cloudyfami_portal.identity import Registry
from cloudyfami_portal.keys import KeyStore


@pytest.fixture
def portal(tmp_path):
    port = free_port()
    server = start_server(tmp_path / 'portal.sqlite3', port, '--ack-timeout', '1')
    accounts = Accounts(tmp_path / 'portal.sqlite3', f'http://127.0.0.1:{port}')
    yield accounts
    server.kill()
    server.wait()
    accounts.close()


def cli(portal, name, *args, stdin=None, env=None, timeout=30):
    """Run a client command as `name`, with its token in the environment."""
    command = [sys.executable, '-B', '-m', 'cloudyfami_portal', *args[0].split(), '--url', portal.url,
               '--name', name, *args[1:]]
    env = {'CLOUDYFAMI_PORTAL_TOKEN': portal.token(name), **(env or {})}
    return subprocess.run(command, check=False, input=stdin, capture_output=True, text=True, timeout=timeout,
                          env=clean_env(**env))


def json_lines(output):
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def test_send_and_listen_complete_a_round_trip_with_a_receipt(portal):
    listener = subprocess.Popen(
        [sys.executable, '-B', '-m', 'cloudyfami_portal', 'listen', '--url', portal.url, '--name', '乙',
         '--count', '1', '--json', '--wait', '1'], stdout=subprocess.PIPE, text=True,
        env=clean_env(CLOUDYFAMI_PORTAL_TOKEN=portal.token('乙')))
    sent = cli(portal, '甲', 'send', '乙', '你好', '--wait-ack', '10', '--json')
    assert sent.returncode == 0, sent.stderr
    [receipt] = json_lines(sent.stdout)
    assert receipt['state'] == 'acked'
    output, _ = listener.communicate(timeout=10)
    assert listener.returncode == 0
    [received] = json_lines(output)
    assert received == {**received, 'id': receipt['id'], 'sender': '甲', 'kind': 'text', 'text': '你好'}


def test_a_label_sent_from_the_command_line_reaches_the_listener_and_its_handler(portal, tmp_path):
    portal.token('hca-王家', hca=True)
    sent = cli(portal, 'hca-王家', 'send', '乙', '晚上 9 點後沒有活動', '--category', 'event_summary',
               '--source', 'inferred', '--source-version', 'hca/0.3', '--wait-ack', '0')
    assert sent.returncode == 0, sent.stderr
    seen = tmp_path / 'seen.txt'
    listened = cli(portal, '乙', 'listen', '--count', '1', '--wait', '1',
                   '--exec', f'echo "$CLOUDYFAMI_CATEGORY $CLOUDYFAMI_SOURCE" > {seen}')
    assert listened.returncode == 0, listened.stderr
    assert '〈事件摘要｜HCA 推測 hca/0.3〉晚上 9 點後沒有活動' in listened.stdout
    assert seen.read_text().split() == ['event_summary', 'inferred']
    unlabelled = cli(portal, 'hca-王家', 'send', '乙', '沒有標示', '--source', 'sensed', '--wait-ack', '0')
    assert unlabelled.returncode != 0 and '--source needs --category' in unlabelled.stderr


def test_send_reads_the_text_from_stdin_when_none_is_given(portal):
    sent = cli(portal, '甲', 'send', '乙', '--wait-ack', '0', stdin='從標準輸入來的訊息')
    assert sent.returncode == 0, sent.stderr
    listened = cli(portal, '乙', 'listen', '--count', '1', '--json', '--wait', '1')
    assert json_lines(listened.stdout)[0]['text'] == '從標準輸入來的訊息'


def test_a_file_sent_from_the_command_line_is_saved_by_the_listener(portal, tmp_path):
    source = tmp_path / '錄製.bin'
    source.write_bytes(bytes(range(256)) * 20_000)
    sent = cli(portal, '甲', 'send-file', '乙', str(source), '--json')
    assert sent.returncode == 0, sent.stderr
    [record] = json_lines(sent.stdout)
    inbox = tmp_path / 'inbox'
    listened = cli(portal, '乙', 'listen', '--count', '1', '--json', '--wait', '1', '--save-dir', str(inbox))
    assert listened.returncode == 0, listened.stderr
    [received] = json_lines(listened.stdout)
    saved = inbox / '錄製.bin'
    assert received['file'] == str(saved) and received['kind'] == 'transfer'
    assert hashlib.sha256(saved.read_bytes()).hexdigest() == record['sha256'] == received['sha256']


def test_status_and_log_show_the_delivery_history(portal):
    sent = json_lines(cli(portal, '甲', 'send', '乙', '紀錄', '--wait-ack', '0', '--json').stdout)[0]
    cli(portal, '乙', 'listen', '--count', '1', '--wait', '1')
    status = cli(portal, '甲', 'status', sent['id'], '--json')
    assert [step['state'] for step in json_lines(status.stdout)[0]['history']] == ['queued', 'delivered', 'acked']
    log = cli(portal, '營運', 'log')
    assert log.returncode == 0
    assert f'{sent["id"][:8]} 甲→乙 text' in log.stdout and 'delivered→acked [http]' in log.stdout


def test_exec_handler_gets_the_body_and_a_failure_leaves_the_message_unacknowledged(portal, tmp_path):
    first = json_lines(cli(portal, '甲', 'send', '乙', '交給處理程式', '--wait-ack', '0', '--json').stdout)[0]
    failing = cli(portal, '乙', 'listen', '--exec', 'exit 3', '--timeout', '2', '--wait', '1')
    assert failing.returncode == 0 and 'handler failed' in failing.stderr
    status = json_lines(cli(portal, '甲', 'status', first['id'], '--json').stdout)[0]
    assert status['state'] == 'delivered'

    out = tmp_path / 'handled.txt'
    handled = cli(portal, '乙', 'listen', '--count', '1', '--wait', '1',
                  '--exec', f'printf "%s " "$CLOUDYFAMI_SENDER" > {out}; cat >> {out}')
    assert handled.returncode == 0, handled.stderr
    assert out.read_text(encoding='utf-8') == '甲 交給處理程式'
    assert json_lines(cli(portal, '甲', 'status', first['id'], '--json').stdout)[0]['state'] == 'acked'


def test_listen_timeout_ends_on_time_even_during_a_long_poll(portal):
    started = time.monotonic()
    result = cli(portal, '乙', 'listen', '--timeout', '1.5', '--wait', '20')
    assert result.returncode == 0 and time.monotonic() - started < 6


def test_missing_settings_are_explained(tmp_path):
    result = subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'send', '乙', 'hi'],
                            check=False, capture_output=True, text=True, env=clean_env(HOME=str(tmp_path)))
    assert result.returncode != 0 and 'CLOUDYFAMI_PORTAL_URL' in result.stderr


def test_settings_come_from_arguments_then_environment_then_config_file(tmp_path, monkeypatch):
    config = tmp_path / 'client.toml'
    config.write_text('url = "http://from-file:1"\nname = "file-name"\ntoken = "file-token"\n', encoding='utf-8')
    parser = build_parser()
    for key in ('CLOUDYFAMI_PORTAL_URL', 'CLOUDYFAMI_PORTAL_NAME', 'CLOUDYFAMI_PORTAL_CONFIG',
                'CLOUDYFAMI_PORTAL_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    assert client_settings(parser.parse_args(['log', '--config', str(config)])) == (
        'http://from-file:1', 'file-name', 'file-token')
    monkeypatch.setenv('CLOUDYFAMI_PORTAL_NAME', 'env-name')
    assert client_settings(parser.parse_args(['log', '--config', str(config)]))[1] == 'env-name'
    args = parser.parse_args(['log', '--config', str(config), '--name', 'arg-name', '--url', 'http://arg:2'])
    assert client_settings(args)[:2] == ('http://arg:2', 'arg-name')
    config.write_text('not toml', encoding='utf-8')
    with pytest.raises(SettingsError):
        client_settings(parser.parse_args(['log', '--config', str(config)]))


def test_listener_survives_the_portal_going_away_without_missing_or_repeating(tmp_path):
    relay = Relay(tmp_path / 'portal.sqlite3', policy=DeliveryPolicy(ack_timeout=0.5))
    port = free_port()
    accounts = Accounts(tmp_path / 'portal.sqlite3', f'http://127.0.0.1:{port}')
    link = HttpLink(relay, port=port, registry=accounts.registry).start()
    alice = accounts.client('甲')
    bob = accounts.client('乙', retry_delays=())
    seen, stop, lost_receipt = [], threading.Event(), threading.Event()

    def handle(envelope):
        seen.append(envelope.body.decode('utf-8'))
        if envelope.body == b'3':
            link.stop()
            lost_receipt.set()

    listener = threading.Thread(target=bob.listen, args=(handle,),
                                kwargs={'stop': stop, 'wait': 0.5, 'backoff': (0.1,)})
    listener.start()
    try:
        for n in (1, 2, 3):
            alice.send('乙', str(n))
        assert lost_receipt.wait(10)
        time.sleep(0.5)
        link = HttpLink(relay, port=port, registry=accounts.registry).start()
        for n in (4, 5, 6):
            alice.send('乙', str(n))
        deadline = time.monotonic() + 10
        while len(seen) < 6 and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(1.5)
        assert seen == ['1', '2', '3', '4', '5', '6']
        assert sum(item['to'] == 'acked' for item in accounts.client('營運').transmissions()) == 6
    finally:
        stop.set()
        listener.join(timeout=5)
        link.stop()
        relay.close()
        accounts.close()


def test_reply_to_keeps_only_the_first_reply_to_a_message(portal):
    original = json_lines(cli(portal, '甲', 'send', '乙', 'PING', '--wait-ack', '0', '--json').stdout)[0]
    first = cli(portal, '乙', 'send', '甲', 'PONG 第一次', '--reply-to', original['id'], '--wait-ack', '0', '--json')
    again = cli(portal, '乙', 'send', '甲', 'PONG 重跑', '--reply-to', original['id'], '--wait-ack', '0', '--json')
    assert first.returncode == 0 and again.returncode == 0, again.stderr
    assert json_lines(first.stdout)[0]['id'] == json_lines(again.stdout)[0]['id']
    received = json_lines(cli(portal, '甲', 'listen', '--timeout', '2', '--json', '--wait', '1').stdout)
    assert [item['text'] for item in received] == ['PONG 第一次']


def test_contacts_lists_adds_and_removes_in_plain_words(portal):
    portal.token('李一', customer='李家')
    portal.token('mrc', customer=None, service=True)
    portal.registry.consent('李一', '甲')
    listed = cli(portal, '甲', 'contacts list')
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout.splitlines() == [
        '甲 屬於 測試戶。', '可以互傳：mrc（平台服務）、丙（同一戶）、乙（同一戶）',
        '對方已同意、等你同意：李一（contacts add 對方 就能互傳）']
    added = cli(portal, '甲', 'contacts add', '李一')
    assert added.returncode == 0 and added.stdout.strip() == '已同意和 李一 互傳。現在：雙方都同意了，可以互傳'
    assert json_lines(cli(portal, '甲', 'contacts list', '--json').stdout)[0]['contacts'][0] == {
        'name': 'mrc', 'reason': 'service'}
    assert {'name': '李一', 'reason': 'mutual'} in json_lines(
        cli(portal, '甲', 'contacts list', '--json').stdout)[0]['contacts']
    removed = cli(portal, '甲', 'contacts remove', '李一')
    assert removed.returncode == 0 and '對方已同意，你也同意後就能互傳' in removed.stdout
    assert cli(portal, '甲', 'contacts add').returncode != 0
    assert cli(portal, '甲', 'contacts add', 'nobody').returncode == 2


def admin(db, *args):
    return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'admin', *args, '--db', str(db)],
                          check=False, capture_output=True, text=True, timeout=30, env=clean_env())


def test_admin_registers_rotates_and_disables_clients_of_a_running_portal(tmp_path):
    db, port = tmp_path / 'portal.sqlite3', free_port()
    added = admin(db, 'add', '甲', '--role', 'client', '--customer', '王家')
    assert added.returncode == 0 and '只顯示這一次' in added.stderr
    token_file = tmp_path / 'token'
    token_file.write_text(added.stdout)
    receiver = admin(db, 'add', '乙', '--role', 'client', '--customer', '王家').stdout.strip()
    homed = admin(db, 'add', 'alice', '--role', 'client', '--home', '甲基地')
    assert homed.returncode == 0 and homed.stdout == ''
    assert admin(db, 'add', '甲', '--role', 'client').returncode == 2
    listed = admin(db, 'list')
    assert listed.stdout.splitlines() == ['alice client 住在 甲基地 還沒分戶', '乙 client 屬於 王家', '甲 client 屬於 王家']
    assert 'admin set NAME --customer' in listed.stderr
    assert added.stdout.strip() not in listed.stdout + listed.stderr

    server = start_server(db, port)
    url = f'http://127.0.0.1:{port}'

    def send(text, token_file):
        return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'send', '乙', text, '--url', url,
                               '--name', '甲', '--token-file', str(token_file), '--wait-ack', '0', '--json'],
                              check=False, capture_output=True, text=True, timeout=30, env=clean_env())

    try:
        initialized = subprocess.run(
            [sys.executable, '-B', '-m', 'cloudyfami_portal', 'keys', 'init', '--url', url, '--name', '乙'],
            check=False, capture_output=True, text=True, timeout=30, env=clean_env(CLOUDYFAMI_PORTAL_TOKEN=receiver))
        assert initialized.returncode == 0 and '指紋' in initialized.stdout, initialized.stderr
        first = send('第一次', token_file)
        assert first.returncode == 0, first.stderr
        rotated = admin(db, 'rotate', '甲')
        assert send('舊憑證', token_file).returncode == 2
        token_file.write_text(rotated.stdout)
        assert send('新憑證', token_file).returncode == 0
        admin(db, 'disable', '甲')
        refused = send('停用中', token_file)
        assert refused.returncode == 2 and 'unauthorized' in refused.stderr
        admin(db, 'enable', '甲')
        assert send('恢復', token_file).returncode == 0
        texts = [envelope.body.decode() for envelope in
                 PortalClient(url, '乙', token=receiver, keys=KeyStore(STATE_DIR, '乙')).receive(limit=10)]
        assert texts == ['第一次', '新憑證', '恢復']
    finally:
        server.kill()
        server.wait()


def test_admin_sets_households_and_flags_and_lists_consents(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    assert admin(db, 'add', 'mrc', '--role', 'client', '--service').returncode == 0
    assert admin(db, 'add', 'openclaw', '--role', 'client', '--customer', '王家', '--external').returncode == 0
    admin(db, 'add', '甲', '--role', 'client')
    admin(db, 'add', '乙', '--role', 'client', '--customer', '李家')
    for refused in (('add', 'x', '--role', 'client', '--service', '--external'),
                    ('add', '甲基地', '--role', 'base', '--service'),
                    ('add', 'y', '--role', 'client', '--customer', 'a/b'),
                    ('set', 'mrc', '--external'), ('set', 'nobody', '--customer', '王家')):
        assert admin(db, *refused).returncode == 2, refused
    assert admin(db, 'add', 'hca-王家', '--role', 'client', '--customer', '王家', '--hca').returncode == 0
    assert admin(db, *('set', 'hca-王家', '--service')).returncode == 2
    changed = admin(db, 'set', '甲', '--customer', '王家')
    assert changed.returncode == 0 and '甲 client 屬於 王家' in changed.stderr
    assert admin(db, 'set', 'openclaw', '--no-external').returncode == 0
    listed = admin(db, 'list')
    assert listed.stdout.splitlines() == ['hca-王家 client 屬於 王家 HCA', 'mrc client 平台服務',
                                          'openclaw client 屬於 王家', '乙 client 屬於 李家', '甲 client 屬於 王家']
    assert listed.stderr == ''

    registry = Registry(db)
    registry.consent('甲', '乙')
    registry.consent('乙', '甲')
    registry.consent('openclaw', '乙')
    registry.close()
    assert admin(db, 'consents').stdout.splitlines() == [
        'openclaw 同意 乙', '乙 同意 甲（雙方都同意）', '甲 同意 乙（雙方都同意）']


def test_serve_warns_when_no_one_is_registered(tmp_path):
    server = subprocess.Popen(
        [sys.executable, '-B', '-m', 'cloudyfami_portal', 'serve', '--db', str(tmp_path / 'empty.sqlite3'),
         '--port', str(free_port())], env=clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        assert 'no one is registered' in server.stderr.readline()
    finally:
        server.kill()
        server.wait()


def test_keys_from_the_command_line_show_pin_rotate_and_trust(portal, tmp_path):
    here = ('--state-dir', str(tmp_path))
    made = json_lines(cli(portal, '甲', 'keys init', '--json', *here).stdout)[0]
    [shown] = json_lines(cli(portal, '甲', 'keys show', '--json', *here).stdout)
    assert shown['fingerprint'] == made['fingerprint'] and len(shown['endorse_fingerprint']) == 39
    assert cli(portal, '乙', 'keys init', *here).returncode == 0
    assert cli(portal, '甲', 'send', '乙', '你好', '--wait-ack', '0', *here).returncode == 0
    assert cli(portal, '乙', 'listen', '--count', '1', '--wait', '1', *here).returncode == 0
    assert json_lines(cli(portal, '乙', 'keys peers', '--json', *here).stdout) == [
        {'peers': {'甲': made['fingerprint']}}]

    rotated = json_lines(cli(portal, '甲', 'keys rotate', '--json', *here).stdout)[0]
    assert rotated['fingerprint'] != made['fingerprint']
    # 甲 vouched for the new key with its own signing key, so 乙 takes it (ADR 0045).
    assert cli(portal, '乙', 'send', '甲', '自己背書過', '--wait-ack', '0', *here).returncode == 0

    # A key changed with nobody vouching for it still needs the fingerprint compared.
    from cloudyfami_portal.keys import KeyStore
    keys = KeyStore(tmp_path, '甲')
    keys.rotate()
    portal.registry.keys.put('甲', keys.public_key)
    rotated = {'fingerprint': keys.fingerprint}
    refused = cli(portal, '乙', 'send', '甲', '金鑰換了嗎', '--wait-ack', '0', *here)
    assert refused.returncode == 2 and 'keys trust 甲' in refused.stderr
    assert cli(portal, '乙', 'keys trust', '甲', *here).returncode == 2
    wrong = cli(portal, '乙', 'keys trust', '甲', made['fingerprint'], *here)
    assert wrong.returncode == 2 and rotated['fingerprint'] in wrong.stderr
    assert cli(portal, '乙', 'send', '甲', '還沒核對', '--wait-ack', '0', *here).returncode == 2
    trusted = cli(portal, '乙', 'keys trust', '甲', rotated['fingerprint'], *here)
    assert trusted.returncode == 0 and '取代' in trusted.stdout, trusted.stderr
    assert cli(portal, '乙', 'send', '甲', '核對過了', '--wait-ack', '0', *here).returncode == 0


def test_demo_completes_a_round_trip():
    demo = subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'demo'], check=False, capture_output=True,
                          text=True, timeout=60, env=clean_env())
    assert demo.returncode == 0, demo.stderr
    assert '乙 核對雜湊值：一致' in demo.stdout and demo.stdout.count('查到回條：acked') == 2


def test_the_owner_records_members_and_grants_and_reads_the_audit_from_the_command_line(tmp_path):
    db = str(tmp_path / 'gate.sqlite3')

    def home(*args):
        return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', 'home', *args, '--db', db],
                              check=False, capture_output=True, text=True, timeout=30, env=clean_env())

    assert home('member', '王一').returncode == 0
    assert home('member', '王奶奶', '--cannot-consent').returncode == 0
    assert home('members').stdout.splitlines() == ['王一', '王奶奶 不能自己同意']
    refused = home('grant', 'hca-李家', '--category', 'event_summary', '--purpose', '家人關心', '--days', '30',
                   '--consent', '王一', '--subject', '王一', '--subject', '王奶奶')
    assert refused.returncode == 2 and '代為同意的規則還沒訂' in refused.stderr
    made = home('grant', 'hca-李家', '--category', 'event_summary', '--purpose', '家人關心', '--days', '30',
                '--consent', '王一')
    assert made.returncode == 0, made.stderr
    grant = json.loads(made.stdout)
    assert grant['subjects'] == ['王一'] and grant['revoked_at'] is None
    assert json.loads(home('revoke', str(grant['id'])).stdout)['recall'] == 'pending'
    assert [json.loads(line)['event'] for line in home('audit').stdout.splitlines()] == [
        'member', 'member', 'granted', 'revoked']
    endless = home('grant', 'hca-李家', '--category', 'event_summary', '--purpose', '家人關心', '--days', 'inf',
                   '--consent', '王一')
    assert endless.returncode == 2 and '3650 days' in endless.stderr
    sqlite3.connect(tmp_path / 'draft.sqlite3').execute('CREATE TABLE grants (id INTEGER)').connection.close()
    db = str(tmp_path / 'draft.sqlite3')
    draft = home('grants')
    assert draft.returncode == 2 and '舊版' in draft.stderr and 'Traceback' not in draft.stderr
