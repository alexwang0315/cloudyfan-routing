import httpx
import pytest

from cloudyfan_jev.client import CHAT, Client, UnresolvedCallsError
from cloudyfan_jev.ledger import summarize


def test_partial_and_completed_intents_all_counted(tmp_path):
    requests = []
    def handler(req):
        requests.append(req)
        if len(requests) == 2:
            raise KeyboardInterrupt()
        return httpx.Response(200, json={'id': 'gen-first', 'model': 'example/model',
            'provider': 'Example', 'usage': {'cost': .01}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        api = Client(http, 'mock-only', tmp_path)
        api.call('completed', CHAT, {})
        with pytest.raises(KeyboardInterrupt): api.call('interrupted', CHAT, {})
        result = summarize(api)
    assert result['calls'] == 2 and result['unknown_calls'] == 1
    assert result['known_unique_cost_usd'] == '0.01' and result['total_api_usd'] is None
    assert 'raw' not in str(result) and 'mock-only' not in str(result)


@pytest.mark.parametrize('ids', [('a', 'b'), ('z-original', 'a-duplicate')])
def test_duplicate_generation_is_unresolved_not_double_charged(tmp_path, ids):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'id': 'gen-duplicate', 'usage': {'cost': .01}}))) as http:
        api = Client(http, 'mock-only', tmp_path)
        api.call(ids[0], CHAT, {})
        api.call(ids[1], CHAT, {})
        result = summarize(api)
    assert result['known_unique_cost_usd'] == '0.01'
    assert result['total_api_usd'] is None and result['unknown_calls'] == 1


def test_empty_ledger_cost_zero_without_network(tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail('Unexpected request'))) as http:
        result = summarize(Client(http, 'mock-only', tmp_path))
    assert result['total_api_usd'] == '0' and result['calls'] == 0


def test_cached_receipts_follow_new_evidence_files(tmp_path):
    """收據摘要有快取（MRC 延遲修正）：同一目錄新增核帳收據後，帳本與「未結呼叫」防線要立刻看到新結果。"""
    def handler(req):
        if req.method == 'GET':
            return httpx.Response(200, json={'data': {'id': 'gen-late', 'total_cost': .02, 'model': 'example/model'}})
        return httpx.Response(200, json={'id': 'gen-late', 'model': 'example/model'})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        api = Client(http, 'mock-only', tmp_path)
        api.call('late', CHAT, {})
        before = summarize(api)
        assert before['unknown_calls'] == 1 and before['known_unique_cost_usd'] == '0'
        with pytest.raises(UnresolvedCallsError):
            api.call('next', CHAT, {})
        api.reconcile('late')
        after = summarize(api)
        assert after['unknown_calls'] == 0 and after['known_unique_cost_usd'] == '0.02'
        api.call('next', CHAT, {})  # 核帳後不再擋
        assert summarize(api)['calls'] == 2


def test_cached_receipts_skip_rereading_unchanged_calls(tmp_path, monkeypatch):
    """沒變動的收據不重讀：第二次算帳本不開任何收據檔。"""
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'id': 'gen-one', 'usage': {'cost': .01}}))) as http:
        api = Client(http, 'mock-only', tmp_path)
        api.call('one', CHAT, {})
        first = summarize(api)
        import cloudyfan_jev.client as client_module
        monkeypatch.setattr(client_module, '_read', lambda path: pytest.fail(f'reread {path}'))
        monkeypatch.setattr(api, '_load', lambda directory: pytest.fail(f'reread {directory}'))
        assert summarize(api) == first
        api._assert_resolved()


def test_rewritten_receipt_in_place_is_reread(tmp_path):
    """原地改寫 response.json（目錄修改時間不變）後，帳本不可沿用快取裡的舊結果。"""
    import json, os
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'id': 'gen-one', 'usage': {'cost': .01}}))) as http:
        api = Client(http, 'mock-only', tmp_path)
        api.call('one', CHAT, {})
        assert summarize(api)['known_unique_cost_usd'] == '0.01'
        path = tmp_path / 'calls/one/response.json'
        directory_time = os.stat(path.parent).st_mtime_ns
        record = json.loads(path.read_text())
        record['raw'] = json.dumps({'id': 'gen-one', 'usage': {'cost': .03}})
        path.chmod(0o600); path.write_text(json.dumps(record))
        os.utime(path.parent, ns=(directory_time, directory_time))
        assert summarize(api)['known_unique_cost_usd'] == '0.03'
