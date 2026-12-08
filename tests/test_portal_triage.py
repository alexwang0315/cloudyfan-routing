"""平台算力服務的顧問先分流（ADR 0038）：每題先由分流顧問判斷走路徑一或路徑二。全部用假的廠商，不花錢。"""
import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

# compute 要有平台程式才匯入得到；沒有時整個檔案略過
from test_portal_compute import FABLE, FREE, HAIKU, HAIKU_PRICE, SONNET, compute  # noqa: F401

from cloudyfan_jev.portal_compute import CloudModel, build_service
from cloudyfan_jev.triage import ROUTE_SYSTEM_V3

OPEN_FIRST = CloudModel('anthropic:claude-haiku-5-5', 'open_first', HAIKU_PRICE, effort='low')
ADVISOR = CloudModel('anthropic:claude-haiku-5-5', 'advisor', HAIKU_PRICE, effort='high')
TRIAGER = CloudModel('anthropic:claude-haiku-5-5', 'triage', HAIKU_PRICE, effort='xhigh')
ADVICE = json.dumps({'mode': 'delegate', 'recommendations': [
    {'setting': 'mid', 'tier': 'mid', 'reason': '需要推理'}, {'setting': 'high', 'tier': 'high', 'reason': '備援'}]})
PATH1 = json.dumps({'route': 'path1', 'reason': 'states expected outputs'})
PATH2 = json.dumps({'route': 'path2', 'reason': 'asks for a recommendation'})


class Vendor:
    """假的 Anthropic：依系統提示分辨是分流顧問、顧問還是作答，分流回覆照劇本一次一則。"""

    def __init__(self, triage=(PATH1,), advice=ADVICE):
        self.triage, self.advice, self.calls = list(triage), advice, []

    def __call__(self, request):
        body = json.loads(request.read())
        system = body.get('system')
        system = system if isinstance(system, str) else json.dumps(system)
        if 'You route incoming tasks' in system:
            kind, text = 'triage', self.triage.pop(0) if len(self.triage) > 1 else self.triage[0]
        elif 'mode' in system and 'delegate' in system:
            kind, text = 'advisor', self.advice
        else:
            kind, text = 'answer', f'{body["model"]} 答'
        self.calls.append((kind, body['model'], body))
        return httpx.Response(200, json={
            'type': 'message', 'id': f'msg_{len(self.calls)}', 'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': text}], 'usage': {'input_tokens': 100, 'output_tokens': 50}})

    def kinds(self):
        return [(kind, model) for kind, model, _ in self.calls]


def service(tmp_path, vendor, *, route='advisor_triage', roles=(OPEN_FIRST, ADVISOR, HAIKU, SONNET, FABLE, TRIAGER)):
    built = build_service(None, (), roles, tmp_path / 'mrc', spend_cap_usd='5', anthropic_key='test-anthropic',
                          transports={'anthropic': httpx.MockTransport(vendor)}, catalog=(FREE,), route=route,
                          openrouter_key='test-openrouter')
    built.settings_path = tmp_path / 'mrc' / 'settings.json'
    return built


def ask(svc, prompt='寫 add(a, b)；add(1, 2) 要回 3。', number=1, **fields):
    request = SimpleNamespace(prompt=prompt, system='', data_class='general', prefer='cloud',
                              max_cost_usd=fields.pop('max_cost_usd', 1.0), max_output_tokens=1024,
                              overrides=fields.pop('overrides', None))
    return svc.handle(request, SimpleNamespace(id=f'{number:02d}' * 16))


ONE_CALL = Decimal('0.10') * 100 / 10**6 + Decimal('0.50') * 50 / 10**6      # 假廠商每次 100 進、50 出的 Haiku 費用


def test_the_default_route_is_unchanged_and_never_asks_the_triager(tmp_path):
    vendor = Vendor()
    svc = service(tmp_path, vendor, route='open_first')
    reply = ask(svc)
    assert reply.status == 'ok' and vendor.kinds() == [('answer', 'claude-haiku-5-5')]
    assert '顧問先分流' not in reply.reason
    roles = [r['role'] for r in svc.settings()['roles']]
    assert roles[-1] == 'triage' and svc.settings()['route'] == 'open_first'


def test_a_verifiable_task_goes_down_path_one_and_the_triage_fee_is_in_the_cost(tmp_path):
    vendor = Vendor(triage=(PATH1,))
    reply = ask(service(tmp_path, vendor))
    assert vendor.kinds() == [('triage', 'claude-haiku-5-5'), ('answer', 'claude-haiku-5-5')]
    assert reply.status == 'ok' and reply.reason.startswith('顧問先分流：路徑一：開源先答（states expected outputs）')
    assert Decimal(str(reply.cost_usd)) == 2 * ONE_CALL
    triage_call = vendor.calls[0][2]
    assert triage_call['system'] == ROUTE_SYSTEM_V3 or ROUTE_SYSTEM_V3 in json.dumps(triage_call['system'])
    assert triage_call['messages'] == [{'role': 'user', 'content': '寫 add(a, b)；add(1, 2) 要回 3。'}]


def test_an_open_task_goes_down_path_two_to_the_advisor(tmp_path):
    vendor = Vendor(triage=(PATH2,))
    reply = ask(service(tmp_path, vendor), prompt='這週末該不該帶奶奶去爬山？')
    assert [kind for kind, _ in vendor.kinds()] == ['triage', 'advisor', 'answer']
    assert reply.status == 'ok' and reply.model == SONNET.address
    assert '顧問先分流：路徑二：顧問先答（asks for a recommendation）' in reply.reason and '派中池' in reply.reason
    sonnet = Decimal('2') * 100 / 10**6 + Decimal('10') * 50 / 10**6
    assert Decimal(str(reply.cost_usd)) == 2 * ONE_CALL + sonnet


def test_a_bad_reply_is_asked_again_once(tmp_path):
    vendor = Vendor(triage=('我直接幫你寫程式：def add...', PATH1))
    reply = ask(service(tmp_path, vendor))
    assert [kind for kind, _ in vendor.kinds()] == ['triage', 'triage', 'answer']
    assert reply.status == 'ok' and reply.reason.startswith('顧問先分流（重問一次後）：路徑一')
    assert Decimal(str(reply.cost_usd)) == 3 * ONE_CALL


def test_two_bad_replies_send_the_task_down_path_two(tmp_path):
    vendor = Vendor(triage=('不知道', '{"route": "path3"}'))
    reply = ask(service(tmp_path, vendor))
    assert [kind for kind, _ in vendor.kinds()] == ['triage', 'triage', 'advisor', 'answer']
    assert '兩次都沒有給出可用的判斷，依規則走路徑二' in reply.reason and '路徑二' in reply.reason


def test_the_askers_route_override_skips_the_triager(tmp_path):
    vendor = Vendor(triage=(PATH2,))
    reply = ask(service(tmp_path, vendor), overrides={'route': 'path1'})
    assert vendor.kinds() == [('answer', 'claude-haiku-5-5')]
    assert '提問者指定路徑一：開源先答，不經分流顧問' in reply.reason
    vendor = Vendor(triage=(PATH1,))
    reply = ask(service(tmp_path / 'b', vendor), overrides={'route': 'path2'}, number=2)
    assert [kind for kind, _ in vendor.kinds()] == ['advisor', 'answer']
    assert reply.reason.startswith('提問者指定路徑二：顧問先答，不經分流顧問；路徑二')


def test_without_a_triager_the_task_goes_down_path_two(tmp_path):
    vendor = Vendor()
    reply = ask(service(tmp_path, vendor, roles=(OPEN_FIRST, ADVISOR, HAIKU, SONNET, FABLE)))
    assert [kind for kind, _ in vendor.kinds()] == ['advisor', 'answer']
    assert '分流顧問沒有指定模型或已關閉，依規則走路徑二' in reply.reason


def test_a_ceiling_too_small_for_two_triage_calls_skips_triage(tmp_path):
    vendor = Vendor()
    svc = service(tmp_path, vendor)
    one = OPEN_FIRST.ceiling(SimpleNamespace(system='', prompt='寫 add(a, b)；add(1, 2) 要回 3。', max_output_tokens=1024))
    reply = ask(svc, max_cost_usd=float(one) * 1.2)            # 夠開源先答一次，不夠分流兩次
    assert ('triage', 'claude-haiku-5-5') not in vendor.kinds()
    assert '不分流、依規則走路徑二' in reply.reason and reply.status == 'ok'


def test_chat_requests_are_not_triaged(tmp_path):
    vendor = Vendor(triage=(PATH2,))
    chat = SimpleNamespace(messages=[{'role': 'user', 'content': '你好'}], tools=[], data_class='general',
                           prefer='cloud', max_cost_usd=1.0, max_output_tokens=300, overrides=None)
    reply = service(tmp_path, vendor).handle_chat(chat, SimpleNamespace(id='09' * 16))
    assert reply.status == 'ok' and [kind for kind, _ in vendor.kinds()] == ['answer']


def test_the_console_turns_triage_on_and_it_survives_a_restart(tmp_path):
    first = service(tmp_path, Vendor(), route='open_first')
    first.apply({'route': 'advisor_triage'}, '營運')
    second = service(tmp_path, Vendor(), route='open_first')
    second.load()
    assert second.route == 'advisor_triage'
    assert {r['route'] for r in second.settings()['routes']} == {'open_first', 'advisor_first', 'advisor_triage'}
    second.apply({'roles': {'triage': {'enabled': False}}}, '營運')
    assert 'triage' not in second._slots()
    with pytest.raises(Exception):
        second.apply({'route': 'triage_everything'}, '營運')
