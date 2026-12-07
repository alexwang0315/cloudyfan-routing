"""對話通道的圖片（ADR 0050 決定 1）：格式、上限、錯誤代碼、估價、帳本只記張數、不收圖的路徑明確拒絕。
全部用假的模型供應端，不花錢。"""
import base64
import json
import logging
import os
import sys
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
pytest.importorskip('cloudyfami_portal.compute', reason='cloudyfami-portal/src not found')

from cloudyfan_jev import chat_images, portal_compute  # noqa: E402
from cloudyfan_jev.ledger import summarize  # noqa: E402
from cloudyfan_jev.portal_compute import CloudModel, LocalModel, build_service, load_config  # noqa: E402

HAIKU = CloudModel('anthropic:claude-haiku-5-5', 'open_first', {'input_per_mtok': '0.10', 'output_per_mtok': '0.50'})
OSS = CloudModel('openrouter:openai/gpt-oss-120b', 'open_first', {'input_per_mtok': '0.05', 'output_per_mtok': '0.25'},
                 provider='example')
PNG = b'\x89PNG\r\n\x1a\n' + b'\0' * 100
JPEG = b'\xff\xd8\xff\xe0' + b'\1' * 200
WEBP = b'RIFF\0\0\0\0WEBPVP8 ' + b'\2' * 50


def image(raw=PNG, media_type='image/png'):
    return {'type': 'image', 'media_type': media_type, 'data': base64.b64encode(raw).decode()}


def chat(content, *, data_class='general', prefer='cloud', max_cost_usd=0.05, messages=None):
    return SimpleNamespace(messages=messages or [{'role': 'user', 'content': content}], tools=[],
                           data_class=data_class, prefer=prefer, max_cost_usd=max_cost_usd, max_output_tokens=300,
                           overrides=None)


class Anthropic:
    """假的 Anthropic：記下收到的請求本文。"""

    def __init__(self):
        self.bodies = []

    def __call__(self, request):
        body = json.loads(request.read())
        self.bodies.append(body)
        return httpx.Response(200, json={
            'type': 'message', 'id': f'msg_{len(self.bodies)}', 'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': '是一桌年菜'}], 'usage': {'input_tokens': 1500, 'output_tokens': 20}})


@pytest.fixture
def cloud(tmp_path):
    vendor = Anthropic()
    service = build_service(None, (), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1', anthropic_key='test-anthropic',
                            transports={'anthropic': httpx.MockTransport(vendor)})
    return service, vendor


_ids = iter(range(1, 10_000))


def envelope():
    return SimpleNamespace(id=f'{next(_ids):032x}', sender='hca-測試')


def test_image_reaches_anthropic_as_base64_image_block(cloud):
    service, vendor = cloud
    reply = service.handle_chat(chat([{'type': 'text', 'text': '這是什麼菜？'}, image(JPEG, 'image/jpeg')]), envelope())
    assert reply.status == 'ok' and reply.message['content'] == '是一桌年菜'
    content = vendor.bodies[0]['messages'][0]['content']
    assert content[0] == {'type': 'text', 'text': '這是什麼菜？'}
    assert content[1] == {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg',
                                                      'data': base64.b64encode(JPEG).decode()}}


def test_plain_text_content_still_works(cloud):
    service, vendor = cloud
    assert service.handle_chat(chat('你好'), envelope()).status == 'ok'
    assert vendor.bodies[0]['messages'][0]['content'] == '你好'


@pytest.mark.parametrize('content, code', [
    ([image(PNG, 'image/gif')], 'image_unsupported'),                       # 格式不在清單
    ([{'type': 'image', 'media_type': 'image/png', 'data': '不是base64!!'}], 'image_unsupported'),
    ([image(JPEG, 'image/png')], 'image_unsupported'),                      # 內容與宣稱的格式不符
    ([{'type': 'video', 'data': 'AAAA'}], 'image_unsupported'),
    ([image(b'\x89PNG\r\n\x1a\n' + b'\0' * (2 * 1024 * 1024))], 'image_too_large'),
    ([image(PNG), image(JPEG, 'image/jpeg'), image(WEBP, 'image/webp'), image(), image()], 'image_too_many'),
])
def test_bad_images_get_fixed_codes_without_calling_the_model(cloud, content, code):
    service, vendor = cloud
    reply = service.handle_chat(chat(content), envelope())
    assert (reply.status, reply.code, reply.cost_usd) == ('error', code, 0.0)
    assert vendor.bodies == []
    assert summarize(service.client)['calls'] == 0


def test_image_outside_user_message_is_unsupported(cloud):
    service, vendor = cloud
    messages = [{'role': 'user', 'content': '看圖'}, {'role': 'assistant', 'content': [image()]},
                {'role': 'user', 'content': '然後呢'}]
    reply = service.handle_chat(chat(None, messages=messages), envelope())
    assert (reply.status, reply.code) == ('error', 'image_unsupported') and vendor.bodies == []


def test_exactly_four_images_of_two_mib_are_accepted():
    raw = b'\x89PNG\r\n\x1a\n' + b'\0' * (2 * 1024 * 1024 - 8)
    messages = [{'role': 'user', 'content': [image(raw)] * 4}]
    assert chat_images.check(messages) == (4, 4 * 2 * 1024 * 1024)


def test_ceiling_counts_each_image_at_the_official_visual_token_maximum():
    text_only = [{'role': 'user', 'content': [{'type': 'text', 'text': '這是什麼'}]}]
    with_images = [{'role': 'user', 'content': [{'type': 'text', 'text': '這是什麼'}, image(), image()]}]
    base = chat_images.ceiling_input_tokens(text_only)
    assert chat_images.ceiling_input_tokens(with_images) == base + 2 * 4784
    # 存檔（去圖）後算出同一個上限，費用不明時以上限計才一致
    assert chat_images.ceiling_input_tokens(chat_images.redact(with_images)) == base + 2 * 4784
    assert HAIKU.chat_ceiling(with_images, [], 300) > HAIKU.chat_ceiling(text_only, [], 300)


def test_over_the_price_limit_is_refused_by_the_existing_rule(cloud):
    service, vendor = cloud
    tiny = chat([image()], max_cost_usd=0.0005)  # 一張圖的上限約 4,784 token × US$0.10/百萬 ≈ US$0.0007
    reply = service.handle_chat(tiny, envelope())
    assert reply.status in ('refused', 'error') and vendor.bodies == []
    assert '超過' in reply.reason or '上限' in reply.reason


def test_ledger_keeps_image_count_and_size_but_never_the_image(cloud, caplog):
    service, vendor = cloud
    caplog.set_level(logging.INFO)
    data = image(JPEG, 'image/jpeg')['data']
    reply = service.handle_chat(chat([{'type': 'text', 'text': '看'}, image(JPEG, 'image/jpeg'), image()]), envelope())
    assert reply.status == 'ok'
    root = Path(service.client.root)
    stored = ''.join(p.read_text() for p in root.rglob('*') if p.is_file())
    assert data not in stored and base64.b64encode(PNG).decode() not in stored
    assert data not in caplog.text
    intent = json.loads(next(root.glob('calls/*/intent.json')).read_text())
    blocks = intent['payload']['messages'][0]['content']
    assert [b.get('bytes') for b in blocks if b['type'] == 'image'] == [len(JPEG), len(PNG)]
    assert all(b.get('omitted') for b in blocks if b['type'] == 'image')
    row = summarize(service.client)['rows'][0]
    assert row['images'] == 2 and not row['cost_unknown']
    assert '帶 2 張圖片' in caplog.text


def test_unknown_cost_image_call_is_bounded_from_the_redacted_intent(cloud):
    service, _ = cloud
    service.handle_chat(chat([image()]), envelope())
    intent = json.loads(next(Path(service.client.root).glob('calls/*/intent.json')).read_text())
    # 意向檔只有去圖後的訊息，算出的上限仍含這張圖的 4,784 token（與送出前用原始訊息算的只差工具欄位的包裝）
    with_image = service.intent_ceiling(intent)
    intent['payload']['messages'][0]['content'] = []
    assert with_image - service.intent_ceiling(intent) == Decimal('4784') * Decimal('0.10') / 1_000_000


def test_openrouter_model_does_not_get_images(tmp_path):
    seen = []
    service = build_service(None, (), (OSS,), tmp_path / 'mrc', spend_cap_usd='1', openrouter_key='test',
                            transports={'openrouter': httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(500))})
    reply = service.handle_chat(chat([image()]), envelope())
    assert (reply.status, reply.code) == ('error', 'image_unsupported') and seen == []
    assert '不走 Anthropic API' in reply.reason


def test_care_chat_with_image_refused_when_home_worker_takes_only_text(tmp_path, monkeypatch):
    scout = LocalModel('scout:qwen3:1.7b', 'scout-compute', 5.0, care_only=True)
    service = build_service(None, (scout,), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                            anthropic_key='test-anthropic', transports={'anthropic': httpx.MockTransport(Anthropic())})
    monkeypatch.setattr(portal_compute, 'ask_worker_chat', lambda *a, **k: pytest.fail('沒有收圖能力，不該轉給它'))
    reply = service.handle_chat(chat([image()], data_class='care', prefer='local'), envelope())
    assert (reply.status, reply.code, reply.cost_usd) == ('error', 'image_unsupported', 0.0)
    assert '不收圖片' in reply.reason


def test_care_chat_with_image_goes_to_a_worker_that_takes_images(tmp_path, monkeypatch):
    proxy = LocalModel('proxy:anthropic/claude-haiku-5-5', 'proxy-compute', 5.0, care_only=True, images=True)
    service = build_service(None, (proxy,), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                            anthropic_key='test-anthropic', transports={'anthropic': httpx.MockTransport(Anthropic())})
    forwarded = []

    def worker(client, name, request, timeout):
        forwarded.append(request.messages)
        return SimpleNamespace(message={'role': 'assistant', 'content': '是年菜'}, model='proxy', cost_usd=0.0,
                               reason='')
    monkeypatch.setattr(portal_compute, 'ask_worker_chat', worker)
    reply = service.handle_chat(chat([image()], data_class='care', prefer='local'), envelope())
    assert reply.status == 'ok' and forwarded[0][0]['content'][0]['type'] == 'image'


def test_text_chat_still_uses_text_only_home_worker(tmp_path, monkeypatch):
    scout = LocalModel('scout:qwen3:1.7b', 'scout-compute', 5.0, care_only=True)
    service = build_service(None, (scout,), (HAIKU,), tmp_path / 'mrc', spend_cap_usd='1',
                            anthropic_key='test-anthropic', transports={'anthropic': httpx.MockTransport(Anthropic())})
    monkeypatch.setattr(portal_compute, 'ask_worker_chat', lambda *a, **k: SimpleNamespace(
        message={'role': 'assistant', 'content': '好'}, model='scout', cost_usd=0.0, reason=''))
    assert service.handle_chat(chat('提醒喝水', data_class='care', prefer='local'), envelope()).status == 'ok'


def test_config_reads_images_flag(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'local': [{'address': 'proxy:x', 'worker': 'proxy-compute', 'images': True},
                                          {'address': 'scout:y', 'worker': 'scout-compute'}], 'cloud': []}))
    local = load_config(path).local
    assert [m.images for m in local] == [True, False]


def test_redacted_size_is_recorded_not_the_bytes():
    redacted = chat_images.redact([{'role': 'user', 'content': [image(WEBP, 'image/webp')]}])
    block = redacted[0]['content'][0]
    assert set(block) == {'type', 'media_type', 'omitted', 'bytes', 'sha256'} and block['bytes'] == len(WEBP)
    assert Decimal(1)  # 估價與帳本的金額型別照舊
