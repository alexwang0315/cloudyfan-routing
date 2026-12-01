"""MRC 經 Cloudyfami 平台提供算力（ADR 0039、0040；格式見 cloudyfami-portal 的 docs/compute.md）。

白話：MRC 在平台上當一個叫 ``mrc`` 的客戶端，收到算力請求就依規則挑模型、算完用回覆送回去。
可挑的模型有兩種：

- **本機算力端**：在家裡跑的模型，例如 Scout 上的 Ollama。它也是平台上的一個客戶端
  （例如 ``scout-compute``），MRC 用 ``compute.ask`` 把題目轉過去。不收費；照護資料只能交給它。
- **雲端模型**：照 ADR 0037 的「廠商:模型」寫法，經 ``Client``＋``VendorTransport`` 送出，
  留收據、照用量記帳。

派工規則（任何一條不符就不派）：

1. ``data_class`` 為 ``care`` 或 ``prefer`` 為 ``local``：只派本機算力端（ADR 0003）。沒有、或都沒回應，
   就回 ``refused`` 並說明，絕不改送雲端。
2. ``max_cost_usd`` 是這一題的上限：模型的最壞花費（牌價 × token 上限，見 ``pilot_bounds``）超過就不派；
   0 表示只能用不花錢的模型。
3. MRC 自己另有付費總額度（``spend_cap_usd``，預設 0＝完全不用付費模型）：帳本已知花費＋這一題的最壞花費
   超過就不派；帳本有費用不明的呼叫時也不派（``Client`` 本身也會擋）。
4. 付費呼叫一題最多一次：送出後不管成敗都不再換下一個付費模型（不自動付費重試）。

挑選順序：``auto`` 先本機、再雲端；``cloud`` 先雲端、再本機。雲端依層級（開源→低→中→高）、同層依最壞花費
由低到高。這是「開源先答」慣例的單次版本；依題目難易分流（ADR 0038 顧問先分流）尚未接上。

``cloudyfami_portal`` 不是 MRC 的套件相依；用到時才匯入，請把 ``cloudyfami-portal/src`` 放進 ``PYTHONPATH``。
"""
import argparse
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path

import httpx

from .client import CHAT, Client, UnresolvedCallsError, usage
from .ledger import summarize
from .pilot_bounds import ListPriceBounds
from .receipt_store import _encoded
from .vendors import ANTHROPIC, OPENROUTER, AnthropicVendor, VendorTransport, split_address

TIERS = ('open_source', 'low', 'mid', 'high')
_TIER_ORDER = {tier: index for index, tier in enumerate(TIERS)}
HOME_COST_BASIS = 'home_compute_no_charge'
log = logging.getLogger(__name__)


def portal():
    """回傳 ``cloudyfami_portal.compute``；沒裝時說清楚要怎麼補。"""
    try:
        from cloudyfami_portal import compute
    except ImportError as error:
        raise RuntimeError('需要 cloudyfami_portal：把 cloudyfami-portal/src 加進 PYTHONPATH') from error
    return compute


class LocalUnavailable(RuntimeError):
    """本機算力端沒有給出答案（逾時、出錯或拒答）。訊息是給提問者看的白話原因。"""


@dataclass(frozen=True)
class LocalModel:
    """在家裡跑的模型，透過平台上的算力端 ``worker`` 使用。``address`` 如 ``scout:qwen3:4b``。"""
    address: str
    worker: str
    timeout: float = 120.0


@dataclass(frozen=True)
class CloudModel:
    """雲端模型。``price`` 是每百萬 token 牌價（``input_per_mtok``／``output_per_mtok``，可含長上下文價），
    全為 0 表示不花錢。``accepted_models`` 是廠商回報時可接受的名稱（OpenRouter 回報不含前綴的名稱）。
    ``provider`` 是 OpenRouter 供應商代號，給了就固定不換，牌價才成立。"""
    address: str
    tier: str
    price: dict
    accepted_models: tuple = ()
    provider: str | None = None
    effort: str | None = None

    def __post_init__(self):
        if self.tier not in TIERS:
            raise ValueError('tier must be one of ' + ', '.join(TIERS))
        object.__setattr__(self, 'price', dict(self.price))
        object.__setattr__(self, 'accepted_models', tuple(self.accepted_models))

    def messages(self, request):
        return ([{'role': 'system', 'content': request.system}] if request.system else []) + [
            {'role': 'user', 'content': request.prompt}]

    def ceiling(self, request):
        """這一題的最壞花費：牌價 ×（訊息位元組＋餘裕）＋牌價 × 輸出上限。"""
        bounds = ListPriceBounds({self.address: self.price}, max_input_bytes=len(_encoded(self.messages(request))),
                                 max_output_tokens=request.max_output_tokens)
        return Decimal(bounds.ceiling(self.address))

    def payload(self, request):
        payload = {'model': self.address, 'messages': self.messages(request),
                   'max_tokens': request.max_output_tokens}
        if self.provider:
            payload['provider'] = {'only': [self.provider], 'allow_fallbacks': False}
        if self.effort:
            payload['reasoning'] = {'effort': self.effort}
        return payload


def ask_worker(portal_client, worker, request, timeout):
    """把題目轉給本機算力端並等回覆；只有 ``ok`` 才回傳，其他情形丟 ``LocalUnavailable``。

    轉過去的題目一律 ``prefer=local``、``max_cost_usd=0``：本機算力端不收費，也不該再往外送。
    逾時後才到的回覆會留在 MRC 的收件匣，``serve`` 收到時當成非請求訊息回條略過。"""
    compute = portal()
    forwarded = compute.ComputeRequest(request.prompt, system=request.system, data_class=request.data_class,
                                       prefer='local', max_cost_usd=0.0,
                                       max_output_tokens=request.max_output_tokens)
    try:
        reply = compute.ask(portal_client, worker, forwarded, timeout=timeout, poll=min(20.0, timeout))
    except TimeoutError:
        raise LocalUnavailable(f'本機算力端 {worker} 在 {timeout:g} 秒內沒有回覆') from None
    if reply.status != 'ok':
        raise LocalUnavailable(f'本機算力端 {worker} 回覆 {reply.status}：{reply.reason or "沒有說明"}')
    return reply


@dataclass
class ComputeService:
    """平台客戶端 ``mrc`` 的處理函式：``compute.serve(client, service.handle)``。

    ``client`` 是雲端用的 ``Client``（沒有雲端模型時可為 None）；收據放在它的根目錄，呼叫代號由
    請求代號與模型算出，所以平台重交同一題時直接讀回收據，不會再付一次。"""
    portal_client: object
    local: tuple = ()
    cloud: tuple = ()
    client: Client | None = None
    spend_cap_usd: Decimal = Decimal(0)

    def __post_init__(self):
        self.local, self.cloud = tuple(self.local), tuple(self.cloud)
        self.spend_cap_usd = Decimal(str(self.spend_cap_usd))
        if self.spend_cap_usd < 0:
            raise ValueError('spend_cap_usd must be 0 or more')
        if self.cloud and self.client is None:
            raise ValueError('cloud models need a Client')

    def handle(self, request, envelope):
        compute = portal()
        reply = lambda status, **fields: compute.ComputeReply(envelope.id, status, **fields)  # noqa: E731
        home_only = request.data_class == 'care' or request.prefer == 'local'
        why_home = ('照護資料只能交給在家裡跑的模型（ADR 0003）' if request.data_class == 'care'
                    else '提問者指定只用本機模型')
        if home_only and not self.local:
            return reply('refused', reason=why_home + '，但目前沒有可用的本機算力端')
        candidates, skipped = self._candidates(request, home_only)
        if not candidates:
            return reply('refused', reason='沒有符合規則的模型：' + '；'.join(skipped))
        failures, attempted = [], False
        for candidate in candidates:
            if isinstance(candidate, LocalModel):
                attempted = True
                try:
                    answer = ask_worker(self.portal_client, candidate.worker, request, candidate.timeout)
                except LocalUnavailable as error:
                    failures.append(str(error))
                    continue
                if answer.cost_usd:
                    log.warning('local worker %s reported cost %s; recorded as 0', candidate.worker,
                                answer.cost_usd)
                return reply('ok', text=answer.text, model=answer.model or candidate.address, cost_usd=0.0)
            model, ceiling = candidate
            blocked = self._spend_blocked(ceiling) if ceiling > 0 else None
            if blocked:
                failures.append(blocked)
                continue
            outcome = self._ask_cloud(model, ceiling, request, envelope.id)
            if outcome is None:
                failures.append(f'{model.address} 有一筆呼叫結果不明，MRC 暫停付費派工直到核帳')
                continue
            attempted = True
            status, fields = outcome
            if status == 'ok' or ceiling > 0:  # 付費呼叫送出後不換下一個付費模型
                return reply(status, **fields)
            failures.append(fields['reason'])
        if home_only:
            return reply('refused', reason=why_home + '，不改送雲端；' + '；'.join(failures))
        return reply('error' if attempted else 'refused', reason='；'.join(failures))

    def _candidates(self, request, home_only):
        """依規則排好可派的模型；回傳（候選清單, 被排除的原因）。雲端候選是（模型, 最壞花費）。"""
        if home_only:
            return list(self.local), []
        limit = Decimal(str(request.max_cost_usd))
        cloud, skipped = [], []
        for model in self.cloud:
            ceiling = model.ceiling(request)
            if ceiling > limit:
                skipped.append(f'{model.address} 這題最多可能花 US${ceiling:.6f}，超過上限 US${limit}'
                               if limit else f'{model.address} 要付費，但這題的費用上限是 0')
                continue
            cloud.append((model, ceiling))
        cloud.sort(key=lambda item: (_TIER_ORDER[item[0].tier], item[1]))
        if not self.local:
            skipped.append('沒有本機算力端')
        if not self.cloud:
            skipped.append('沒有設定雲端模型')
        ordered = cloud + list(self.local) if request.prefer == 'cloud' else list(self.local) + cloud
        return ordered, skipped

    def _spend_blocked(self, ceiling):
        """MRC 自己的付費總額度：已知花費＋最壞花費不得超過；有費用不明的呼叫就不再付費。"""
        if self.spend_cap_usd <= 0:
            return 'MRC 沒有付費額度（spend_cap_usd 為 0），不使用付費模型'
        ledger = summarize(self.client)
        if ledger['unknown_calls']:
            return 'MRC 帳本有費用不明的呼叫，暫停付費派工直到核帳'
        spent = Decimal(ledger['known_unique_cost_usd'])
        if spent + ceiling > self.spend_cap_usd:
            return (f'MRC 付費額度不夠：已花 US${spent}，這題最多 US${ceiling:.6f}，'
                    f'總額度 US${self.spend_cap_usd}')
        return None

    def _ask_cloud(self, model, ceiling, request, request_id):
        """送一次雲端呼叫。回傳（狀態, 回覆欄位）；被 Client 的未結呼叫防線擋下（沒送出）時回傳 None。"""
        digest = hashlib.sha256(model.address.encode()).hexdigest()[:12]
        try:
            record = self.client.call(f'{request_id}.{digest}', CHAT, model.payload(request))
        except UnresolvedCallsError:
            return None
        info = usage(record)
        cost = None if info['cost_usd'] is None else Decimal(info['cost_usd'])
        fields = {'model': model.address, 'cost_usd': float(ceiling if cost is None else cost)}
        note = '' if cost is not None else f'實際費用未知，先以上限 US${ceiling:.6f} 計；核帳前 MRC 不再付費派工'
        if record.get('not_dispatched'):
            return 'error', {**fields, 'cost_usd': 0.0, 'reason': f'{model.address} 沒有送出：{record.get("error")}'}
        try:
            data = json.loads(record['raw']) if record.get('http_status') == 200 else None
            text = data['choices'][0]['message']['content'] if data else None
        except (TypeError, ValueError, KeyError, IndexError):
            text = None
        if text is None:
            return 'error', {**fields, 'reason': '；'.join(filter(None, [
                f'{model.address} 沒有給出答案（HTTP {record.get("http_status")}）', note]))}
        accepted = {model.address, *model.accepted_models}
        if info['model'] not in accepted:
            return 'error', {**fields, 'reason': '；'.join(filter(None, [
                f'回答的模型是 {info["model"]}，不是派工的 {model.address}，不採用', note]))}
        return 'ok', {**fields, 'text': text, 'reason': note}


class PortalWorkerVendor:
    """本機算力端廠商（例如 ``scout:qwen3:4b``），掛在 ``VendorTransport`` 上讓既有的路由也能派工給它。

    ``workers`` 是 ``{模型: 平台上的算力端名稱}``。只接受「系統提示＋一則使用者訊息」，不支援工具。
    不收費：``usage.cost`` 記 0，``cost_basis`` 標明是在家裡算的。"""

    def __init__(self, portal_client, workers, *, name='scout', timeout=120.0):
        self.portal_client, self.workers = portal_client, dict(workers)
        self.name, self.provider_name, self.timeout = name, name, timeout

    def descriptor(self):
        return {'vendor': self.name, 'workers': dict(sorted(self.workers.items())), 'timeout': self.timeout,
                'execution': 'home'}

    @staticmethod
    def _json(status, body):
        return httpx.Response(status, content=json.dumps(body, ensure_ascii=False).encode(),
                              headers={'content-type': 'application/json'})

    def _failure(self, status, message, digest):
        return self._json(status, {'id': f'gen-{self.name}-err-{digest}', 'provider': self.provider_name,
                                   'error': {'code': status, 'message': message},
                                   'usage': {'cost': '0', 'cost_basis': HOME_COST_BASIS}})

    def handle(self, payload, model, address):
        digest = hashlib.sha256(_encoded(payload)).hexdigest()[:24]
        worker = self.workers.get(model)
        if worker is None:
            return self._failure(400, 'vendor_model_not_registered', digest)
        messages = list(payload.get('messages') or [])
        system = []
        while messages and messages[0].get('role') == 'system':
            system.append(messages.pop(0).get('content'))
        if payload.get('tools') or len(messages) != 1 or messages[0].get('role') != 'user' \
                or not all(isinstance(text, str) for text in [*system, messages[0].get('content')]):
            return self._failure(400, 'unsupported_conversation_shape', digest)
        compute = portal()
        try:
            request = compute.ComputeRequest(messages[0]['content'], system='\n\n'.join(system),
                                             max_output_tokens=payload.get('max_tokens') or 1024)
        except compute.ComputeError:
            return self._failure(400, 'invalid_request', digest)
        try:
            reply = ask_worker(self.portal_client, worker, request, self.timeout)
        except LocalUnavailable as error:
            log.info('%s', error)
            return self._failure(504, 'home_worker_unavailable', digest)
        return self._json(200, {
            'id': f'gen-{self.name}-{reply.request}', 'provider': self.provider_name,
            'model': address if reply.model in ('', address) else reply.model,
            'choices': [{'message': {'role': 'assistant', 'content': reply.text}, 'finish_reason': 'stop'}],
            'usage': {'cost': '0', 'cost_basis': HOME_COST_BASIS}})


class _NoOpenRouter(httpx.BaseTransport):
    """沒有給 OpenRouter 金鑰時的預設通道：一律拒絕，不對外連線。"""

    def handle_request(self, request):
        return httpx.Response(400, json={'error': {'code': 400, 'message': 'openrouter_not_configured'}})


def load_config(path):
    """讀設定檔，回傳（本機模型, 雲端模型）。格式見 docs/portal-compute.md。"""
    data = json.loads(Path(path).read_text())
    local = tuple(LocalModel(item['address'], item['worker'], float(item.get('timeout', 120)))
                  for item in data.get('local', []))
    cloud = tuple(CloudModel(item['address'], item['tier'], item['price'], tuple(item.get('accepted_models', ())),
                             item.get('provider'), item.get('effort')) for item in data.get('cloud', []))
    return local, cloud


def build_service(portal_client, local, cloud, root, *, spend_cap_usd=0, openrouter_key=None, anthropic_key=None,
                  anthropic_workspace_id=None, transports=None):
    """組出 ``ComputeService``。``transports`` 給測試替換對外通道：``{'openrouter': ..., 'anthropic': ...}``。"""
    transports = transports or {}
    vendors = {}
    names = {OPENROUTER, ANTHROPIC}
    anthropic_prices = {split_address(m.address, names)[1]: m.price for m in cloud
                        if split_address(m.address, names)[0] == ANTHROPIC}
    if anthropic_prices:
        if not anthropic_key:
            raise ValueError('雲端設定有 Anthropic 模型，需要 Anthropic 金鑰')
        vendors[ANTHROPIC] = AnthropicVendor(anthropic_key, anthropic_prices, transport=transports.get(ANTHROPIC),
                                             workspace_id=anthropic_workspace_id)
    if any(split_address(m.address, names)[0] == OPENROUTER for m in cloud) and not openrouter_key:
        raise ValueError('雲端設定有 OpenRouter 模型，需要 OpenRouter 金鑰')
    client = None
    if cloud:
        openrouter = transports.get(OPENROUTER) or (httpx.HTTPTransport() if openrouter_key else _NoOpenRouter())
        http = httpx.Client(transport=VendorTransport(openrouter, vendors))
        client = Client(http, openrouter_key or 'openrouter-not-configured', Path(root))
    return ComputeService(portal_client, local, cloud, client, Decimal(str(spend_cap_usd)))


def main(argv=None):
    parser = argparse.ArgumentParser(description='MRC 在 Cloudyfami 平台上提供算力（客戶端 mrc）')
    parser.add_argument('--portal', required=True, help='平台網址')
    parser.add_argument('--name', default='mrc', help='MRC 在平台上的名稱')
    parser.add_argument('--config', required=True, help='模型設定檔（JSON）')
    parser.add_argument('--root', required=True, help='收據與帳本資料夾（不要放進版本控制）')
    parser.add_argument('--spend-cap', default='0', help='MRC 付費總額度（美元），預設 0＝不用付費模型')
    parser.add_argument('--confirm-paid', action='store_true', help='付費總額度大於 0 時必加，表示使用者已當次同意')
    for vendor in (OPENROUTER, ANTHROPIC):
        parser.add_argument(f'--{vendor}-key-file')
        parser.add_argument(f'--{vendor}-env-file')
        parser.add_argument(f'--{vendor}-env-name', default=vendor.upper() + '_API_KEY')
    parser.add_argument('--anthropic-workspace-id')
    parser.add_argument('--token-file', help='平台發給 mrc 的憑證檔；也可用環境變數 CLOUDYFAMI_PORTAL_TOKEN')
    args = parser.parse_args(argv)
    spend_cap = Decimal(args.spend_cap)
    if spend_cap > 0 and not args.confirm_paid:
        parser.error('付費總額度大於 0 需要 --confirm-paid（使用者當次同意並給上限）')
    from .pilot import key_from_args
    compute = portal()
    from cloudyfami_portal.cli import read_token
    from cloudyfami_portal.http_link import PortalClient
    token = read_token(args.token_file)
    if not token:
        parser.error('需要平台憑證：CLOUDYFAMI_PORTAL_TOKEN 或 --token-file（平台營運者用 admin add 發給 mrc）')
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    client = PortalClient(args.portal, args.name, token=token, acked_file=root / 'portal-acked.json')
    local, cloud = load_config(args.config)
    service = build_service(client, local, cloud, root, spend_cap_usd=spend_cap,
                            openrouter_key=key_from_args(args, OPENROUTER),
                            anthropic_key=key_from_args(args, ANTHROPIC),
                            anthropic_workspace_id=args.anthropic_workspace_id)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s mrc-compute: %(message)s')
    log.info('serving as %s: %d local, %d cloud, spend cap US$%s', args.name, len(local), len(cloud), spend_cap)
    try:
        compute.serve(client, service.handle)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
