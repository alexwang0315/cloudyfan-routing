import dataclasses
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, request

import pytest
from support import Accounts
from test_cli import cli, portal  # noqa: F401  (portal is a fixture)

from cloudyfami_portal import DeliveryPolicy, Envelope, Relay
from cloudyfami_portal.compute import (
    ChatReply,
    ChatRequest,
    ComputeError,
    ComputeReply,
    ComputeRequest,
    ask,
    ask_chat,
    serve,
)
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.http_link import HttpLink

WORKER = Path(__file__).resolve().parents[1] / 'examples' / 'ollama_worker.py'


@pytest.fixture
def link(tmp_path):
    relay = Relay(tmp_path / 'portal.sqlite3', policy=DeliveryPolicy(ack_timeout=1))
    accounts = Accounts(tmp_path / 'portal.sqlite3')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    yield accounts
    link.stop()
    accounts.close()
    relay.close()


@pytest.fixture
def worker(link):
    """Run a compute worker named `算力` with the handler the test hands in."""
    stops = []

    def start(handle, name='算力', chat=None):
        stop = threading.Event()
        thread = threading.Thread(target=serve, args=(link.client(name), handle),
                                  kwargs={'stop': stop, 'wait': 0.5, 'chat': chat}, daemon=True)
        thread.start()
        stops.append((stop, thread))

    yield start
    for stop, thread in stops:
        stop.set()
        thread.join(timeout=5)


def echo(request, envelope):
    routed = f'（{json.dumps(request.overrides)}）' if request.overrides else ''
    return ComputeReply(envelope.id, 'ok', text=f'答：{request.prompt}{routed}', model='test:echo')


def test_requests_and_replies_keep_their_fields_and_refuse_bad_values():
    request = ComputeRequest('多少？', system='簡短', data_class='care', prefer='local', max_cost_usd=0.02,
                             max_output_tokens=64)
    assert ComputeRequest.from_body(request.to_body()) == request
    reply = ComputeReply('ab' * 16, 'refused', reason='照護資料只能在家裡算')
    assert ComputeReply.from_body(reply.to_body()) == reply
    for bad in ({'prompt': ' '}, {'prompt': 'x', 'data_class': 'secret'}, {'prompt': 'x', 'max_cost_usd': -1},
                {'prompt': 'x', 'prefer': 'fast'}, {'prompt': 'x', 'max_output_tokens': 0}):
        with pytest.raises(ComputeError):
            ComputeRequest(**bad)
    with pytest.raises(ComputeError):
        ComputeRequest.from_body(json.dumps({'type': 'cloudyfami.compute.request', 'v': 2, 'prompt': 'x'}))


def test_overrides_and_reply_codes_travel_and_requests_without_them_read_as_before():
    plain = ComputeRequest('多少？')
    assert 'overrides' not in json.loads(plain.to_body())
    routed = ComputeRequest('多少？', max_cost_usd=0.1, overrides={'route': 'path2', 'risk': 'high'})
    assert ComputeRequest.from_body(routed.to_body()) == routed
    reply = ComputeReply('ab' * 16, 'error', reason='池裡沒有這個設定', code='setting_not_in_pool')
    assert ComputeReply.from_body(reply.to_body()) == reply
    assert ComputeReply.from_body(json.dumps({'type': 'cloudyfami.compute.reply', 'v': 1, 'request': 'ab' * 16,
                                              'status': 'ok'})).code == ''
    for bad in ({}, ['route'], 'path2'):
        with pytest.raises(ComputeError):
            ComputeRequest('x', overrides=bad)


def test_ask_gets_the_answer_and_leaves_other_messages_queued(link, worker):
    asker = link.client('甲')
    other = link.client('乙').send('甲', '先放著')
    worker(echo)
    reply = ask(asker, '算力', ComputeRequest('一加一'), timeout=10, poll=1)
    assert (reply.status, reply.text, reply.model) == ('ok', '答：一加一', 'test:echo')
    assert asker.status(other.id)['state'] == 'queued'
    assert [envelope.body for envelope in asker.receive()] == ['先放著'.encode()]


def test_an_answer_sealed_by_anyone_but_the_worker_is_not_taken(link):
    asker, impostor = link.client('甲'), link.client('丙')
    link.token('算力')
    send = asker.send

    def send_and_forge_the_answer(worker, body, kind=Kind.TEXT):
        sent = send(worker, body, kind)
        forged = dataclasses.replace(Envelope.reply_to(sent.message_id, worker, '甲', b''), sender='丙',
                                     body=ComputeReply(sent.id, 'ok', text='假答案').to_body())
        impostor.resend(impostor.seal(forged))
        return sent

    asker.send = send_and_forge_the_answer
    with pytest.raises(TimeoutError):
        ask(asker, '算力', ComputeRequest('門鎖密碼？'), timeout=2, poll=0.5)


def test_a_request_the_worker_cannot_read_gets_an_error_reply(link, worker):
    asker = link.client('甲')
    worker(echo)
    body = json.dumps({'type': 'cloudyfami.compute.request', 'v': 1, 'prompt': ''}).encode()
    sent = asker.send('算力', body)
    [reply] = _wait_for_reply(asker)
    decoded = ComputeReply.from_body(reply.body)
    assert decoded.status == 'error' and decoded.request == sent.id and 'prompt' in decoded.reason


def test_a_handler_that_fails_once_still_produces_exactly_one_reply(link, worker):
    calls = []

    def flaky(request, envelope):
        calls.append(envelope.id)
        if len(calls) == 1:
            raise RuntimeError('model crashed')
        return echo(request, envelope)

    worker(flaky)
    asker = link.client('甲')
    reply = ask(asker, '算力', ComputeRequest('再試一次'), timeout=15, poll=1)
    assert reply.status == 'ok' and len(calls) == 2 and calls[0] == calls[1]
    assert asker.receive(wait=1.5) == []


def test_only_rejects_ids_that_are_not_message_ids(link):
    with pytest.raises(error.HTTPError) as raised:
        request.urlopen(request.Request(link.url + '/v1/inbox/%E7%94%B2?only=xyz',
                                        headers={'Authorization': f'Bearer {link.token("甲")}'}))
    assert raised.value.code == 400


def test_ask_from_the_command_line(portal):  # noqa: F811
    stop = threading.Event()
    thread = threading.Thread(target=serve, args=(portal.client('算力'), echo),
                              kwargs={'stop': stop, 'wait': 0.5}, daemon=True)
    thread.start()
    try:
        answered = cli(portal, '甲', 'ask', '今天星期幾', '--to', '算力', '--wait', '20')
        assert answered.returncode == 0, answered.stderr
        assert answered.stdout.strip() == '答：今天星期幾' and 'test:echo' in answered.stderr
        refused = cli(portal, '甲', 'ask', 'x', '--to', '算力', '--max-cost', '-1')
        assert refused.returncode != 0 and 'max_cost_usd' in refused.stderr
        routed = cli(portal, '甲', 'ask', '路徑', '--to', '算力', '--override', 'route=path2', '--override', 'risk=high')
        assert routed.returncode == 0 and 'path2' in routed.stdout and 'high' in routed.stdout, routed.stderr
        malformed = cli(portal, '甲', 'ask', 'x', '--to', '算力', '--override', 'route')
        assert malformed.returncode != 0 and 'FIELD=VALUE' in malformed.stderr
    finally:
        stop.set()
        thread.join(timeout=5)


def test_the_ollama_worker_answers_with_the_local_model_and_drops_its_thinking(link, worker):
    seen = []

    class FakeOllama(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            body = json.dumps({'message': {'role': 'assistant', 'content': '<think>想一想</think>\n晴天'}}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ollama = ThreadingHTTPServer(('127.0.0.1', 0), FakeOllama)
    threading.Thread(target=ollama.serve_forever, daemon=True).start()
    try:
        spec = importlib.util.spec_from_file_location('ollama_worker', WORKER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        worker(module.handler(f'http://127.0.0.1:{ollama.server_address[1]}', 'qwen2.5:3b', 'scout'))
        worker(module.handler('http://127.0.0.1:1', 'qwen2.5:3b', 'scout'), name='壞掉的算力')
        asker = link.client('甲')
        reply = ask(asker, '算力', ComputeRequest('明天天氣？', system='用一句話', data_class='care'), timeout=10, poll=1)
        assert (reply.status, reply.text, reply.model, reply.cost_usd) == ('ok', '晴天', 'scout:qwen2.5:3b', 0.0)
        assert seen[0]['messages'] == [{'role': 'system', 'content': '用一句話'}, {'role': 'user', 'content': '明天天氣？'}]
        broken = ask(asker, '壞掉的算力', ComputeRequest('明天天氣？'), timeout=10, poll=1)
        assert broken.status == 'error' and '本機模型沒有回應' in broken.reason
    finally:
        ollama.shutdown()


def _wait_for_reply(client, attempts=20):
    for _ in range(attempts):
        found = client.receive(wait=0.5)
        if found:
            return found
    raise AssertionError('no reply')


# ---- 帶工具、多輪的對話請求（cloudyfami.compute.chat，#130／#122） ----

TOOLS = [{'name': 'sensing_presence', 'description': '某處現在有沒有人',
          'parameters': {'type': 'object', 'properties': {'place': {'type': 'string'}}}}]
CONVERSATION = [{'role': 'system', 'content': '你是家中紀錄助理'}, {'role': 'user', 'content': '玄關有人嗎？'}]


def test_chat_requests_and_replies_keep_their_fields_and_refuse_bad_shapes():
    chat = ChatRequest(CONVERSATION, tools=TOOLS, data_class='care', prefer='local')
    assert ChatRequest.from_body(chat.to_body()) == chat
    assert ChatRequest(CONVERSATION).tools == [] and 'overrides' not in json.loads(ChatRequest(CONVERSATION).to_body())
    turn = {'role': 'assistant', 'content': '',
            'tool_calls': [{'id': 'c1', 'name': 'sensing_presence', 'arguments': {'place': '玄關'}}]}
    follow = ChatRequest([*CONVERSATION, turn, {'role': 'tool', 'tool_call_id': 'c1', 'content': '有一人'}], tools=TOOLS)
    assert ChatRequest.from_body(follow.to_body()) == follow
    reply = ChatReply('ab' * 16, 'ok', message=turn, model='proxy:openai/gpt-oss-120b')
    assert ChatReply.from_body(reply.to_body()) == reply
    assert ChatReply('ab' * 16, 'refused', reason='沒有本機算力端').message == {'role': 'assistant', 'content': ''}
    bad_requests = [{'messages': []}, {'messages': [{'role': 'robot', 'content': 'x'}]},
                    {'messages': [{'role': 'tool', 'content': 'x'}]},
                    {'messages': [{'role': 'user', 'content': 'x', 'tool_calls': []}]},
                    {'messages': [{'role': 'assistant', 'tool_calls': [{'id': 'c', 'name': 'n', 'arguments': '{}'}]}]},
                    {'messages': CONVERSATION, 'tools': [{'name': 'a'}, {'name': 'a'}]},
                    {'messages': CONVERSATION, 'data_class': 'secret'}, {'messages': CONVERSATION, 'overrides': {}}]
    for bad in bad_requests:
        with pytest.raises(ComputeError):
            ChatRequest(**bad)
    with pytest.raises(ComputeError):
        ChatReply('ab' * 16, 'ok', message={'role': 'user', 'content': 'x'})


def test_ask_chat_gets_the_workers_turn_and_a_worker_without_chat_says_so(link, worker):
    def chat(request, envelope):
        last = request.messages[-1]
        if last['role'] == 'tool':
            return ChatReply(envelope.id, 'ok', message={'role': 'assistant', 'content': f'結果：{last["content"]}'})
        return ChatReply(envelope.id, 'ok', model='test:chat', message={
            'role': 'assistant', 'content': '',
            'tool_calls': [{'id': 'c1', 'name': request.tools[0]['name'], 'arguments': {'place': '玄關'}}]})

    worker(echo, name='對話', chat=chat)
    worker(echo, name='只會單題')
    asker = link.client('甲')
    first = ask_chat(asker, '對話', ChatRequest(CONVERSATION, tools=TOOLS), timeout=20, poll=1)
    assert first.status == 'ok' and first.message['tool_calls'][0]['arguments'] == {'place': '玄關'}
    done = ask_chat(asker, '對話', ChatRequest([*CONVERSATION, first.message,
                                                 {'role': 'tool', 'tool_call_id': 'c1', 'content': '有一人'}],
                                                tools=TOOLS), timeout=20, poll=1)
    assert done.message['content'] == '結果：有一人'
    refused = ask_chat(asker, '只會單題', ChatRequest(CONVERSATION), timeout=20, poll=1)
    assert refused.status == 'error' and refused.code == 'chat_not_supported'


def test_chat_content_may_be_text_and_image_blocks():
    """ADR 0050 附照片第二段：內容可以是一串 text／image 區塊；平台只檢查形狀，
    圖片的格式、張數、大小與位置由算力端檢查並回錯誤代碼。"""
    blocks = [{'type': 'text', 'text': '這是什麼菜？'},
              {'type': 'image', 'media_type': 'image/jpeg', 'data': '/9j/4AAQ'}]
    chat = ChatRequest([{'role': 'user', 'content': blocks}])
    assert ChatRequest.from_body(chat.to_body()) == chat
    # 平台不替算力端判斷張數與格式：五張、未支援的格式照樣送到，由算力端回 image_too_many／image_unsupported
    many = [{'type': 'image', 'media_type': 'image/gif', 'data': 'R0lG'}] * 5
    assert ChatRequest([{'role': 'user', 'content': many}]).messages[0]['content'] == many
    bad_shapes = [[], [{'type': 'video', 'data': 'x'}], [{'type': 'text'}], [{'type': 'text', 'text': 1}],
                  [{'type': 'image', 'media_type': 'image/png'}],
                  [{'type': 'image', 'media_type': 'image/png', 'data': 'x', 'url': 'https://example.com/a.png'}],
                  ['純文字'], [{'text': 'x'}]]
    for bad in bad_shapes:
        with pytest.raises(ComputeError):
            ChatRequest([{'role': 'user', 'content': bad}])
