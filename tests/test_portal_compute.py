"""MRC 經平台提供算力：派工規則、費用上限、照護資料不出家門、本機算力端逾時。

全部離線：平台是本機起的 ``Relay``＋``HttpLink``（只連 127.0.0.1），本機算力端是測試裡的假 worker，
雲端廠商是 ``httpx.MockTransport``。``cloudyfami_portal`` 取自 ``CLOUDYFAMI_PORTAL_SRC``，或往上層資料夾找
``cloudyfami-portal/src``；找不到就略過整個檔案。
"""
import json
import os
import socket
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


def _portal_src():
    if os.environ.get('CLOUDYFAMI_PORTAL_SRC'):
        return Path(os.environ['CLOUDYFAMI_PORTAL_SRC'])
    for parent in Path(__file__).resolve().parents:
        candidate = parent / 'cloudyfami-portal' / 'src'
        if (candidate / 'cloudyfami_portal' / 'compute.py').is_file():
            return candidate
    return None


if (_src := _portal_src()) is not None and str(_src) not in sys.path:
    sys.path.insert(0, str(_src))
compute = pytest.importorskip('cloudyfami_portal.compute', reason='cloudyfami-portal/src not found')
from cloudyfami_portal import DeliveryPolicy, Relay  # noqa: E402
from cloudyfami_portal.http_link import HttpLink, PortalClient  # noqa: E402
from cloudyfami_portal.identity import Registry, Role  # noqa: E402
from cloudyfami_portal.keys import KeyStore  # noqa: E402

from cloudyfan_jev.client import CHAT, Client, usage  # noqa: E402
from cloudyfami_portal.envelope import Envelope  # noqa: E402

from cloudyfan_jev import portal_compute, proxy_compute  # noqa: E402
from cloudyfan_jev.portal_compute import (  # noqa: E402
    CloudModel, LocalModel, PortalWorkerVendor, build_service, load_config)
from cloudyfan_jev.vendors import VendorTransport  # noqa: E402

HAIKU = CloudModel('anthropic:claude-haiku-5-5', 'low', {'input_per_mtok': '0.10', 'output_per_mtok': '0.50'})
SONNET = CloudModel('anthropic:claude-sonnet-5-5', 'mid', {'input_per_mtok': '2', 'output_per_mtok': '10'})
FREE = CloudModel('openrouter:example/free-oss', 'open_source', {'input_per_mtok': '0', 'output_per_mtok': '0'},
                  accepted_models=('example/free-oss',), provider='example')
SCOUT = LocalModel('scout:qwen3:4b', 'scout-compute', timeout=1.5)


def _loopback(address):
    return isinstance(address, tuple) and address[0] in ('127.0.0.1', '::1', 'localhost')


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """覆寫 tests/conftest.py 的同名防線：只放行本機平台（127.0.0.1），其他連線照樣擋下。"""
    real_connect, real_create = socket.socket.connect, socket.create_connection

    def connect(self, address):
        if not _loopback(address):
            raise AssertionError('Real network access is forbidden in core tests')
        return real_connect(self, address)

    def create_connection(address, *args, **kwargs):
        if not _loopback(address):
            raise AssertionError('Real network access is forbidden in core tests')
        return real_create(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(socket, 'create_connection', create_connection)


@pytest.fixture
def link(tmp_path):
    """本機平台；``link.client(名稱)`` 第一次用到某個名稱時先登記成客戶端、拿到憑證，並產生金鑰、
    把公鑰登記到平台（端對端加密，#97），之後送出的訊息都封裝、收到的都拆封。
    ``mrc`` 登記成平台服務，其他客戶端都放在同一戶，才能互傳（通訊許可，#98）。"""
    relay = Relay(tmp_path / 'portal.sqlite3', policy=DeliveryPolicy(ack_timeout=1))
    registry = Registry(tmp_path / 'portal.sqlite3')
    server = HttpLink(relay, registry=registry).start()
    tokens, stores = {}, {}

    def client(name):
        if name not in tokens:
            household = {'service': True} if name == 'mrc' else {'customer': '測試戶'}
            tokens[name] = registry.add(name, Role.CLIENT, **household)
            stores[name] = KeyStore(tmp_path / 'state', name)
            stores[name].create()
            registry.keys.put(name, stores[name].public_key)
        return PortalClient(server.url, name, token=tokens[name], keys=stores[name])

    yield SimpleNamespace(url=server.url, client=client)
    server.stop()
    registry.close()
    relay.close()


@pytest.fixture
def run(link):
    """在背景跑一個平台客戶端的 ``serve``；測試結束時停掉。"""
    stops = []

    def start(name, handle):
        stop = threading.Event()
        thread = threading.Thread(target=compute.serve, args=(link.client(name), handle),
                                  kwargs={'stop': stop, 'wait': 0.3}, daemon=True)
        thread.start()
        stops.append((stop, thread))

    yield start
    for stop, thread in stops:
        stop.set()
        thread.join(timeout=5)


class Cloud:
    """假的雲端廠商，記下每次被呼叫的模型。"""

    def __init__(self, *, anthropic_status=200, texts=None):
        self.calls, self.anthropic_status, self.texts = [], anthropic_status, dict(texts or {})

    def anthropic(self, request):
        body = json.loads(request.read())
        self.calls.append('anthropic:' + body['model'])
        if self.anthropic_status != 200:
            return httpx.Response(self.anthropic_status, json={'type': 'error', 'error': {'type': 'overloaded_error'}})
        return httpx.Response(200, json={
            'type': 'message', 'id': f'msg_{len(self.calls)}', 'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': self.texts.get(body['model'], '雲端答')}],
            'usage': {'input_tokens': 100, 'output_tokens': 50}})

    def openrouter(self, request):
        body = json.loads(request.read())
        self.calls.append('openrouter:' + body['model'])
        return httpx.Response(200, json={
            'id': f'gen-free{len(self.calls)}', 'model': body['model'], 'provider': 'Example',
            'choices': [{'message': {'role': 'assistant', 'content': '免費答'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'cost': 0}})

    def transports(self):
        return {'anthropic': httpx.MockTransport(self.anthropic), 'openrouter': httpx.MockTransport(self.openrouter)}


def scout_answer(request, envelope):
    return compute.ComputeReply(envelope.id, 'ok', text=f'本機答：{request.prompt}（{request.data_class}）',
                                model='scout:qwen3:4b', cost_usd=0.0)


def mrc(link, run, tmp_path, cloud, *, local=(SCOUT,), models=(HAIKU,), spend_cap='1'):
    service = build_service(link.client('mrc'), local, models, tmp_path / 'mrc', spend_cap_usd=spend_cap,
                            openrouter_key='test-openrouter', anthropic_key='test-anthropic',
                            transports=cloud.transports())
    run('mrc', service.handle)
    return service


def ask(link, **fields):
    request = compute.ComputeRequest(fields.pop('prompt', '今天適合出門散步嗎？'), **fields)
    return compute.ask(link.client('mac'), 'mrc', request, timeout=20, poll=1)


def test_care_goes_to_the_home_worker_even_when_cloud_is_allowed_and_preferred(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud)
    run('scout-compute', scout_answer)
    reply = ask(link, data_class='care', prefer='cloud', max_cost_usd=1.0)
    assert (reply.status, reply.model, reply.cost_usd) == ('ok', 'scout:qwen3:4b', 0.0)
    assert reply.text == '本機答：今天適合出門散步嗎？（care）'
    assert cloud.calls == []


def test_care_is_refused_when_there_is_no_home_worker(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, local=())
    reply = ask(link, data_class='care', max_cost_usd=1.0)
    assert reply.status == 'refused' and '照護資料' in reply.reason and '沒有可用的本機算力端' in reply.reason
    assert cloud.calls == []


def test_care_is_refused_not_sent_to_cloud_when_the_home_worker_times_out(link, run, tmp_path):
    cloud = Cloud()
    link.client('scout-compute')  # 登記過、有金鑰，但沒有在跑
    mrc(link, run, tmp_path, cloud, models=(FREE, HAIKU))
    reply = ask(link, data_class='care', prefer='cloud', max_cost_usd=1.0)
    assert reply.status == 'refused' and '不改送雲端' in reply.reason and '1.5 秒內沒有回覆' in reply.reason
    assert cloud.calls == []


def test_prefer_local_uses_only_the_home_worker(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, models=(FREE, HAIKU))  # scout-compute 從沒登記金鑰
    reply = ask(link, prefer='local', max_cost_usd=1.0)
    assert reply.status == 'refused' and '只用本機模型' in reply.reason
    assert cloud.calls == []


def test_auto_asks_home_first_and_answers_there(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, models=(FREE, HAIKU))
    run('scout-compute', scout_answer)
    reply = ask(link, max_cost_usd=1.0)
    assert (reply.status, reply.model, reply.cost_usd) == ('ok', 'scout:qwen3:4b', 0.0)
    assert cloud.calls == []


def test_zero_ceiling_falls_back_only_to_a_free_model_when_home_times_out(link, run, tmp_path):
    cloud = Cloud()
    link.client('scout-compute')
    mrc(link, run, tmp_path, cloud, models=(HAIKU, FREE))
    reply = ask(link)  # max_cost_usd 預設 0
    assert (reply.status, reply.model, reply.cost_usd, reply.text) == (
        'ok', 'openrouter:example/free-oss', 0.0, '免費答')
    assert cloud.calls == ['openrouter:example/free-oss']


def test_zero_ceiling_without_free_models_never_calls_a_paid_one(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, local=(), models=(HAIKU, SONNET))
    reply = ask(link)
    assert reply.status == 'refused' and '費用上限是 0' in reply.reason
    assert cloud.calls == []


def test_a_paid_model_is_skipped_when_its_worst_case_exceeds_the_askers_ceiling(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, local=(), models=(SONNET, HAIKU))
    # Haiku 最壞約 US$0.0007、Sonnet 約 US$0.014：上限 0.005 只容得下 Haiku。
    reply = ask(link, prefer='cloud', max_cost_usd=0.005)
    assert (reply.status, reply.model, reply.text) == ('ok', 'anthropic:claude-haiku-5-5', '雲端答')
    assert reply.cost_usd == pytest.approx(0.000035)  # 100 × 0.10 + 50 × 0.50，每百萬
    assert cloud.calls == ['anthropic:claude-haiku-5-5']
    reply = ask(link, prompt='另一題', prefer='cloud', max_cost_usd=0.0001)
    assert reply.status == 'refused' and '超過上限' in reply.reason
    assert len(cloud.calls) == 1


def test_mrc_spend_cap_blocks_paid_models_even_when_the_asker_would_pay(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, local=(), models=(HAIKU,), spend_cap='0')
    reply = ask(link, prefer='cloud', max_cost_usd=1.0)
    assert reply.status == 'refused' and 'spend_cap_usd 為 0' in reply.reason
    assert cloud.calls == []


def test_a_failed_paid_call_is_not_retried_on_another_paid_model(link, run, tmp_path):
    cloud = Cloud(anthropic_status=529)
    mrc(link, run, tmp_path, cloud, local=(), models=(HAIKU, SONNET))
    reply = ask(link, prefer='cloud', max_cost_usd=1.0)
    assert reply.status == 'error' and reply.model == 'anthropic:claude-haiku-5-5' and reply.cost_usd == 0.0
    assert cloud.calls == ['anthropic:claude-haiku-5-5']


def test_handling_the_same_request_twice_pays_once(tmp_path):
    cloud = Cloud()
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', transports=cloud.transports())
    request = compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0)
    envelope = SimpleNamespace(id='ab' * 16)
    first, second = service.handle(request, envelope), service.handle(request, envelope)
    assert first == second and first.status == 'ok' and first.request == envelope.id
    assert cloud.calls == ['anthropic:claude-haiku-5-5']


def test_spend_cap_counts_what_mrc_already_spent(tmp_path):
    cloud = Cloud()
    ceiling = HAIKU.ceiling(compute.ComputeRequest('一加一'))
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd=ceiling + Decimal('0.00002'),
                            anthropic_key='test-anthropic', openrouter_key='test-openrouter',
                            transports=cloud.transports())
    request = compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0)
    assert service.handle(request, SimpleNamespace(id='01' * 16)).status == 'ok'
    blocked = service.handle(request, SimpleNamespace(id='02' * 16))
    assert blocked.status == 'refused' and 'MRC 付費額度不夠' in blocked.reason
    assert len(cloud.calls) == 1


def test_home_worker_vendor_answers_chat_requests_at_no_cost(link, run, tmp_path):
    run('scout-compute', scout_answer)
    vendor = PortalWorkerVendor(link.client('mrc-router'), {'qwen3:4b': 'scout-compute'}, timeout=10)
    unreachable = httpx.MockTransport(lambda request: pytest.fail('OpenRouter must not be called'))
    client = Client(httpx.Client(transport=VendorTransport(unreachable, {'scout': vendor})), 'test-openrouter',
                    tmp_path / 'receipts')
    payload = {'model': 'scout:qwen3:4b', 'max_tokens': 64,
               'messages': [{'role': 'system', 'content': '簡短'}, {'role': 'user', 'content': '一加一'}]}
    record = client.call('route-1', CHAT, payload)
    info = usage(record)
    assert (info['model'], info['cost_usd'], info['cost_unknown']) == ('scout:qwen3:4b', '0', False)
    assert json.loads(record['raw'])['choices'][0]['message']['content'] == '本機答：一加一（general）'
    shaped = client.call('route-2', CHAT, {**payload, 'messages': payload['messages'] * 2})
    assert shaped['http_status'] == 400 and usage(shaped)['cost_usd'] == '0'


def test_home_worker_vendor_reports_a_timeout_without_charge(link, tmp_path):
    link.client('scout-compute')
    vendor = PortalWorkerVendor(link.client('mrc-router'), {'qwen3:4b': 'scout-compute'}, timeout=1)
    response = vendor.handle({'model': 'scout:qwen3:4b', 'max_tokens': 16,
                              'messages': [{'role': 'user', 'content': '一加一'}]}, 'qwen3:4b', 'scout:qwen3:4b')
    body = response.json()
    assert response.status_code == 504 and body['error']['message'] == 'home_worker_unavailable'
    assert body['usage']['cost'] == '0'


# ---- 主控台的 MRC 設定 ----

@pytest.fixture
def mrc_serving(link, tmp_path):
    """用 MRC 自己的 serve（算力請求＋設定訊息）跑 mrc；回傳啟動函式。"""
    stops = []

    def start(cloud, *, local=(SCOUT,), models=(HAIKU, SONNET), spend_cap='1'):
        service = build_service(link.client('mrc'), local, models, tmp_path / 'mrc', spend_cap_usd=spend_cap,
                                openrouter_key='test-openrouter', anthropic_key='test-anthropic',
                                transports=cloud.transports())
        service.settings_path = tmp_path / 'mrc' / 'settings.json'
        service.load()
        stop = threading.Event()
        thread = threading.Thread(target=portal_compute.serve, args=(link.client('mrc'), service),
                                  kwargs={'stop': stop, 'wait': 0.3}, daemon=True)
        thread.start()
        stops.append((stop, thread))
        return service

    yield start
    for stop, thread in stops:
        stop.set()
        thread.join(timeout=5)


def settings(link, sender, action='get', **changes):
    """像主控台一樣送一則設定訊息給 mrc，只領自己那則回覆。"""
    client = link.client(sender)
    body = {'type': 'cloudyfami.mrc.settings.request', 'v': 1, 'action': action}
    if changes:
        body['changes'] = changes
    sent = client.send('mrc', json.dumps(body, ensure_ascii=False).encode())
    reply_id = Envelope.reply_to(sent.message_id, 'mrc', sender, b'').id
    for _ in range(30):
        for envelope in client.receive(wait=0.5, only=[reply_id]):
            client.ack(envelope)
            return json.loads(envelope.body)
    pytest.fail('mrc did not answer the settings message')


def test_console_reads_and_changes_settings_and_the_change_takes_effect(link, mrc_serving):
    cloud = Cloud()
    service = mrc_serving(cloud, local=())
    got = settings(link, '家人')
    assert got['status'] == 'ok' and got['can_edit'] is True and got['settings']['spend_cap_usd'] == 1.0
    assert [m['address'] for m in got['settings']['models']] == [HAIKU.address, SONNET.address]
    changed = settings(link, '家人', 'set', models={HAIKU.address: False}, spend_cap_usd=2)
    assert changed['status'] == 'ok' and changed['updated_by'] == '家人'
    assert changed['settings']['spend_cap_usd'] == 2.0
    assert [m['enabled'] for m in changed['settings']['models']] == [False, True]
    reply = ask(link, prefer='cloud', max_cost_usd=1.0)
    assert (reply.status, reply.model) == ('ok', SONNET.address)
    assert cloud.calls == ['anthropic:claude-sonnet-5-5']
    assert service.spend_cap_usd == Decimal('2')


def test_only_admins_may_change_settings(link, mrc_serving):
    service = mrc_serving(Cloud())
    reply = settings(link, '訪客', 'set', spend_cap_usd=1000)
    assert reply['status'] == 'refused' and reply['can_edit'] is False and '管理者' in reply['reason']
    assert service.spend_cap_usd == Decimal('1')
    assert settings(link, '訪客')['status'] == 'ok'


def test_an_invalid_change_changes_nothing(link, mrc_serving):
    service = mrc_serving(Cloud())
    for changes in ({'spend_cap_usd': 5, 'models': {'openrouter:nope/nope': True}}, {'spend_cap_usd': -1},
                    {'local_timeout_s': 2}, {'cloud_enabled': 'yes'}, {'budget': 1}):
        reply = settings(link, '營運', 'set', **changes)
        assert reply['status'] == 'error' and reply['reason'], changes
    assert service.spend_cap_usd == Decimal('1') and service.disabled == frozenset()


def test_cloud_switch_off_keeps_every_request_at_home(link, mrc_serving):
    cloud = Cloud()
    mrc_serving(cloud, local=())
    assert settings(link, '營運', 'set', cloud_enabled=False)['settings']['cloud_enabled'] is False
    reply = ask(link, prefer='cloud', max_cost_usd=1.0)
    assert reply.status == 'refused' and '雲端模型已在設定中關閉' in reply.reason
    assert cloud.calls == []


def test_local_timeout_setting_is_used_for_the_home_worker(link, mrc_serving):
    link.client('scout-compute')  # 有金鑰，但沒有在跑
    mrc_serving(Cloud())
    settings(link, '營運', 'set', local_timeout_s=5)
    reply = ask(link, data_class='care')
    assert reply.status == 'refused' and '5 秒內沒有回覆' in reply.reason


def test_settings_survive_a_restart(tmp_path):
    path = tmp_path / 'settings.json'
    first = build_service(None, (SCOUT,), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='50',
                          anthropic_key='test-anthropic', openrouter_key='test-openrouter')
    first.settings_path = path
    first.load()
    first.apply({'cloud_enabled': False, 'models': {SCOUT.address: False}, 'spend_cap_usd': 3}, '營運')
    second = build_service(None, (SCOUT,), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='50',
                           anthropic_key='test-anthropic', openrouter_key='test-openrouter')
    second.settings_path = path
    second.load()
    assert (second.spend_cap_usd, second.cloud_enabled, second.disabled, second.updated_by) == (
        Decimal('3'), False, frozenset({SCOUT.address}), '營運')


def test_a_home_worker_without_a_published_key_is_reported_not_retried(link, run, tmp_path):
    cloud = Cloud()
    mrc(link, run, tmp_path, cloud, models=(HAIKU,))  # scout-compute 從沒登記金鑰
    reply = ask(link, data_class='care', max_cost_usd=1.0)
    assert reply.status == 'refused' and '金鑰還沒準備好' in reply.reason
    assert cloud.calls == []


# ---- 品質檢查：連續失敗就封鎖派工，探測通過才解除（#111） ----

from cloudyfan_jev.model_quality import PROBES, QualityRules  # noqa: E402

RIGHT = {'17 加 25': '42', '台灣的首都': '臺北市', '藍色雲朵': ' 藍色 雲朵 '}


class FakeClock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def minutes(self, count):
        self.now += count * 60


class ProbeCloud:
    """可控的假雲端：答案、狀態碼、耗時（推進假時鐘）都能換；記下每次呼叫的題目。"""

    def __init__(self, clock):
        self.clock, self.prompts = clock, []
        self.healthy, self.delay, self.answer = True, 0, None

    def anthropic(self, request):
        body = json.loads(request.read())
        prompt = body['messages'][-1]['content']
        self.prompts.append(prompt)
        self.clock.now += self.delay
        if not self.healthy:
            return httpx.Response(529, json={'type': 'error', 'error': {'type': 'overloaded_error'}},
                                  headers={'request-id': f'req-{len(self.prompts)}'})
        text = self.answer if self.answer is not None else next(
            (right for key, right in RIGHT.items() if key in prompt), '雲端答')
        return httpx.Response(200, json={
            'type': 'message', 'id': f'msg_{len(self.prompts)}', 'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': text}], 'usage': {'input_tokens': 20, 'output_tokens': 10}})

    def transports(self):
        return {'anthropic': httpx.MockTransport(self.anthropic)}


def quality_service(tmp_path, *, local=(), models=(HAIKU,), rules=None, spend_cap='1', clock=None, cloud=None):
    clock = clock or FakeClock()
    cloud = cloud or ProbeCloud(clock)
    service = build_service(None, local, models, tmp_path / 'mrc', spend_cap_usd=spend_cap,
                            anthropic_key='test-anthropic', openrouter_key='test-openrouter',
                            transports=cloud.transports(), quality_rules=rules, clock=clock)
    return service, cloud, clock


def question(text='今天適合出門散步嗎？'):
    return compute.ComputeRequest(text, prefer='cloud', max_cost_usd=1.0)


_ids = iter(range(1, 10_000))


def handle(service, text='今天適合出門散步嗎？'):
    return service.handle(question(text), SimpleNamespace(id=f'{next(_ids):032x}'))


def state(service, model=HAIKU):
    return service.settings()['models'][[m['address'] for m in service.settings()['models']].index(model.address)][
        'quality']


def test_two_failures_in_the_last_four_block_the_model_and_the_reason_reaches_the_asker(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    assert handle(service).status == 'ok'
    cloud.healthy = False
    assert handle(service).status == 'error' and state(service)['state'] == 'ok'
    assert handle(service).status == 'error' and state(service)['state'] == 'blocked'
    calls = len(cloud.prompts)
    reply = handle(service)
    assert reply.status == 'refused'
    assert f'{HAIKU.address} 品質檢查未過，暫停派工：' in reply.reason and 'HTTP 529' in reply.reason
    assert len(cloud.prompts) == calls


def test_one_failure_among_good_results_does_not_block(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    for healthy in (True, True, False, True, True, True, False, True):
        cloud.healthy = healthy
        handle(service)
    assert state(service)['state'] == 'ok'


def test_a_blocked_model_is_skipped_and_the_next_model_answers(tmp_path):
    service, cloud, clock = quality_service(tmp_path, models=(HAIKU, SONNET))
    service.quality.record(HAIKU.address, False, 1, '壞了')
    service.quality.record(HAIKU.address, False, 1, '壞了')
    reply = handle(service)
    assert (reply.status, reply.model) == ('ok', SONNET.address)


def test_two_passing_probes_in_a_row_lift_the_block(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    cloud.healthy = False
    handle(service), handle(service)
    cloud.healthy = True
    assert service.run_due_probes() == []  # 剛封鎖，還沒到 10 分鐘
    clock.minutes(10)
    assert service.run_due_probes() == [HAIKU.address] and state(service)['state'] == 'blocked'
    assert service.run_due_probes() == []
    clock.minutes(10)
    assert service.run_due_probes() == [HAIKU.address] and state(service)['state'] == 'ok'
    assert handle(service).status == 'ok'
    assert len(set(cloud.prompts[2:4])) == 2  # 探測題輪流用


def test_a_wrong_probe_answer_is_a_failure_and_resets_the_recovery_count(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    service.quality.record(HAIKU.address, False, 1, '壞了')
    service.quality.record(HAIKU.address, False, 1, '壞了')
    clock.minutes(10)
    service.run_due_probes()  # 答對
    cloud.answer = '我不知道'
    clock.minutes(10)
    service.run_due_probes()
    assert state(service)['state'] == 'blocked' and '探測題答錯' in state(service)['reason']
    cloud.answer = None
    for _ in range(2):
        clock.minutes(10)
        service.run_due_probes()
    assert state(service)['state'] == 'ok'


def test_every_probe_question_accepts_sloppy_right_answers_and_rejects_wrong_ones():
    rights = [('１７＋２５＝４２', '先算：<think>43?</think> 答案 42。'), ('台北', 'Taipei 市'), ('藍色雲朵', '\n藍色雲朵\n')]
    wrongs = [('43', '<think>42</think>'), ('高雄', '台中'), ('藍色', '紅色雲朵')]
    for probe, good, bad in zip(PROBES, rights, wrongs):
        assert all(probe.passes(text) for text in good), probe.prompt
        assert not any(probe.passes(text) for text in bad), probe.prompt


def test_a_correct_but_slow_answer_counts_as_a_failure(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    cloud.delay = 31
    assert handle(service).status == 'ok'  # 提問者仍拿到答案
    assert handle(service).status == 'ok'
    assert state(service)['state'] == 'blocked' and '超過時限 30 秒' in state(service)['reason']


def test_timeout_limit_can_be_overridden_in_the_quality_settings(tmp_path):
    service, cloud, clock = quality_service(tmp_path, rules=QualityRules.from_config({'cloud_timeout_s': 60}))
    cloud.delay = 31
    handle(service), handle(service)
    assert state(service)['state'] == 'ok'
    with pytest.raises(ValueError):
        QualityRules.from_config({'windo': 4})


def test_a_not_dispatched_call_is_not_a_quality_result(tmp_path):
    service, cloud, clock = quality_service(tmp_path, spend_cap='1')
    service.quality.record(SONNET.address, True, 1)  # 不在設定檔的模型被略過，不會出錯
    from cloudyfan_jev.portal_compute import ComputeService
    record = {'not_dispatched': True, 'http_status': None, 'raw': None, 'error': 'connect_failed_before_request'}
    status, fields = ComputeService._judge_cloud(HAIKU, Decimal('0.001'), record)
    assert status == 'error' and '沒有送出' in fields['reason']


def test_quality_survives_a_restart_and_forgets_models_removed_from_the_config(tmp_path):
    first, cloud, clock = quality_service(tmp_path, models=(HAIKU, SONNET))
    first.quality.path = tmp_path / 'quality.json'
    first.quality.record(HAIKU.address, False, 1, '壞了')
    first.quality.record(HAIKU.address, False, 1, '壞了')
    first.quality.record(SONNET.address, True, 1)
    second, _, _ = quality_service(tmp_path, models=(HAIKU,), clock=clock)
    second.quality.path = tmp_path / 'quality.json'
    second.quality.load()
    assert state(second)['state'] == 'blocked' and state(second)['reason'] == '壞了'
    assert handle(second).status == 'refused'
    assert list(second.quality.models) == [HAIKU.address]


def test_daily_probe_cap_stops_paid_probes_and_resets_the_next_day(tmp_path):
    rules = QualityRules(daily_probe_cap_usd='0.0006', probe_max_output_tokens=512)
    service, cloud, clock = quality_service(tmp_path, rules=rules)
    clock.minutes(61)
    assert service.run_due_probes() == [HAIKU.address] and len(cloud.prompts) == 1
    clock.minutes(61)
    assert service.run_due_probes() == [] and len(cloud.prompts) == 1  # 第二題的最壞花費會超過今天的上限
    clock.minutes(24 * 60)
    assert service.run_due_probes() == [HAIKU.address] and len(cloud.prompts) == 2


def test_probes_also_respect_the_mrc_spend_cap(tmp_path):
    service, cloud, clock = quality_service(tmp_path, spend_cap='0')
    clock.minutes(61)
    assert service.run_due_probes() == [] and cloud.prompts == []


def test_a_healthy_model_is_probed_only_after_an_idle_hour(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    clock.minutes(59)
    assert service.run_due_probes() == []
    handle(service)  # 真實派工也算「有結果」
    clock.minutes(59)
    assert service.run_due_probes() == []
    clock.minutes(2)
    assert service.run_due_probes() == [HAIKU.address] and len(cloud.prompts) == 2


def test_probes_use_recognisable_receipt_ids_and_count_in_the_ledger(tmp_path):
    service, cloud, clock = quality_service(tmp_path)
    clock.minutes(61)
    service.run_due_probes()
    calls = sorted(p.name for p in (tmp_path / 'mrc' / 'calls').iterdir())
    assert len(calls) == 1 and calls[0].startswith('probe-')


def test_a_disabled_model_is_not_probed(tmp_path):
    service, cloud, clock = quality_service(tmp_path, models=(HAIKU, SONNET))
    service.apply({'models': {HAIKU.address: False}}, '營運')
    clock.minutes(61)
    assert service.run_due_probes() == [SONNET.address]


def test_a_failing_home_worker_is_blocked_and_probed_without_cost(tmp_path, monkeypatch):
    service, cloud, clock = quality_service(tmp_path, local=(SCOUT,), models=())
    behaviour = {'fail': True}

    def fake_ask(portal_client, worker, request, timeout):
        if behaviour['fail']:
            raise portal_compute.LocalUnavailable('本機算力端 scout-compute 在 1.5 秒內沒有回覆')
        return SimpleNamespace(text=next((r for k, r in RIGHT.items() if k in request.prompt), '好'),
                               model='scout:qwen3:4b', cost_usd=0.0)

    monkeypatch.setattr(portal_compute, 'ask_worker', fake_ask)
    care = compute.ComputeRequest('頭暈怎麼辦', data_class='care')
    envelope = lambda: SimpleNamespace(id=f'{next(_ids):032x}')  # noqa: E731
    assert service.handle(care, envelope()).status == 'refused'
    assert service.handle(care, envelope()).status == 'refused'
    assert state(service, SCOUT)['state'] == 'blocked'
    reply = service.handle(care, envelope())
    assert reply.status == 'refused' and '品質檢查未過，暫停派工' in reply.reason
    behaviour['fail'] = False
    for _ in range(2):
        clock.minutes(10)
        assert service.run_due_probes() == [SCOUT.address]
    assert state(service, SCOUT)['state'] == 'ok'
    assert service.handle(care, envelope()).status == 'ok'


def test_settings_reply_carries_quality_for_every_model(tmp_path):
    service, cloud, clock = quality_service(tmp_path, local=(SCOUT,), models=(HAIKU, SONNET))
    service.quality.record(HAIKU.address, False, 1, '壞了')
    service.quality.record(HAIKU.address, False, 1, '壞了')
    models = service.settings()['models']
    assert [m['quality']['state'] for m in models] == ['ok', 'blocked', 'ok']
    assert models[1]['quality']['reason'] == '壞了' and models[1]['quality']['since']


def test_serve_runs_due_probes_between_listen_rounds(link, tmp_path):
    cloud = Cloud()
    rules = QualityRules(idle_probe_minutes=0.005)
    service = build_service(link.client('mrc'), (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                            anthropic_key='test-anthropic', openrouter_key='test-openrouter',
                            transports=cloud.transports(), quality_rules=rules)
    stop = threading.Event()
    thread = threading.Thread(target=portal_compute.serve, args=(link.client('mrc'), service),
                              kwargs={'stop': stop, 'wait': 0.2, 'probe_every': 0.3}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if cloud.calls:
                break
            threading.Event().wait(0.1)
        assert cloud.calls and cloud.calls[0] == 'anthropic:claude-haiku-5-5'
    finally:
        stop.set()
        thread.join(timeout=5)


# ---- 以角色為單位的設定（#119）：開源先答、顧問先答、低／中／高池 ----

HAIKU_PRICE = {'input_per_mtok': '0.10', 'output_per_mtok': '0.50'}
FABLE = CloudModel('anthropic:claude-fable-5-2', 'high', {'input_per_mtok': '8', 'output_per_mtok': '40'})
ROLES = (CloudModel('anthropic:claude-haiku-5-5', 'open_first', HAIKU_PRICE, effort='low'),
         CloudModel('anthropic:claude-haiku-5-5', 'advisor', HAIKU_PRICE, effort='high'),
         HAIKU, SONNET, FABLE)
ADVICE = json.dumps({'mode': 'delegate', 'recommendations': [
    {'setting': 'mid', 'tier': 'mid', 'reason': '需要推理'}, {'setting': 'high', 'tier': 'high', 'reason': '備援'}]})


def roles_service(tmp_path, cloud, *, route='open_first', catalog=(FREE,), spend_cap='5'):
    service = build_service(None, (), ROLES, tmp_path / 'mrc', spend_cap_usd=spend_cap, anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', transports=cloud.transports(), catalog=catalog,
                            route=route)
    service.settings_path = tmp_path / 'mrc' / 'settings.json'
    return service


def ask_roles(service, prompt='晚餐吃什麼比較清淡？', number=1, **fields):
    request = compute.ComputeRequest(prompt, prefer='cloud', max_cost_usd=fields.pop('max_cost_usd', 1.0), **fields)
    return service.handle(request, SimpleNamespace(id=f'{number:02d}' * 16))


def test_settings_show_all_five_roles_and_mark_the_stand_in(tmp_path):
    service = roles_service(tmp_path, Cloud())
    roles = {r['role']: r for r in service.settings()['roles']}
    assert list(roles) == ['open_first', 'advisor', 'low', 'mid', 'high', 'triage']
    assert roles['triage']['address'] is None and roles['triage']['enabled'] is False
    assert roles['open_first']['address'] == 'anthropic:claude-haiku-5-5' and roles['open_first']['stand_in'] is True
    assert roles['open_first']['label'] == '開源先答' and roles['high']['address'] == FABLE.address
    assert not any(roles[r]['stand_in'] for r in ('advisor', 'low', 'mid', 'high'))
    assert service.settings()['route'] == 'open_first'


def test_path_one_answers_with_the_open_first_stand_in_and_says_so(tmp_path):
    cloud = Cloud()
    reply = ask_roles(roles_service(tmp_path, cloud))
    assert reply.status == 'ok' and reply.model == 'anthropic:claude-haiku-5-5'
    assert '路徑一' in reply.reason and '開源先答（暫代：anthropic:claude-haiku-5-5）' in reply.reason
    assert cloud.calls == ['anthropic:claude-haiku-5-5']


def test_path_one_moves_to_the_low_pool_when_open_first_is_switched_off(tmp_path):
    cloud = Cloud()
    service = roles_service(tmp_path, cloud)
    service.apply({'roles': {'open_first': {'enabled': False}}}, '家人')
    reply = ask_roles(service)
    assert reply.status == 'ok' and '低池 anthropic:claude-haiku-5-5' in reply.reason


def test_path_two_sends_the_task_to_the_pool_the_advisor_recommends(tmp_path):
    cloud = Cloud(texts={'claude-haiku-5-5': ADVICE})
    reply = ask_roles(roles_service(tmp_path, cloud, route='advisor_first'))
    assert cloud.calls == ['anthropic:claude-haiku-5-5', 'anthropic:claude-sonnet-5-5']
    assert reply.status == 'ok' and reply.model == SONNET.address and reply.text == '雲端答'
    assert '路徑二' in reply.reason and '派中池' in reply.reason
    advisor_cost = Decimal('0.10') * 100 / 10**6 + Decimal('0.50') * 50 / 10**6
    sonnet_cost = Decimal('2') * 100 / 10**6 + Decimal('10') * 50 / 10**6
    assert Decimal(str(reply.cost_usd)) == advisor_cost + sonnet_cost


def test_path_two_falls_back_to_the_mid_pool_when_the_advice_is_unusable(tmp_path):
    cloud = Cloud(texts={'claude-haiku-5-5': '我覺得交給高池吧'})
    reply = ask_roles(roles_service(tmp_path, cloud, route='advisor_first'))
    assert cloud.calls == ['anthropic:claude-haiku-5-5', 'anthropic:claude-sonnet-5-5']
    assert reply.status == 'ok' and '回覆不能用（invalid_json）' in reply.reason and '派中池' in reply.reason


def test_path_two_falls_back_to_path_one_when_advisor_plus_pool_exceeds_the_ceiling(tmp_path):
    cloud = Cloud(texts={'claude-haiku-5-5': ADVICE})
    service = roles_service(tmp_path, cloud, route='advisor_first')
    request = compute.ComputeRequest('晚餐吃什麼比較清淡？')
    ceiling = float(ROLES[0].ceiling(request)) * 1.5  # 夠開源先答一次，不夠顧問＋任何一池
    reply = ask_roles(service, max_cost_usd=ceiling)
    assert cloud.calls == ['anthropic:claude-haiku-5-5']
    assert reply.status == 'ok' and '超過上限' in reply.reason and '改走路徑一' in reply.reason
    assert '開源先答（暫代：anthropic:claude-haiku-5-5）作答' in reply.reason


def test_one_model_in_two_roles_gets_separate_receipts(tmp_path):
    cloud = Cloud(texts={'claude-haiku-5-5': json.dumps({'mode': 'delegate', 'recommendations': [
        {'setting': 'low', 'tier': 'low', 'reason': '簡單'}, {'setting': 'mid', 'tier': 'mid', 'reason': '備援'}]})})
    reply = ask_roles(roles_service(tmp_path, cloud, route='advisor_first'))
    assert cloud.calls == ['anthropic:claude-haiku-5-5', 'anthropic:claude-haiku-5-5']
    assert reply.status == 'ok' and '派低池' in reply.reason


def test_console_switches_route_and_swaps_a_role_and_it_survives_a_restart(tmp_path):
    first = roles_service(tmp_path, Cloud())
    first.apply({'route': 'advisor_first', 'roles': {'open_first': {'address': FREE.address}}}, '營運')
    second = roles_service(tmp_path, Cloud())
    second.load()
    roles = {r['role']: r for r in second.settings()['roles']}
    assert second.route == 'advisor_first' and roles['open_first']['address'] == FREE.address
    assert roles['open_first']['stand_in'] is False


def test_role_changes_are_checked_before_anything_changes(tmp_path):
    service = roles_service(tmp_path, Cloud())
    bad = ({'roles': {'boss': {'enabled': True}}}, {'roles': {'high': {'address': 'openrouter:nope/nope'}}},
           {'roles': {'high': {'enabled': 'yes'}}}, {'route': 'shortcut'},
           {'spend_cap_usd': 9, 'roles': {'mid': {'colour': 'red'}}})
    for changes in bad:
        with pytest.raises(portal_compute.SettingsError):
            service.apply(changes, '營運')
    assert service.spend_cap_usd == Decimal('5') and service.route == 'open_first'


def test_old_settings_that_switched_off_a_model_switch_off_its_roles(tmp_path):
    service = roles_service(tmp_path, Cloud())
    (tmp_path / 'mrc' / 'settings.json').write_text(json.dumps(
        {'v': 1, 'spend_cap_usd': '5', 'disabled': ['anthropic:claude-haiku-5-5']}))
    service.load()
    assert service.disabled == {'open_first', 'advisor', 'low'}


def test_config_files_take_roles_or_the_old_tiers(tmp_path):
    old = tmp_path / 'old.json'
    old.write_text(json.dumps({'cloud': [{'address': FREE.address, 'tier': 'open_source', 'price': FREE.price},
                                         {'address': HAIKU.address, 'tier': 'low', 'price': HAIKU.price}]}))
    new = tmp_path / 'new.json'
    new.write_text(json.dumps({'route': 'advisor_first',
                               'cloud': [{'address': HAIKU.address, 'role': 'open_first', 'price': HAIKU.price},
                                         {'address': HAIKU.address, 'role': 'advisor', 'price': HAIKU.price}],
                               'catalog': [{'address': FREE.address, 'price': FREE.price}]}))
    legacy, current = load_config(old), load_config(new)
    assert [m.role for m in legacy.cloud] == ['open_first', 'low'] and legacy.route == 'open_first'
    assert [m.role for m in current.cloud] == ['open_first', 'advisor'] and current.route == 'advisor_first'
    assert current.cloud[0].stand_in and [m.address for m in current.catalog] == [FREE.address]


# ---- 費用不明的呼叫以上限計，不停掉全部付費派工（#112） ----

def test_an_unknown_cost_call_is_counted_at_its_worst_case_and_paid_work_goes_on(tmp_path):
    calls = []

    def flaky(request):
        calls.append(json.loads(request.read())['model'])
        if len(calls) == 1:
            raise httpx.ReadError('connection dropped mid-response')
        return httpx.Response(200, json={
            'type': 'message', 'id': f'msg_{len(calls)}', 'model': 'claude-haiku-5-5', 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': '雲端答'}], 'usage': {'input_tokens': 100, 'output_tokens': 50}})

    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter',
                            transports={'anthropic': httpx.MockTransport(flaky), 'openrouter': Cloud().transports()['openrouter']})
    request = compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0)
    first = service.handle(request, SimpleNamespace(id='0a' * 16))
    assert first.status == 'error'
    spent, unknown, pending = service._spent()
    assert unknown == 1 and pending == HAIKU.ceiling(request) and spent == pending
    second = service.handle(request, SimpleNamespace(id='0b' * 16))
    assert second.status == 'ok' and len(calls) == 2, second.reason
    reply = service.settings_reply({'v': 1, 'action': 'get'}, SimpleNamespace(id='0c' * 16, sender='家人'))
    assert reply['unknown_calls'] == 1 and Decimal(reply['unknown_worst_usd']) == pending


def test_an_unknown_cost_call_without_a_known_price_still_stops_paid_work(tmp_path):
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', transports=Cloud().transports())
    calls = tmp_path / 'mrc' / 'calls' / 'mystery'
    calls.mkdir(parents=True)
    (calls / 'intent.json').write_text(json.dumps({'call_id': 'mystery', 'url': 'https://openrouter.ai/api/v1/chat/completions',
                                                   'payload': {'model': 'openrouter:gone/model', 'max_tokens': 16,
                                                               'messages': [{'role': 'user', 'content': 'x'}]}}))
    (calls / 'response.json').write_text(json.dumps({'call_id': 'mystery', 'http_status': None, 'raw': None,
                                                     'error': 'transport_failure'}))
    reply = service.handle(compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0),
                           SimpleNamespace(id='0d' * 16))
    assert reply.status == 'refused' and '算不出上限' in reply.reason


def test_path_two_takes_the_advisors_own_answer_and_pays_once(tmp_path):
    answer = json.dumps({'mode': 'answer', 'answer': '顧問答：清淡的蒸魚', 'recommendations': [
        {'setting': 'low', 'tier': 'low', 'reason': '備援'}, {'setting': 'mid', 'tier': 'mid', 'reason': '備援'}]},
        ensure_ascii=False)
    cloud = Cloud(texts={'claude-sonnet-5-5': answer})
    roles = (ROLES[0], CloudModel(SONNET.address, 'advisor', SONNET.price, effort='medium'), HAIKU, SONNET, FABLE)
    service = build_service(None, (), roles, tmp_path / 'mrc', spend_cap_usd='5', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', transports=cloud.transports(), route='advisor_first')
    reply = ask_roles(service)
    assert cloud.calls == ['anthropic:claude-sonnet-5-5']
    assert reply.status == 'ok' and reply.model == SONNET.address and reply.text == '顧問答：清淡的蒸魚'
    assert '顧問 anthropic:claude-sonnet-5-5 自己作答' in reply.reason


# ---- 經平台傳的派工覆寫（#130，ADR 0038） ----

def routed(overrides, *, prompt='晚餐吃什麼比較清淡？', data_class='general', prefer='cloud', max_cost_usd=1.0):
    """帶 overrides 的請求；用簡單物件組，平台程式新舊版都能測（MRC 只讀這幾個欄位）。"""
    return SimpleNamespace(prompt=prompt, system='', data_class=data_class, prefer=prefer, max_cost_usd=max_cost_usd,
                           max_output_tokens=1024, overrides=overrides)


def code_of(reply):
    return getattr(reply, 'code', '') or reply.reason.rsplit('（', 1)[-1].rstrip('）')


def test_route_override_sends_one_request_down_path_two_without_changing_the_setting(tmp_path):
    cloud = Cloud(texts={'claude-haiku-5-5': ADVICE})
    service = roles_service(tmp_path, cloud)
    reply = service.handle(routed({'route': 'path2'}), SimpleNamespace(id='21' * 16))
    assert reply.status == 'ok' and '路徑二' in reply.reason and service.route == 'open_first'
    assert cloud.calls == ['anthropic:claude-haiku-5-5', 'anthropic:claude-sonnet-5-5']


def test_setting_override_answers_once_with_that_role_and_no_advisor(tmp_path):
    cloud = Cloud()
    service = roles_service(tmp_path, cloud, route='advisor_first')
    reply = service.handle(routed({'setting': 'high', 'escalation': 'off'}), SimpleNamespace(id='22' * 16))
    assert reply.status == 'ok' and reply.model == FABLE.address and '指定模型：高池' in reply.reason
    assert cloud.calls == ['anthropic:claude-fable-5-2']


def test_high_risk_puts_the_high_pool_first_when_the_advisor_delegates(tmp_path):
    cloud = Cloud(texts={'claude-haiku-5-5': ADVICE})
    reply = roles_service(tmp_path, cloud, route='advisor_first').handle(
        routed({'risk': 'high'}), SimpleNamespace(id='23' * 16))
    assert reply.status == 'ok' and reply.model == FABLE.address and '高風險，高池優先' in reply.reason


def test_max_usd_override_tightens_the_ceiling(tmp_path):
    cloud = Cloud()
    reply = roles_service(tmp_path, cloud).handle(routed({'setting': 'high', 'max_usd': '0.000001'}),
                                                  SimpleNamespace(id='24' * 16))
    assert reply.status == 'refused' and '超過上限' in reply.reason and cloud.calls == []


def test_bad_overrides_get_their_error_codes_before_any_call(tmp_path):
    cloud = Cloud()
    service = roles_service(tmp_path, cloud)
    service.apply({'roles': {'mid': {'enabled': False}}}, '營運')
    cases = [({'speed': 'fast'}, 'unsupported_override_field'), ({'risk': 'extreme'}, 'invalid_override_value'),
             ({'max_usd': '-1'}, 'invalid_override_value'), ({'setting': 'advisor'}, 'invalid_override_value'),
             ({'setting': 'mid'}, 'setting_not_in_pool'), ({'setting': 'low', 'escalation': 'auto'}, 'override_conflict'),
             ({}, 'overrides_empty'), (['route'], 'overrides_not_object')]
    for number, (overrides, code) in enumerate(cases):
        reply = service.handle(routed(overrides), SimpleNamespace(id=f'{30 + number:02d}' * 16))
        assert reply.status == 'error' and code_of(reply) == code, (overrides, reply.reason)
    assert cloud.calls == []


def test_care_cannot_be_rerouted_to_the_cloud_by_an_override(tmp_path):
    cloud = Cloud()
    service = roles_service(tmp_path, cloud)
    reply = service.handle(routed({'setting': 'low'}, data_class='care'), SimpleNamespace(id='40' * 16))
    assert reply.status == 'refused' and code_of(reply) == 'care_stays_home' and cloud.calls == []


def test_overrides_and_codes_travel_through_the_platform(link, mrc_serving):
    if 'overrides' not in compute.ComputeRequest.__dataclass_fields__:
        pytest.skip('這版平台程式還沒有 overrides（#130）')
    mrc_serving(Cloud(), local=())
    asker = link.client('mac')
    ok = compute.ask(asker, 'mrc', compute.ComputeRequest('一加一', max_cost_usd=1.0, overrides={'setting': 'mid'}),
                     timeout=20, poll=1)
    assert ok.status == 'ok' and ok.model == SONNET.address and '指定模型：中池' in ok.reason
    bad = compute.ask(asker, 'mrc', compute.ComputeRequest('一加一', max_cost_usd=1.0, overrides={'route': 'path9'}),
                      timeout=20, poll=1)
    assert bad.status == 'error' and bad.code == 'invalid_override_value'


# ---- 帶工具的對話請求與代測算力端（#130 第 4 步、#122） ----

OSS = CloudModel('openrouter:openai/gpt-oss-120b', 'open_first', {'input_per_mtok': '0.05', 'output_per_mtok': '0.25'},
                 accepted_models=('openai/gpt-oss-120b',), provider='crusoe/bf16')
TOOLS = [{'name': 'sensing_presence', 'description': '某處現在有沒有人',
          'parameters': {'type': 'object', 'properties': {'place': {'type': 'string'}}}}]
ASK_PRESENCE = [{'role': 'system', 'content': '你是家中紀錄助理'}, {'role': 'user', 'content': '玄關有人嗎？'}]


def needs_chat():
    if not hasattr(compute, 'ChatRequest'):
        pytest.skip('這版平台程式還沒有 cloudyfami.compute.chat（#130）')


class ToolCloud:
    """假的雲端廠商：最後一則是使用者就要求跑工具，最後一則是工具結果就作答。記下每次呼叫的模型與工具。"""

    def __init__(self):
        self.calls, self.tools = [], []

    def anthropic(self, request):
        body = json.loads(request.read())
        self.calls.append('anthropic:' + body['model'])
        self.tools.append([tool['name'] for tool in body.get('tools', [])])
        last = body['messages'][-1]['content']
        if isinstance(last, list) and last[0].get('type') == 'tool_result':
            content = [{'type': 'text', 'text': f'結果：{last[0]["content"]}'}]
        else:
            content = [{'type': 'tool_use', 'id': 'toolu_1', 'name': 'sensing_presence', 'input': {'place': '玄關'}}]
        return httpx.Response(200, json={'type': 'message', 'id': f'msg_{len(self.calls)}', 'model': body['model'],
                                         'stop_reason': 'tool_use', 'content': content,
                                         'usage': {'input_tokens': 100, 'output_tokens': 20}})

    def openrouter(self, request):
        body = json.loads(request.read())
        self.calls.append('openrouter:' + body['model'])
        self.tools.append([tool['function']['name'] for tool in body.get('tools', [])])
        last = body['messages'][-1]
        if last['role'] == 'tool':
            message = {'role': 'assistant', 'content': f'結果：{last["content"]}'}
        else:
            message = {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': 'call_1', 'type': 'function',
                'function': {'name': 'sensing_presence', 'arguments': '{"place": "玄關"}'}}]}
        return httpx.Response(200, json={'id': f'gen-oss{len(self.calls)}', 'model': 'openai/gpt-oss-120b',
                                         'provider': 'Crusoe', 'choices': [{'message': message, 'finish_reason': 'stop'}],
                                         'usage': {'prompt_tokens': 50, 'completion_tokens': 10, 'cost': 0.00001}})

    def transports(self):
        return {'anthropic': httpx.MockTransport(self.anthropic), 'openrouter': httpx.MockTransport(self.openrouter)}


def serve_in_background(link, name, service, stops):
    stop = threading.Event()
    thread = threading.Thread(target=portal_compute.serve, args=(link.client(name), service),
                              kwargs={'stop': stop, 'wait': 0.3}, daemon=True)
    thread.start()
    stops.append((stop, thread))


@pytest.fixture
def stops():
    running = []
    yield running
    for stop, thread in running:
        stop.set()
        thread.join(timeout=5)


def test_a_general_chat_gets_tool_calls_back_and_then_the_answer(link, tmp_path, stops):
    needs_chat()
    cloud = ToolCloud()
    mrc_service = build_service(link.client('mrc'), (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                                anthropic_key='test-anthropic', openrouter_key='test-openrouter',
                                transports=cloud.transports())
    serve_in_background(link, 'mrc', mrc_service, stops)
    asker = link.client('hca')
    first = compute.ask_chat(asker, 'mrc', compute.ChatRequest(ASK_PRESENCE, tools=TOOLS, max_cost_usd=1.0),
                             timeout=20, poll=1)
    assert first.status == 'ok' and first.model == HAIKU.address and '低池' in first.reason
    assert first.message['tool_calls'] == [{'id': 'toolu_1', 'name': 'sensing_presence', 'arguments': {'place': '玄關'}}]
    done = compute.ask_chat(asker, 'mrc', compute.ChatRequest(
        [*ASK_PRESENCE, first.message, {'role': 'tool', 'tool_call_id': 'toolu_1', 'content': '有一人'}],
        tools=TOOLS, max_cost_usd=1.0), timeout=20, poll=1)
    assert done.message == {'role': 'assistant', 'content': '結果：有一人'}
    assert cloud.tools == [['sensing_presence'], ['sensing_presence']]


def test_a_care_chat_goes_to_the_proxy_worker_never_to_mrcs_cloud(link, tmp_path, stops):
    needs_chat()
    cloud = ToolCloud()
    proxy = proxy_compute.build_proxy(link.client('proxy-compute'), (OSS,), tmp_path / 'proxy', spend_cap_usd='1',
                                      openrouter_key='test-openrouter', anthropic_key=None,
                                      transports=cloud.transports())
    serve_in_background(link, 'proxy-compute', proxy, stops)
    worker = LocalModel('proxy:openai/gpt-oss-120b', 'proxy-compute', timeout=20)
    mrc_service = build_service(link.client('mrc'), (worker,), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                                anthropic_key='test-anthropic', openrouter_key='test-openrouter',
                                transports=cloud.transports())
    serve_in_background(link, 'mrc', mrc_service, stops)
    reply = compute.ask_chat(link.client('hca'), 'mrc', compute.ChatRequest(ASK_PRESENCE, tools=TOOLS, data_class='care'),
                             timeout=30, poll=1)
    assert reply.status == 'ok' and reply.model == OSS.address and reply.cost_usd == 0.0
    assert reply.message['tool_calls'][0]['arguments'] == {'place': '玄關'}
    assert 'proxy-compute 自己記帳的花費' in reply.reason
    assert cloud.calls == ['openrouter:openai/gpt-oss-120b']  # MRC 自己的 Haiku 一次都沒被叫
    assert proxy._spent()[0] == Decimal('0.00001')


def test_the_proxy_pays_once_when_the_same_chat_is_handled_twice(tmp_path):
    needs_chat()
    cloud = ToolCloud()
    proxy = proxy_compute.build_proxy(None, (OSS,), tmp_path / 'proxy', spend_cap_usd='1',
                                      openrouter_key='test-openrouter', transports=cloud.transports())
    chat = compute.ChatRequest(ASK_PRESENCE, tools=TOOLS, data_class='care', prefer='local')
    envelope = SimpleNamespace(id='5a' * 16)
    first, second = proxy.handle_chat(chat, envelope), proxy.handle_chat(chat, envelope)
    assert first == second and first.status == 'ok' and len(cloud.calls) == 1


def test_the_proxy_has_no_per_question_cap_unless_one_is_given(tmp_path):
    needs_chat()
    chat = compute.ChatRequest(ASK_PRESENCE, tools=TOOLS, data_class='care', prefer='local')
    replies = {}
    for name, cap in (('default', proxy_compute.DEFAULT_PER_REQUEST_MAX_USD), ('tiny', '0.0001')):
        proxy = proxy_compute.build_proxy(None, (OSS,), tmp_path / name, spend_cap_usd='1', per_request_max_usd=cap,
                                          openrouter_key='test-openrouter', transports=ToolCloud().transports())
        replies[name] = proxy.handle_chat(chat, SimpleNamespace(id='5c' * 16))
    assert replies['default'].status == 'ok'
    assert replies['tiny'].status == 'refused' and '超過上限 US$0.0001' in replies['tiny'].reason


def test_chat_rules_care_without_a_home_worker_and_no_advisor_route(tmp_path):
    needs_chat()
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', transports=ToolCloud().transports())
    care = service.handle_chat(compute.ChatRequest(ASK_PRESENCE, data_class='care'), SimpleNamespace(id='5b' * 16))
    assert care.status == 'refused' and code_of(care) == 'no_home_worker'
    path2 = service.handle_chat(compute.ChatRequest(ASK_PRESENCE, max_cost_usd=1.0, overrides={'route': 'path2'}),
                                SimpleNamespace(id='5c' * 16))
    assert path2.status == 'error' and code_of(path2) == 'override_not_allowed'


def test_controls_reads_mrc_settings_through_the_platform(link, mrc_serving, tmp_path):
    from cloudyfan_jev import controls
    mrc_serving(Cloud(), local=())
    token = tmp_path / 'skill.token'
    token.write_text(link.client('skill-user')._token)  # 測試平台發的憑證；金鑰另放在自己的資料夾
    args = SimpleNamespace(portal=link.url, name='skill-user', token_file=str(token), state_dir=str(tmp_path / 'keys'),
                           to='mrc', wait=20.0)
    reply = controls.read_mrc_settings(args)
    assert reply['status'] == 'ok' and [r['role'] for r in reply['settings']['roles']][:3] == ['open_first', 'advisor', 'low']


def test_a_care_only_worker_is_skipped_for_general_requests(link, run, tmp_path):
    cloud = Cloud()
    run('scout-compute', scout_answer)
    care_only = LocalModel('scout:qwen3:4b', 'scout-compute', timeout=10, care_only=True)
    mrc(link, run, tmp_path, cloud, local=(care_only,), models=(HAIKU,))
    general = ask(link, max_cost_usd=1.0)
    assert general.status == 'ok' and general.model == HAIKU.address and cloud.calls == [HAIKU.address]
    care = ask(link, data_class='care')
    assert care.status == 'ok' and care.model == 'scout:qwen3:4b'


# ---- 作答須知與照實際廠商記錄（12-04） ----

NOTE = '你沒有上網能力；需要即時資料的題目，明說查不到，建議改問會上網的一般助理。'


def test_the_answer_note_reaches_single_questions_and_the_log_names_the_real_vendor(tmp_path, caplog):
    seen = []

    def anthropic(request):
        body = json.loads(request.read())
        seen.append(body.get('system', ''))
        return httpx.Response(200, json={'type': 'message', 'id': 'msg_n', 'model': body['model'], 'stop_reason': 'end_turn',
                                         'content': [{'type': 'text', 'text': '查不到即時天氣'}],
                                         'usage': {'input_tokens': 10, 'output_tokens': 5}})

    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', answer_note=NOTE,
                            transports={'anthropic': httpx.MockTransport(anthropic),
                                        'openrouter': httpx.MockTransport(lambda r: pytest.fail('不該連 OpenRouter'))})
    caplog.set_level('INFO', logger='cloudyfan_jev.portal_compute')
    reply = service.handle(routed(None, prompt='今天汐止會下雨嗎', max_cost_usd=1.0), SimpleNamespace(id='61' * 16))
    assert reply.status == 'ok' and seen == [NOTE]
    assert any('anthropic:claude-haiku-5-5（低池）ok' in record.message for record in caplog.records)


def test_chat_requests_keep_the_askers_own_system_prompt(tmp_path):
    needs_chat()
    cloud = ToolCloud()
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            openrouter_key='test-openrouter', answer_note=NOTE, transports=cloud.transports())
    reply = service.handle_chat(compute.ChatRequest(ASK_PRESENCE, tools=TOOLS, max_cost_usd=1.0), SimpleNamespace(id='62' * 16))
    assert reply.status == 'ok' and cloud.calls == [HAIKU.address]


def test_a_retired_models_ledger_price_keeps_its_old_unknown_receipt_bounded(tmp_path):
    """模型下架（例如 OpenRouter 不再使用）後，帳本裡它費用不明的舊收據仍以記帳用牌價計上限，不停掉付費派工。"""
    cloud = Cloud()
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            transports=cloud.transports(),
                            ledger_prices={'openrouter:gone/model': {'input_per_mtok': '1', 'output_per_mtok': '2'}})
    calls = tmp_path / 'mrc' / 'calls' / 'retired'
    calls.mkdir(parents=True)
    (calls / 'intent.json').write_text(json.dumps({'call_id': 'retired', 'url': 'https://openrouter.ai/api/v1/chat/completions',
                                                   'payload': {'model': 'openrouter:gone/model', 'max_tokens': 16,
                                                               'messages': [{'role': 'user', 'content': 'x'}]}}))
    (calls / 'response.json').write_text(json.dumps({'call_id': 'retired', 'http_status': None, 'raw': None,
                                                     'error': 'transport_failure'}))
    reply = service.handle(compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0), SimpleNamespace(id='63' * 16))
    assert reply.status == 'ok' and cloud.calls == [HAIKU.address]
    assert service._spent()[1] == 1 and service._spent()[2] > 0


# ---- 同時處理多題（#130 後續，12-04） ----

class SlowCloud(Cloud):
    """每次呼叫先等 ``delay`` 秒；記下同時在進行的最多呼叫數。"""

    def __init__(self, delay):
        super().__init__()
        self.delay, self.now, self.peak, self.lock = delay, 0, 0, threading.Lock()

    def anthropic(self, request):
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        try:
            time.sleep(self.delay)
            return super().anthropic(request)
        finally:
            with self.lock:
                self.now -= 1


def ask_together(link, names, **fields):
    results, threads = {}, []
    for name in names:
        def one(name=name):
            request = compute.ComputeRequest(f'{name} 問：一加一', prefer='cloud', max_cost_usd=1.0, **fields)
            results[name] = compute.ask(link.client(name), 'mrc', request, timeout=30, poll=1)
        threads.append(threading.Thread(target=one))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=40)
    return results


@pytest.fixture
def calm_machine(monkeypatch):
    """負載保護會在機器忙時降成一次一題；這幾項測試把負載固定為低。"""
    monkeypatch.setattr(portal_compute.os, 'getloadavg', lambda: (0.1, 0.1, 0.1))


def test_several_questions_are_answered_at_the_same_time(link, mrc_serving, calm_machine):
    cloud = SlowCloud(0.6)  # 測試平台的重交時限是 1 秒
    service = mrc_serving(cloud, local=(), models=(HAIKU,))
    service.max_concurrent = 3
    results = ask_together(link, ['甲', '乙', '丙'])
    assert [reply.status for reply in results.values()] == ['ok'] * 3
    assert cloud.peak >= 2


def test_one_at_a_time_when_set_to_one(link, mrc_serving, calm_machine):
    cloud = SlowCloud(0.3)
    service = mrc_serving(cloud, local=(), models=(HAIKU,))
    service.max_concurrent = 1
    results = ask_together(link, ['甲', '乙'])
    assert [reply.status for reply in results.values()] == ['ok'] * 2 and cloud.peak == 1


def test_simultaneous_questions_cannot_spend_past_the_cap_together(tmp_path, calm_machine):
    cloud = SlowCloud(1.0)
    request = compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0)
    ceiling = HAIKU.ceiling(request)
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd=ceiling * Decimal('1.5'),
                            anthropic_key='test-anthropic', transports=cloud.transports())
    replies = []
    threads = [threading.Thread(target=lambda number=number: replies.append(
        service.handle(request, SimpleNamespace(id=f'{70 + number:02d}' * 16)))) for number in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(reply.status for reply in replies) == ['ok', 'refused'] and len(cloud.calls) == 1
    assert 'MRC 付費額度不夠' in next(reply for reply in replies if reply.status == 'refused').reason


def test_high_machine_load_drops_to_one_question_at_a_time(tmp_path, monkeypatch):
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            transports=Cloud().transports())
    service.max_concurrent = 4
    monkeypatch.setattr(portal_compute.os, 'cpu_count', lambda: 4)
    monkeypatch.setattr(portal_compute.os, 'getloadavg', lambda: (3.0, 0, 0))
    assert service.slots() == 4
    monkeypatch.setattr(portal_compute.os, 'getloadavg', lambda: (32.0, 0, 0))
    assert service.slots() == 4  # 開發測試把機器弄忙（12-06 負載 32）時照樣同時處理
    monkeypatch.setattr(portal_compute.os, 'getloadavg', lambda: (310.0, 0, 0))
    assert service.slots() == 1


def test_max_concurrent_is_a_checked_setting_that_survives_a_restart(tmp_path):
    first = roles_service(tmp_path, Cloud())
    for bad in (0, 9, 2.5, True, '3'):
        with pytest.raises(portal_compute.SettingsError):
            first.apply({'max_concurrent': bad}, '營運')
    first.apply({'max_concurrent': 5}, '營運')
    second = roles_service(tmp_path, Cloud())
    second.load()
    assert second.max_concurrent == 5 and second.settings()['max_concurrent'] == 5


def test_a_crashed_runs_unfinished_call_still_blocks_new_paid_calls(tmp_path):
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            transports=Cloud().transports())
    leftover = tmp_path / 'mrc' / 'calls' / 'leftover'
    leftover.mkdir(parents=True)
    (leftover / 'intent.json').write_text(json.dumps({'call_id': 'leftover', 'url': 'x', 'payload': {
        'model': HAIKU.address, 'max_tokens': 16, 'messages': [{'role': 'user', 'content': 'x'}]}}))
    reply = service.handle(compute.ComputeRequest('一加一', prefer='cloud', max_cost_usd=1.0), SimpleNamespace(id='79' * 16))
    assert reply.status == 'refused' and '結果不明' in reply.reason


def _portal_takes_images():
    try:
        compute.ChatRequest([{'role': 'user', 'content': [{'type': 'text', 'text': 'x'}]}])
    except compute.ComputeError:
        return False
    return True


def test_an_image_chat_crosses_the_portal_and_bad_images_come_back_with_codes(link, tmp_path, stops):
    """ADR 0050：帶圖片的對話經平台（端對端加密）送到 MRC，再以 Anthropic 圖片內容送出；
    不合格的圖片經平台拿回固定錯誤代碼。需要放行內容串的平台版本（claude/compute-chat-images）。"""
    needs_chat()
    if not _portal_takes_images():
        pytest.skip('這個平台版本的對話內容只收文字')
    import base64 as b64
    seen = []

    def anthropic(request):
        body = json.loads(request.read())
        seen.append(body['messages'][0]['content'])
        return httpx.Response(200, json={'type': 'message', 'id': 'msg_img', 'model': body['model'],
                                         'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': '一桌年菜'}],
                                         'usage': {'input_tokens': 1600, 'output_tokens': 10}})
    mrc_service = build_service(link.client('mrc'), (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                                anthropic_key='test-anthropic', transports={'anthropic': httpx.MockTransport(anthropic)})
    serve_in_background(link, 'mrc', mrc_service, stops)
    asker = link.client('hca')
    photo = {'type': 'image', 'media_type': 'image/jpeg',
             'data': b64.b64encode(b'\xff\xd8\xff\xe0' + b'\1' * 50_000).decode()}
    ok = compute.ask_chat(asker, 'mrc', compute.ChatRequest(
        [{'role': 'user', 'content': [{'type': 'text', 'text': '這是什麼菜？'}, photo]}], max_cost_usd=0.05),
        timeout=20, poll=1)
    assert ok.status == 'ok' and ok.message['content'] == '一桌年菜'
    assert seen[0][1]['type'] == 'image' and seen[0][1]['source']['media_type'] == 'image/jpeg'
    many = compute.ask_chat(asker, 'mrc', compute.ChatRequest(
        [{'role': 'user', 'content': [photo] * 5}], max_cost_usd=0.05), timeout=20, poll=1)
    assert (many.status, many.code, many.cost_usd) == ('error', 'image_too_many', 0.0) and len(seen) == 1
