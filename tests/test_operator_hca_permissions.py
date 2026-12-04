"""The operator console reads and switches a household's HCA permissions by sealed messages to the HCA."""
import json
import threading
import time
from urllib import parse

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay, hca_permissions
from cloudyfami_portal.http_link import HttpLink
from cloudyfami_portal.operator_console import OperatorConsole
from cloudyfami_portal.transfer import Transfers


class FakeHca:
    """Answers permission requests the way the HCA side agreed to, with operators taken from its settings."""

    def __init__(self, client, operators=('營運台',), labelled=True, history_in_set=False):
        self.labelled, self.history_in_set = labelled, history_in_set
        self.fail_get = False
        self.client, self.operators = client, set(operators)
        self.items = {'share-summary': {'id': 'share-summary', 'title': '分享每日摘要給子女', 'data': 'event_summary',
                                        'recipient': '李家', 'enabled': True, 'set_by': None, 'set_at': None,
                                        'notified_at': None, 'note': None, 'decided_by': 'household_default'}}
        self.history, self.seen = [], []
        self.silent = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def state(self, history=None):
        body = {'type': hca_permissions.STATE, 'v': 1, 'household': '王家', 'default': True,
                'items': list(self.items.values()), 'updated_at': 1_800_000_000}
        if history:
            body['history'] = self.history[::-1][:history]  # newest first
        return body

    def _answer(self, envelope):
        request = json.loads(envelope.body)
        self.seen.append((envelope.sender, request))
        if request['type'] == hca_permissions.SET:
            if request['expires_at'] < time.time():
                return {'type': hca_permissions.ERROR, 'v': 1, 'code': 'expired', 'error': '這次修改已經過期'}
            if envelope.sender not in self.operators:
                return {'type': hca_permissions.ERROR, 'v': 1, 'code': 'not_operator',
                        'error': f'{envelope.sender} 不能改權限'}
            for change in request['changes']:
                if change['id'] not in self.items:
                    return {'type': hca_permissions.ERROR, 'v': 1, 'code': 'unknown_item',
                            'error': f'沒有 {change["id"]} 這一項'}
            by = envelope.sender + (f'／{request["by"]}' if 'by' in request else '')
            for change in request['changes']:
                entry = {**change, 'set_by': by, 'set_at': 1_800_000_100}
                self.items[change['id']].update(entry, decided_by='item')
                self.history.append(entry)
            return self.state(50 if self.history_in_set else None)
        if self.fail_get:
            return None
        return self.state(request.get('history'))

    def _run(self):
        while not self._stop.is_set():
            for envelope in self.client.receive(wait=0.5):
                answer = None if self.silent else self._answer(envelope)
                if answer is not None:
                    body = json.dumps(answer, ensure_ascii=False).encode()
                    label = hca_permissions.reply_label() if self.labelled else None
                    self.client.reply(envelope, envelope.sender, body, label=label)
                self.client.ack(envelope)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)


@pytest.fixture
def setup(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool')).start()
    accounts.url = link.url
    accounts.token('營運台', customer=None, service=True)
    accounts.token('hca-王家', customer='王家', hca=True)
    accounts.token('王一', customer='王家')
    hca = FakeHca(accounts.client('hca-王家'))
    console = OperatorConsole(db, port=0, client=accounts.client('營運台'))
    console.asker.timeout = 3.0
    threading.Thread(target=console.serve_forever, daemon=True).start()
    yield console, hca, accounts
    hca.stop()
    console.shutdown()
    link.stop()
    relay.close()
    accounts.close()


PATH = '/api/hca/' + parse.quote('hca-王家') + '/permissions'


def test_the_console_lists_hcas_and_reads_one_households_permissions(setup):
    console, hca, _ = setup
    status, listing = call(console, 'GET', '/api/hca')
    assert status == 200 and listing == {'hcas': [{'hca': 'hca-王家', 'household': '王家'}], 'asker': '營運台'}
    status, state = call(console, 'GET', PATH)
    assert status == 200 and state['household'] == '王家' and state['items'][0]['enabled'] is True
    assert hca.seen == [('營運台', {'type': hca_permissions.GET, 'v': 1, 'history': 50})]


def test_a_change_reaches_the_hca_which_records_who_and_answers_with_the_new_state(setup):
    console, hca, _ = setup
    change = {'id': 'share-summary', 'enabled': False, 'notified_at': 1_800_000_050, 'note': '家人電話告知'}
    status, state = call(console, 'POST', PATH, {'changes': [change], 'by': '王小明'})
    assert status == 200
    assert state['items'][0] | change == state['items'][0] and state['items'][0]['set_by'] == '營運台／王小明'
    sender, request = hca.seen[-2]
    assert sender == '營運台' and request.pop('expires_at') - time.time() > 50
    assert request == {'type': hca_permissions.SET, 'v': 1, 'changes': [change], 'by': '王小明'}
    assert state['history'][0] == {**change, 'set_by': '營運台／王小明', 'set_at': 1_800_000_100}
    assert state['items'][0]['decided_by'] == 'item' and state['default'] is True


def test_the_hcas_refusal_is_shown_in_its_own_words(setup):
    console, hca, _ = setup
    hca.operators = {'別人'}
    status, body = call(console, 'POST', PATH, {'changes': [{'id': 'share-summary', 'enabled': False}]})
    assert status == 409 and '營運台 不能改權限' in body['error']
    status, body = call(console, 'POST', PATH, {'changes': [{'id': 'share-summary', 'enabled': 'no'}]})
    assert status == 400 and '開還是關' in body['error']


def test_an_hca_that_does_not_answer_is_reported_after_the_wait(setup):
    console, hca, _ = setup
    hca.silent = True
    started = time.monotonic()
    status, body = call(console, 'GET', PATH)
    assert status == 504 and '沒有回應' in body['error'] and time.monotonic() - started < 10


def test_only_registered_hcas_are_asked(setup):
    console, hca, _ = setup
    assert call(console, 'GET', '/api/hca/' + parse.quote('王一') + '/permissions')[0] == 404
    assert hca.seen == []


def test_a_reply_from_someone_else_under_the_reply_id_is_not_taken(setup):
    console, hca, accounts = setup
    hca.silent = True
    sent = []
    original_send = console.asker.client.send

    def watch(recipient, body, *args, **kwargs):
        envelope = original_send(recipient, body, *args, **kwargs)
        sent.append(envelope)
        forged = json.dumps({'type': hca_permissions.STATE, 'v': 1, 'household': '假的', 'items': []}).encode()
        accounts.client('王一').reply(envelope, '營運台', forged)
        return envelope

    console.asker.client.send = watch
    status, _ = call(console, 'GET', PATH)
    assert status == 504 and sent


def test_without_a_client_of_its_own_the_page_says_so(tmp_path):
    console = OperatorConsole(tmp_path / 'portal.sqlite3', port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        assert call(console, 'GET', '/api/hca')[1]['asker'] is None
        status, body = call(console, 'GET', PATH)
        assert status == 409 and '--name 營運台' in body['error']
    finally:
        console.shutdown()


@pytest.mark.parametrize(('changes', 'message'), [
    ([], '沒有要改的項目'), ([{'id': 'a', 'enabled': True, 'extra': 1}], '只能有'),
    ([{'id': 'a', 'enabled': True}, {'id': 'a', 'enabled': False}], '兩次'),
    ([{'id': 'a', 'enabled': True, 'notified_at': -1}], '時間'), ([{'id': 'a', 'enabled': True, 'note': 'x' * 501}], '備註'),
])
def test_bad_changes_are_refused_before_anything_is_sent(changes, message):
    with pytest.raises(hca_permissions.PermissionsError, match=message):
        hca_permissions.set_body(changes)


def test_unreadable_replies_are_reported_as_such():
    for body in (b'not json', b'[]', json.dumps({'type': 'other'}).encode()):
        with pytest.raises(hca_permissions.PermissionsError) as refused:
            hca_permissions.read_reply(body)
        assert refused.value.code == 'bad_reply'


def test_an_unlabelled_reply_is_reported_as_unusable_not_as_silence(setup):
    console, hca, accounts = setup
    hca.labelled = False
    status, body = call(console, 'GET', PATH)
    assert status == 502 and '回覆不能用' in body['error'] and '標示' in body['error']
    accounts.registry.set_phase_one_open(True)
    console.asker.client.hca_recheck_seconds = 0
    assert call(console, 'GET', PATH)[0] == 200


def test_a_change_the_console_gave_up_on_tells_the_operator_to_check(setup):
    console, hca, _ = setup
    hca.silent = True
    status, body = call(console, 'POST', PATH, {'changes': [{'id': 'share-summary', 'enabled': False}]})
    assert status == 504 and '取回清單' in body['error'] and '失效' in body['error']


def test_an_expired_change_is_refused_by_the_hca(setup):
    console, hca, _ = setup
    body = hca_permissions.set_body([{'id': 'share-summary', 'enabled': False}], clock=lambda: time.time() - 120)
    with pytest.raises(hca_permissions.PermissionsError) as refused:
        hca_permissions.ask(console.asker.client, 'hca-王家', body, timeout=3.0)
    assert refused.value.code == 'expired' and hca.items['share-summary']['enabled'] is True


def test_a_change_applied_reads_as_applied_even_if_the_history_cannot_be_fetched(setup):
    console, hca, _ = setup
    hca.fail_get = True
    status, state = call(console, 'POST', PATH, {'changes': [{'id': 'share-summary', 'enabled': False}]})
    assert status == 200 and state['items'][0]['enabled'] is False and '切換紀錄暫時取不到' in state['history_note']
    hca.fail_get, hca.history_in_set = False, True
    status, state = call(console, 'POST', PATH, {'changes': [{'id': 'share-summary', 'enabled': True}]})
    assert status == 200 and len(state['history']) == 2 and hca.seen[-1][1]['type'] == hca_permissions.SET
