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
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import threading
import time

import httpx

from .client import CHAT, Client, UnresolvedCallsError, usage
from .ledger import summarize
from .model_quality import QualityRegistry, QualityRules
from .pilot_bounds import ListPriceBounds
from .receipt_store import _encoded
from .vendors import ANTHROPIC, OPENROUTER, AnthropicVendor, VendorTransport, split_address

TIERS = ('open_source', 'low', 'mid', 'high')
SETTINGS_REQUEST = 'cloudyfami.mrc.settings.request'
SETTINGS_REPLY = 'cloudyfami.mrc.settings'
SETTINGS_VERSION = 1
DEFAULT_ADMINS = ('營運', '家人')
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


def _keys_module():
    """平台有端對端加密（#97 之後）才有 ``cloudyfami_portal.keys``；之前的版本回傳 None。"""
    try:
        from cloudyfami_portal import keys
    except ImportError:
        return None
    return keys


def connect_portal(url, name, token, root):
    """連上平台的客戶端。平台有端對端加密時用帶金鑰的客戶端（金鑰放在 ``root/portal-state``，第一次產生
    並登記公鑰）；平台是加密之前的版本時用一般客戶端。正式平台跑哪一版由平台那條線決定。"""
    from cloudyfami_portal import cli
    from cloudyfami_portal.http_link import PortalClient
    acked = Path(root) / 'portal-acked.json'
    if hasattr(cli, 'connect'):
        return cli.connect(url, name, token, state_dir=Path(root) / 'portal-state', acked_file=acked)
    return PortalClient(url, name, token=token, acked_file=acked)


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
    except Exception as error:
        keys = _keys_module()
        if keys is None or not isinstance(error, keys.KeyStoreError):
            raise
        if isinstance(error, keys.KeyChanged):
            raise LocalUnavailable(f'本機算力端 {worker} 換了金鑰，要先核對指紋（keys trust）才送得出去') from None
        raise LocalUnavailable(f'本機算力端 {worker} 的金鑰還沒準備好（{type(error).__name__}），題目送不出去') from None
    if reply.status != 'ok':
        raise LocalUnavailable(f'本機算力端 {worker} 回覆 {reply.status}：{reply.reason or "沒有說明"}')
    return reply


class SettingsError(ValueError):
    """設定變更不合規則；訊息是給提問者看的白話原因。"""


@dataclass
class ComputeService:
    """平台客戶端 ``mrc``：收算力請求（``handle``）與設定訊息（``settings_reply``），見 ``serve``。

    ``client`` 是雲端用的 ``Client``（沒有雲端模型時可為 None）；收據放在它的根目錄，呼叫代號由
    請求代號與模型算出，所以平台重交同一題時直接讀回收據，不會再付一次。

    可從主控台改的設定：付費總額度、雲端總開關、等本機算力端的秒數、個別模型開關。``settings_path``
    給了就存檔，重開後沿用；只有 ``admins`` 名單裡的平台客戶端能改。"""
    portal_client: object
    local: tuple = ()
    cloud: tuple = ()
    client: Client | None = None
    spend_cap_usd: Decimal = Decimal(0)
    cloud_enabled: bool = True
    local_timeout_s: float | None = None
    disabled: frozenset = frozenset()
    admins: tuple = DEFAULT_ADMINS
    settings_path: Path | None = None
    updated_at: str | None = None
    updated_by: str | None = None
    quality: QualityRegistry | None = None
    quality_rules: QualityRules = QualityRules()
    clock: object = time.time

    def __post_init__(self):
        self.local, self.cloud = tuple(self.local), tuple(self.cloud)
        self.spend_cap_usd = Decimal(str(self.spend_cap_usd))
        if self.spend_cap_usd < 0:
            raise ValueError('spend_cap_usd must be 0 or more')
        if self.cloud and self.client is None:
            raise ValueError('cloud models need a Client')
        self.disabled, self.admins = frozenset(self.disabled), tuple(self.admins)
        if self.quality is None:
            self.quality = QualityRegistry(self._addresses(), self.quality_rules, clock=self.clock)

    # ---- 設定 ----

    def _addresses(self):
        return [m.address for m in (*self.local, *self.cloud)]

    def settings(self):
        models = [{'address': m.address, 'kind': 'local', 'enabled': m.address not in self.disabled,
                   'quality': self.quality.view(m.address)} for m in self.local]
        models += [{'address': m.address, 'kind': 'cloud', 'tier': m.tier, 'enabled': m.address not in self.disabled,
                    'input_per_mtok': str(m.price.get('input_per_mtok')),
                    'output_per_mtok': str(m.price.get('output_per_mtok')),
                    'quality': self.quality.view(m.address)} for m in self.cloud]
        timeout = self.local_timeout_s if self.local_timeout_s is not None else (
            self.local[0].timeout if self.local else None)
        return {'spend_cap_usd': float(self.spend_cap_usd), 'cloud_enabled': self.cloud_enabled,
                'local_timeout_s': timeout, 'models': models}

    def apply(self, changes, by):
        """先全部驗證、再一次套用；任何一項不合就整筆不改。"""
        if not isinstance(changes, dict) or not changes:
            raise SettingsError('changes 要是有內容的物件')
        unknown = set(changes) - {'spend_cap_usd', 'cloud_enabled', 'local_timeout_s', 'models'}
        if unknown:
            raise SettingsError('不認得的設定：' + '、'.join(sorted(unknown)))
        new = {}
        if 'spend_cap_usd' in changes:
            value = changes['spend_cap_usd']
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise SettingsError('spend_cap_usd 要是 0 以上的金額（美元）')
            new['spend_cap_usd'] = Decimal(str(value))
        if 'cloud_enabled' in changes:
            if not isinstance(changes['cloud_enabled'], bool):
                raise SettingsError('cloud_enabled 要是 true 或 false')
            new['cloud_enabled'] = changes['cloud_enabled']
        if 'local_timeout_s' in changes:
            value = changes['local_timeout_s']
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 5 <= value <= 900:
                raise SettingsError('local_timeout_s 要在 5～900 秒之間')
            new['local_timeout_s'] = float(value)
        if 'models' in changes:
            models = changes['models']
            if not isinstance(models, dict) or not all(isinstance(v, bool) for v in models.values()):
                raise SettingsError('models 要是「模型位址: true/false」')
            missing = set(models) - set(self._addresses())
            if missing:
                raise SettingsError('設定檔裡沒有這些模型：' + '、'.join(sorted(missing)))
            disabled = set(self.disabled)
            for address, enabled in models.items():
                (disabled.discard if enabled else disabled.add)(address)
            new['disabled'] = frozenset(disabled)
        for name, value in new.items():
            setattr(self, name, value)
        self.updated_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.updated_by = by
        self.save()

    def save(self):
        if self.settings_path is None:
            return
        data = {'v': SETTINGS_VERSION, 'spend_cap_usd': str(self.spend_cap_usd), 'cloud_enabled': self.cloud_enabled,
                'local_timeout_s': self.local_timeout_s, 'disabled': sorted(self.disabled),
                'updated_at': self.updated_at, 'updated_by': self.updated_by}
        path = Path(self.settings_path)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        os.replace(temporary, path)

    def load(self):
        """讀回存檔的設定；檔案不存在就照目前的值寫一份。設定檔已移除的模型開關直接略過。"""
        if self.settings_path is None:
            return
        path = Path(self.settings_path)
        if not path.exists():
            self.save()
            return
        data = json.loads(path.read_text())
        self.spend_cap_usd = Decimal(str(data.get('spend_cap_usd', self.spend_cap_usd)))
        self.cloud_enabled = bool(data.get('cloud_enabled', self.cloud_enabled))
        self.local_timeout_s = data.get('local_timeout_s')
        self.disabled = frozenset(a for a in data.get('disabled', ()) if a in self._addresses())
        self.updated_at, self.updated_by = data.get('updated_at'), data.get('updated_by')

    def settings_reply(self, data, envelope):
        """處理一則設定訊息，回傳回覆的內容（dict）。"""
        sender = envelope.sender
        can_edit = sender in self.admins
        status, reason = 'ok', ''
        action = data.get('action') if isinstance(data, dict) else None
        if not isinstance(data, dict) or data.get('v') != SETTINGS_VERSION or action not in ('get', 'set'):
            status, reason = 'error', '看不懂的設定訊息（要 v 1，action 是 get 或 set）'
        elif action == 'set' and not can_edit:
            status, reason = 'refused', f'{sender} 不在 MRC 的管理者名單，不能改設定'
        elif action == 'set':
            try:
                self.apply(data.get('changes'), sender)
            except SettingsError as error:
                status, reason = 'error', str(error)
        ledger = summarize(self.client) if self.client is not None else None
        return {'type': SETTINGS_REPLY, 'v': SETTINGS_VERSION, 'request': envelope.id, 'status': status,
                'reason': reason, 'can_edit': can_edit, 'settings': self.settings(),
                'spent_usd': ledger['known_unique_cost_usd'] if ledger else '0',
                'unknown_calls': ledger['unknown_calls'] if ledger else 0,
                'updated_at': self.updated_at, 'updated_by': self.updated_by}

    def _local(self):
        return [replace(m, timeout=self.local_timeout_s) if self.local_timeout_s is not None else m
                for m in self.local if m.address not in self.disabled]

    def _cloud(self):
        return [m for m in self.cloud if m.address not in self.disabled] if self.cloud_enabled else []

    # ---- 算力請求 ----

    def handle(self, request, envelope):
        compute = portal()
        reply = lambda status, **fields: compute.ComputeReply(envelope.id, status, **fields)  # noqa: E731
        home_only = request.data_class == 'care' or request.prefer == 'local'
        why_home = ('照護資料只能交給在家裡跑的模型（ADR 0003）' if request.data_class == 'care'
                    else '提問者指定只用本機模型')
        if home_only and not self._local():
            return reply('refused', reason=why_home + '，但目前沒有可用的本機算力端')
        candidates, skipped = self._candidates(request, home_only)
        if not candidates:
            return reply('refused', reason='沒有符合規則的模型：' + '；'.join(skipped))
        failures, attempted = [], False
        for candidate in candidates:
            if isinstance(candidate, LocalModel):
                attempted = True
                try:
                    answer = self._ask_local(candidate, request)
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
            digest = hashlib.sha256(model.address.encode()).hexdigest()[:12]
            outcome = self._ask_cloud(model, ceiling, request, f'{envelope.id}.{digest}')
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

    def _quality_skip(self, address):
        reason = self.quality.blocked(address)
        return None if reason is None else f'{address} 品質檢查未過，暫停派工：{reason}'

    def _candidates(self, request, home_only):
        """依規則排好可派的模型；回傳（候選清單, 被排除的原因）。雲端候選是（模型, 最壞花費）。
        品質檢查封鎖的模型最後才濾掉，所以不改既有的派工規則與順序。"""
        skipped = []
        local = []
        for model in self._local():
            blocked = self._quality_skip(model.address)
            (skipped.append(blocked) if blocked else local.append(model))
        if home_only:
            return local, skipped
        limit = Decimal(str(request.max_cost_usd))
        cloud = []
        for model in self._cloud():
            blocked = self._quality_skip(model.address)
            if blocked:
                skipped.append(blocked)
                continue
            ceiling = model.ceiling(request)
            if ceiling > limit:
                skipped.append(f'{model.address} 這題最多可能花 US${ceiling:.6f}，超過上限 US${limit}'
                               if limit else f'{model.address} 要付費，但這題的費用上限是 0')
                continue
            cloud.append((model, ceiling))
        cloud.sort(key=lambda item: (_TIER_ORDER[item[0].tier], item[1]))
        if not self._local():
            skipped.append('沒有可用的本機算力端')
        if not self.cloud_enabled:
            skipped.append('雲端模型已在設定中關閉')
        elif not self._cloud():
            skipped.append('沒有啟用的雲端模型')
        ordered = cloud + local if request.prefer == 'cloud' else local + cloud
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

    def _ask_local(self, model, request, *, probe=None):
        """問本機算力端並記一筆品質結果；失敗照樣丟 ``LocalUnavailable``。"""
        started = self.clock()
        try:
            answer = ask_worker(self.portal_client, model.worker, request, model.timeout)
        except LocalUnavailable as error:
            self.quality.record(model.address, False, self.clock() - started, str(error), bool(probe))
            raise
        seconds = self.clock() - started
        reason = self._flaw(answer.text, seconds, model.timeout, probe)
        self.quality.record(model.address, not reason, seconds, f'{model.address} {reason}' if reason else '',
                            bool(probe))
        return answer

    def _flaw(self, text, seconds, limit, probe):
        """答案哪裡不合格；合格回傳空字串。超時就算失敗，即使有答案。"""
        if not (text or '').strip():
            return '沒有給出答案'
        if seconds > limit:
            return f'回答花了 {seconds:.0f} 秒，超過時限 {limit:g} 秒'
        if probe is not None and not probe.passes(text):
            return f'探測題答錯：{_plain_head(text)}'
        return ''

    def _ask_cloud(self, model, ceiling, request, call_id, *, probe=None):
        """送一次雲端呼叫並記一筆品質結果。回傳（狀態, 回覆欄位）；被 Client 的未結呼叫防線擋下（沒送出）時回傳
        None。沒送出的呼叫（``not_dispatched``）沒碰到模型，不算品質結果。"""
        started = self.clock()
        try:
            record = self.client.call(call_id, CHAT, model.payload(request))
        except UnresolvedCallsError:
            return None
        seconds = self.clock() - started
        status, fields = self._judge_cloud(model, ceiling, record)
        if record.get('not_dispatched'):
            return status, fields
        reason = fields['reason'] if status != 'ok' else self._flaw(fields['text'], seconds,
                                                                     self.quality.rules.cloud_timeout_s, probe)
        if status == 'ok' and reason:
            reason = f'{model.address} {reason}'
        self.quality.record(model.address, not reason, seconds, reason, bool(probe))
        return status, fields

    @staticmethod
    def _judge_cloud(model, ceiling, record):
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

    # ---- 主動探測 ----

    def run_due_probes(self):
        """對該探測的啟用模型各問一題（在 ``serve`` 的主執行緒跑，不開背景執行緒）。回傳探測過的位址。"""
        compute = portal()
        active = {m.address: m for m in (*self._local(), *self._cloud())}
        probed = []
        for address in self.quality.due_probes(set(active)):
            model = active[address]
            probe = self.quality.next_probe(address)
            request = compute.ComputeRequest(probe.prompt, max_output_tokens=self.quality.rules.probe_max_output_tokens)
            if isinstance(model, LocalModel):
                try:
                    self._ask_local(model, request, probe=probe)
                except LocalUnavailable:
                    pass
            elif not self._probe_cloud(model, request, probe):
                continue
            probed.append(address)
        return probed

    def _probe_cloud(self, model, request, probe):
        ceiling = model.ceiling(request)
        if ceiling > 0:
            blocked = self._spend_blocked(ceiling)
            if blocked is None and not self.quality.probe_room(ceiling):
                blocked = f'今天的探測花費已達上限 US${self.quality.rules.daily_probe_cap_usd}'
            if blocked:
                log.info('quality 不探測 %s：%s', model.address, blocked)
                return False
            self.quality.add_probe_spend(ceiling)
        stamp = datetime.fromtimestamp(self.clock(), timezone.utc).strftime('%Y%m%dT%H%M%S')
        digest = hashlib.sha256(model.address.encode()).hexdigest()[:12]
        outcome = self._ask_cloud(model, ceiling, request, f'probe-{stamp}-{digest}', probe=probe)
        if outcome is None:
            log.warning('quality 探測 %s 被帳本的未結呼叫防線擋下', model.address)
            return False
        return True


def _plain_head(text):
    text = ' '.join((text or '').split())
    return '「' + (text[:40] + '…' if len(text) > 40 else text) + '」'


def _settings_data(envelope):
    """是設定訊息就回傳內容（dict），不是就回傳 None。"""
    compute = portal()
    if envelope.kind is not compute.Kind.TEXT:
        return None
    try:
        data = json.loads(envelope.body)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get('type') == SETTINGS_REQUEST else None


def serve(client, service, *, stop=None, wait=20.0, probe_every=30.0):
    """以平台客戶端 ``client`` 持續收訊：算力請求交給 ``service.handle``、設定訊息交給
    ``service.settings_reply``，都用 ``client.reply`` 回覆。其他訊息回條略過（例如逾時後才到的本機回覆）。

    算力請求的處理與 ``cloudyfami_portal.compute.serve`` 相同：看不懂回 ``error``；處理途中出錯就不回條，
    平台逾時後再交一次，回覆代號不變。"""
    compute = portal()

    def on_message(envelope):
        if compute.is_request(envelope):
            try:
                request = compute.ComputeRequest.from_body(envelope.body)
            except compute.ComputeError as error:
                reply = compute.ComputeReply(envelope.id, 'error', reason=str(error))
            else:
                reply = service.handle(request, envelope)
            client.reply(envelope, envelope.sender, reply.to_body())
            return
        data = _settings_data(envelope)
        if data is not None:
            body = json.dumps(service.settings_reply(data, envelope), ensure_ascii=False).encode('utf-8')
            client.reply(envelope, envelope.sender, body)
            return
        log.info('ignoring %s from %s: not a compute or settings request', envelope.id, envelope.sender)

    stop = stop or threading.Event()
    while not stop.is_set():
        client.listen(on_message, stop=stop, until=time.monotonic() + probe_every, wait=wait)
        if not stop.is_set():
            try:
                service.run_due_probes()
            except Exception:
                log.exception('quality probes failed; will try again next round')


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


def load_quality_rules(path):
    """設定檔可選的 ``quality`` 物件；沒給就用預設門檻。"""
    return QualityRules.from_config(json.loads(Path(path).read_text()).get('quality'))


def build_service(portal_client, local, cloud, root, *, spend_cap_usd=0, openrouter_key=None, anthropic_key=None,
                  anthropic_workspace_id=None, transports=None, quality_rules=None, clock=time.time):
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
    return ComputeService(portal_client, local, cloud, client, Decimal(str(spend_cap_usd)),
                          quality_rules=quality_rules or QualityRules(), clock=clock)


def main(argv=None):
    parser = argparse.ArgumentParser(description='MRC 在 Cloudyfami 平台上提供算力（客戶端 mrc）')
    parser.add_argument('--portal', required=True, help='平台網址')
    parser.add_argument('--name', default='mrc', help='MRC 在平台上的名稱')
    parser.add_argument('--config', required=True, help='模型設定檔（JSON）')
    parser.add_argument('--root', required=True, help='收據與帳本資料夾（不要放進版本控制）')
    parser.add_argument('--spend-cap', default='0',
                        help='MRC 付費總額度（美元）的初始值，預設 0＝不用付費模型；之後以主控台存的設定為準')
    parser.add_argument('--admin', action='append',
                        help=f'能從主控台改設定的平台客戶端名稱，可重複；預設 {"、".join(DEFAULT_ADMINS)}')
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
    portal()  # 沒裝平台程式時在這裡就說清楚
    from cloudyfami_portal.cli import read_token
    token = read_token(args.token_file)
    if not token:
        parser.error('需要平台憑證：CLOUDYFAMI_PORTAL_TOKEN 或 --token-file（平台營運者用 admin add 發給 mrc）')
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    client = connect_portal(args.portal, args.name, token, root)
    local, cloud = load_config(args.config)
    service = build_service(client, local, cloud, root, spend_cap_usd=spend_cap,
                            openrouter_key=key_from_args(args, OPENROUTER),
                            anthropic_key=key_from_args(args, ANTHROPIC),
                            anthropic_workspace_id=args.anthropic_workspace_id,
                            quality_rules=load_quality_rules(args.config))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s mrc-compute: %(message)s')
    service.admins = tuple(args.admin or DEFAULT_ADMINS)
    service.settings_path = root / 'settings.json'
    service.load()
    service.quality.path = root / 'quality.json'
    service.quality.load()
    log.info('serving as %s: %d local, %d cloud, spend cap US$%s, cloud %s, admins %s', args.name, len(local),
             len(cloud), service.spend_cap_usd, 'on' if service.cloud_enabled else 'off', '、'.join(service.admins))
    try:
        serve(client, service)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
