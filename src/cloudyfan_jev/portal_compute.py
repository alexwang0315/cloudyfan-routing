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

挑選順序：``auto`` 先本機、再雲端；``cloud`` 先雲端、再本機。

雲端模型以**角色**為單位設定（#119）：開源先答、顧問先答、低池、中池、高池，每一格一個模型（「廠商:模型」）。
開源先答這一格可以暫時由非開源模型代替（例如 Anthropic），會標成「暫代」。雲端怎麼選由設定的路徑決定：

- **路徑一（開源先答）**：依開源先答→低池→中池→高池的順序，派第一個符合規則的模型。
- **路徑二（顧問先答）**：先把題目與低／中／高池的模型、牌價交給顧問，顧問只排派送順序、不作答
  先問顧問：能答就自己答（一題只付顧問一次）；判斷該交給別人時才排出派送順序，再派它建議的第一個符合規則的池
  （ADR 0034 的作答／改派模式）；顧問回覆不能用時依 ADR 0038 改派中池。
  一題最多兩次付費呼叫：顧問一次、作答一次；兩者的最壞花費合計不得超過提問者的上限。

``cloudyfami_portal`` 不是 MRC 的套件相依；用到時才匯入，請把 ``cloudyfami-portal/src`` 放進 ``PYTHONPATH``。
"""
import argparse
from dataclasses import dataclass, is_dataclass, replace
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
from types import SimpleNamespace

import httpx

from . import chat_images
from .client import CHAT, Client, UnresolvedCallsError, usage
from .ledger import summarize
from .model_quality import QualityRegistry, QualityRules
from .pilot_bounds import ListPriceBounds
from .receipt_store import _encoded
from .vendors import ANTHROPIC, OPENROUTER, AnthropicVendor, VendorTransport, split_address

# triage：顧問先分流（ADR 0038）的分流顧問，只判斷每題走哪條路徑、不作答；放最後，既有角色的順序不變。
ROLES = ('open_first', 'advisor', 'low', 'mid', 'high', 'triage')
ROLE_LABELS = {'open_first': '開源先答', 'advisor': '顧問先答', 'low': '低池', 'mid': '中池', 'high': '高池',
               'triage': '分流顧問'}
POOLS = ('low', 'mid', 'high')
# advisor_triage（ADR 0038）：每題先由分流顧問判斷走路徑一或路徑二。明示選用，預設仍是 open_first。
ROUTES = ('open_first', 'advisor_first', 'advisor_triage')
ROUTE_LABELS = {'open_first': '路徑一：開源先答', 'advisor_first': '路徑二：顧問先答',
                'advisor_triage': '顧問先分流：每題先判斷走路徑一或路徑二'}
# 分流顧問的輸出上限：2026-11-26 實測（Haiku 5.5 xhigh、72 題）每次輸出 150～340 token，留足思考的餘裕。
TRIAGE_MAX_OUTPUT_TOKENS = 2048
# 舊設定檔的層級名稱（tier）對到角色；open_source 就是開源先答。
_LEGACY_TIERS = {'open_source': 'open_first'}
_ROLE_ORDER = {role: index for index, role in enumerate(ROLES)}
_PATH1_ORDER = ('open_first', 'low', 'mid', 'high')
# ADR 0038（2026-11-26 使用者定案）：顧問回覆不能用時改派中池（Sonnet），中池沒開再依序找。
_FALLBACK_POOLS = ('mid', 'high', 'low')
ADVISOR_MAX_OUTPUT_TOKENS = 1024
# 提問者對一題的派工覆寫（#130，ADR 0038 的形狀）。setting 是角色名稱；顧問先答不能單獨指定。
OVERRIDE_CHOICES = {'risk': ('normal', 'high'), 'route': ('path1', 'path2'), 'escalation': ('auto', 'off')}
OVERRIDE_FIELDS = (*OVERRIDE_CHOICES, 'setting', 'max_usd')
_SETTABLE_ROLES = ('open_first', 'low', 'mid', 'high')
_ROUTE_BY_OVERRIDE = {'path1': 'open_first', 'path2': 'advisor_first'}
# 「顧問先答」：顧問能答就自己答（2026-12-03 使用者指正：只分派會多付一次錢）。附在 ADR 0034 顧問提示之後。
ADVISOR_ANSWER_FIRST = (
    "Answer the task yourself (mode \"answer\") whenever you can answer it well; delegate only when a pool "
    "setting is clearly better suited. Write the answer in the language of the task.")
SETTINGS_REQUEST = 'cloudyfami.mrc.settings.request'
SETTINGS_REPLY = 'cloudyfami.mrc.settings'
SETTINGS_VERSION = 1
DEFAULT_ADMINS = ('營運', '家人')
HOME_COST_BASIS = 'home_compute_no_charge'
BLOCKED = 'blocked'  # _ask_cloud：額度預扣不過，沒有送出
# 同時處理的題數（#130 後續）：主控台可改 1～MAX_CONCURRENT_LIMIT；機器負載（1 分鐘平均 ÷ CPU 數）超過
# max_load_per_cpu 時一次只做一題，只當失控時的最後防線（12-03 負載 310 事故）。
# 12-06 改：門檻從每 CPU 4 提高到 16。MRC 同時處理的題目幾乎都在等廠商或代測算力端回覆（網路等待），
# 自己幾乎不吃 CPU；負載高多半是同一台 Mac 上的開發測試造成的，這時降成一次一題不會讓機器變輕，
# 只會讓家人的題目排隊（12-06 開發測試把負載推到 22～32 時，正式呼叫來回變成 75～203 秒）。
DEFAULT_MAX_CONCURRENT = 3
MAX_CONCURRENT_LIMIT = 8
DEFAULT_MAX_LOAD_PER_CPU = 16.0  # 4 核心＝負載 64 才降速；12-03 事故是 310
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
    """在家裡跑的模型，透過平台上的算力端 ``worker`` 使用。``address`` 如 ``scout:qwen3:4b``。
    ``care_only`` 為 True 時只接照護題與指定只用本機的題（例如代測算力端），一般題不會先問它。
    ``images`` 為 True 表示它收得下對話通道的圖片（ADR 0050）；預設 False，帶圖的對話不會交給它
    （例如 Scout 本機小模型的斷線備援只收文字）。"""
    address: str
    worker: str
    timeout: float = 120.0
    care_only: bool = False
    images: bool = False


@dataclass(frozen=True)
class CloudModel:
    """擔任某個角色（``role``，見 ``ROLES``）的雲端模型。``price`` 是每百萬 token 牌價
    （``input_per_mtok``／``output_per_mtok``，可含長上下文價），全為 0 表示不花錢。``accepted_models`` 是廠商回報時
    可接受的名稱（OpenRouter 回報不含前綴的名稱）。``provider`` 是 OpenRouter 供應商代號，給了就固定不換，牌價才成立。
    舊的層級名稱（``open_source``）會換成對應的角色。"""
    address: str
    role: str
    price: dict
    accepted_models: tuple = ()
    provider: str | None = None
    effort: str | None = None

    def __post_init__(self):
        object.__setattr__(self, 'role', _LEGACY_TIERS.get(self.role, self.role))
        if self.role not in ROLES:
            raise ValueError('role must be one of ' + ', '.join(ROLES))
        object.__setattr__(self, 'price', dict(self.price))
        object.__setattr__(self, 'accepted_models', tuple(self.accepted_models))

    @property
    def stand_in(self):
        """開源先答這一格由非開源廠商（不是 OpenRouter）的模型暫時擔任。"""
        return self.role == 'open_first' and self.address.split(':', 1)[0] != OPENROUTER

    def describe(self):
        """派工紀錄用的白話，例如「開源先答（暫代：anthropic:claude-haiku-5-5）」。"""
        if self.stand_in:
            return f'{ROLE_LABELS[self.role]}（暫代：{self.address}）'
        return f'{ROLE_LABELS[self.role]} {self.address}'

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

    def chat_payload(self, messages, tools, max_tokens):
        """帶工具的對話（``cloudyfami.compute.chat``）：訊息與工具已轉成 chat-completions 形狀。"""
        payload = {**self.payload(SimpleNamespace(system='', prompt='-', max_output_tokens=max_tokens)),
                   'messages': messages}
        if tools:
            payload['tools'] = tools
        return payload

    def chat_ceiling(self, messages, tools, max_tokens):
        # 圖片每張以官方的視覺 token 上限計，base64 不計入位元組（chat_images）
        bounds = ListPriceBounds({self.address: self.price},
                                 max_input_bytes=chat_images.ceiling_input_tokens(messages, {'tools': tools}),
                                 max_output_tokens=max_tokens)
        return Decimal(bounds.ceiling(self.address))


def chat_to_openai(chat):
    """平台的對話請求 → chat-completions 的訊息與工具（工具參數轉成 JSON 字串）。"""
    messages = []
    for message in chat.messages:
        role = message['role']
        if role == 'assistant':
            turn = {'role': 'assistant', 'content': _text_only(message) or None}
            if message.get('tool_calls'):
                turn['tool_calls'] = [{'id': call['id'], 'type': 'function',
                                       'function': {'name': call['name'],
                                                    'arguments': json.dumps(call['arguments'], ensure_ascii=False)}}
                                      for call in message['tool_calls']]
        elif role == 'tool':
            turn = {'role': 'tool', 'tool_call_id': message['tool_call_id'], 'content': _text_only(message)}
        elif role == 'user':
            turn = {'role': role, 'content': message.get('content', '')}  # 可含圖片（ADR 0050），內部照對接格式
        else:
            turn = {'role': role, 'content': _text_only(message)}
        messages.append(turn)
    tools = [{'type': 'function', 'function': {
        'name': tool['name'], **({'description': tool['description']} if tool.get('description') else {}),
        'parameters': tool.get('parameters') or {'type': 'object', 'properties': {}}}} for tool in chat.tools]
    return messages, tools


def _text_only(message):
    """非 user 訊息的內容：字串照舊；一串內容時只會有 text（chat_images.check 已擋掉別處的圖片），接成一段。"""
    content = message.get('content', '')
    if isinstance(content, list):
        return ''.join(block['text'] for block in content)
    return content


def openai_to_turn(message):
    """chat-completions 的回答 → 平台的助理回合；工具參數不是 JSON 物件時丟 ValueError。"""
    calls = []
    for call in message.get('tool_calls') or []:
        function = call.get('function') or {}
        arguments = json.loads(function.get('arguments') or '{}')
        if not isinstance(arguments, dict) or not call.get('id') or not function.get('name'):
            raise ValueError('tool call without id, name or object arguments')
        calls.append({'id': call['id'], 'name': function['name'], 'arguments': arguments})
    turn = {'role': 'assistant', 'content': message.get('content') or ''}
    if calls:
        turn['tool_calls'] = calls
    return turn


def ask_worker_chat(portal_client, worker, chat, timeout):
    """把對話請求轉給本機算力端；只有 ``ok`` 才回傳，其他情形丟 ``LocalUnavailable``（同 ``ask_worker``）。"""
    compute = portal()
    forwarded = compute.ChatRequest(chat.messages, tools=chat.tools, data_class=chat.data_class, prefer='local',
                                    max_cost_usd=0.0, max_output_tokens=chat.max_output_tokens)
    try:
        reply = compute.ask_chat(portal_client, worker, forwarded, timeout=timeout, poll=min(20.0, timeout))
    except TimeoutError:
        raise LocalUnavailable(f'本機算力端 {worker} 在 {timeout:g} 秒內沒有回覆') from None
    except Exception as error:
        _raise_key_problem(error, worker)
        raise
    if reply.status != 'ok':
        raise LocalUnavailable(f'本機算力端 {worker} 回覆 {reply.status}：{reply.reason or "沒有說明"}')
    return reply


def _raise_key_problem(error, worker):
    keys = _keys_module()
    if keys is None or not isinstance(error, keys.KeyStoreError):
        return
    if isinstance(error, keys.KeyChanged):
        raise LocalUnavailable(f'本機算力端 {worker} 換了金鑰，要先核對指紋（keys trust）才送得出去') from None
    raise LocalUnavailable(f'本機算力端 {worker} 的金鑰還沒準備好（{type(error).__name__}），題目送不出去') from None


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
        _raise_key_problem(error, worker)
        raise
    if reply.status != 'ok':
        raise LocalUnavailable(f'本機算力端 {worker} 回覆 {reply.status}：{reply.reason or "沒有說明"}')
    return reply


class SettingsError(ValueError):
    """設定變更不合規則；訊息是給提問者看的白話原因。"""


@dataclass
class ComputeService:
    """平台客戶端 ``mrc``：收算力請求（``handle``）與設定訊息（``settings_reply``），見 ``serve``。

    ``cloud`` 是各角色目前的模型（一個角色一個）；``catalog`` 是另外備著、可從主控台換上某個角色的模型。
    ``client`` 是雲端用的 ``Client``（沒有雲端模型時可為 None）；收據放在它的根目錄，呼叫代號由
    請求代號、角色與模型算出，所以平台重交同一題時直接讀回收據，不會再付一次。

    可從主控台改的設定：付費總額度、雲端總開關、等本機算力端的秒數、路徑、各角色的模型與開關。
    ``settings_path`` 給了就存檔，重開後沿用；只有 ``admins`` 名單裡的平台客戶端能改。"""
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
    catalog: tuple = ()
    route: str = 'open_first'
    answer_note: str = ''
    # 已下架模型的牌價（{位址: 牌價}）：只用來替帳本裡它的舊收據算最壞花費，不能派工、也不需要金鑰。
    ledger_prices: dict = None
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    max_load_per_cpu: float = DEFAULT_MAX_LOAD_PER_CPU
    quality: QualityRegistry | None = None
    quality_rules: QualityRules = QualityRules()
    clock: object = time.time

    def __post_init__(self):
        self.local, self.cloud, self.catalog = tuple(self.local), tuple(self.cloud), tuple(self.catalog)
        roles = [m.role for m in self.cloud]
        if len(roles) != len(set(roles)):
            raise ValueError('each role takes one model: ' + ', '.join(sorted({r for r in roles if roles.count(r) > 1})))
        self.cloud = tuple(sorted(self.cloud, key=lambda m: _ROLE_ORDER[m.role]))
        if self.route not in ROUTES:
            raise ValueError('route must be one of ' + ', '.join(ROUTES))
        self.spend_cap_usd = Decimal(str(self.spend_cap_usd))
        if self.spend_cap_usd < 0:
            raise ValueError('spend_cap_usd must be 0 or more')
        if (self.cloud or self.catalog) and self.client is None:
            raise ValueError('cloud models need a Client')
        self.disabled, self.admins = frozenset(self.disabled), tuple(self.admins)
        self.ledger_prices = dict(self.ledger_prices or {})
        self._budget_lock, self._reserved = threading.Lock(), Decimal(0)
        if self.quality is None:
            addresses = {m.address for m in (*self.local, *self.cloud, *self.catalog)}
            self.quality = QualityRegistry(sorted(addresses), self.quality_rules, clock=self.clock)

    # ---- 設定 ----

    def _known(self):
        """所有能擔任角色的模型（依位址）：備用清單加上目前各角色的模型。"""
        known = {m.address: m for m in self.catalog}
        known.update({m.address: m for m in self.cloud})
        return known

    def _slot(self, role):
        return next((m for m in self.cloud if m.role == role), None)

    def _assign(self, role, address):
        """把 ``address`` 換上 ``role``，回傳新的各角色模型。"""
        model = replace(self._known()[address], role=role)
        rest = [m for m in self.cloud if m.role != role]
        return tuple(sorted([*rest, model], key=lambda m: _ROLE_ORDER[m.role]))

    def settings(self):
        roles = []
        for role in ROLES:
            model = self._slot(role)
            entry = {'role': role, 'label': ROLE_LABELS[role], 'address': None, 'enabled': False, 'stand_in': False}
            if model is not None:
                entry.update(address=model.address, enabled=role not in self.disabled, stand_in=model.stand_in,
                             effort=model.effort, input_per_mtok=str(model.price.get('input_per_mtok')),
                             output_per_mtok=str(model.price.get('output_per_mtok')),
                             quality=self.quality.view(model.address))
            roles.append(entry)
        # 舊版主控台看的清單：本機模型＋各角色的模型（tier 欄放角色）。
        models = [{'address': m.address, 'kind': 'local', 'enabled': m.address not in self.disabled,
                   'quality': self.quality.view(m.address)} for m in self.local]
        models += [{'address': m.address, 'kind': 'cloud', 'tier': m.role, 'role': m.role,
                    'enabled': m.role not in self.disabled, 'stand_in': m.stand_in,
                    'input_per_mtok': str(m.price.get('input_per_mtok')),
                    'output_per_mtok': str(m.price.get('output_per_mtok')),
                    'quality': self.quality.view(m.address)} for m in self.cloud]
        timeout = self.local_timeout_s if self.local_timeout_s is not None else (
            self.local[0].timeout if self.local else None)
        return {'spend_cap_usd': float(self.spend_cap_usd), 'cloud_enabled': self.cloud_enabled,
                'local_timeout_s': timeout, 'max_concurrent': self.max_concurrent,
                'route': self.route, 'route_label': ROUTE_LABELS[self.route],
                'routes': [{'route': r, 'label': ROUTE_LABELS[r]} for r in ROUTES],
                'roles': roles, 'catalog': sorted(self._known()), 'models': models}

    def apply(self, changes, by):
        """先全部驗證、再一次套用；任何一項不合就整筆不改。"""
        if not isinstance(changes, dict) or not changes:
            raise SettingsError('changes 要是有內容的物件')
        unknown = set(changes) - {'spend_cap_usd', 'cloud_enabled', 'local_timeout_s', 'models', 'roles', 'route',
                                  'max_concurrent'}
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
        if 'max_concurrent' in changes:
            value = changes['max_concurrent']
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CONCURRENT_LIMIT:
                raise SettingsError(f'max_concurrent 要是 1～{MAX_CONCURRENT_LIMIT} 的整數')
            new['max_concurrent'] = value
        if 'route' in changes:
            if changes['route'] not in ROUTES:
                raise SettingsError('route 要是 ' + ' 或 '.join(ROUTES))
            new['route'] = changes['route']
        cloud, disabled = self.cloud, set(self.disabled)
        if 'roles' in changes:
            cloud, disabled = self._role_changes(changes['roles'], cloud, disabled)
        if 'models' in changes:
            disabled = self._model_switches(changes['models'], cloud, disabled)
        if cloud != self.cloud:
            new['cloud'] = cloud
        if disabled != set(self.disabled):
            new['disabled'] = frozenset(disabled)
        for name, value in new.items():
            setattr(self, name, value)
        self.updated_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.updated_by = by
        self.save()

    def _role_changes(self, roles, cloud, disabled):
        """``{角色: {"address": 位址, "enabled": true/false}}``：換模型（只能從已知模型挑）或開關。"""
        if not isinstance(roles, dict) or not roles:
            raise SettingsError('roles 要是「角色: {address, enabled}」')
        known = self._known()
        for role, change in roles.items():
            if role not in ROLES:
                raise SettingsError(f'不認得的角色 {role}；角色有 ' + '、'.join(ROLES))
            if not isinstance(change, dict) or not change or set(change) - {'address', 'enabled'}:
                raise SettingsError(f'{role} 的變更只能有 address 與 enabled')
            if 'address' in change:
                if change['address'] not in known:
                    raise SettingsError(f'{change["address"]} 不在 MRC 的模型清單（設定檔的 cloud 或 catalog）')
                model = replace(known[change['address']], role=role)
                cloud = tuple(sorted([*(m for m in cloud if m.role != role), model],
                                     key=lambda m: _ROLE_ORDER[m.role]))
            if 'enabled' in change:
                if not isinstance(change['enabled'], bool):
                    raise SettingsError(f'{role} 的 enabled 要是 true 或 false')
                if change['enabled'] and not any(m.role == role for m in cloud):
                    raise SettingsError(f'{ROLE_LABELS[role]}還沒有指定模型，不能開啟')
                (disabled.discard if change['enabled'] else disabled.add)(role)
        return cloud, disabled

    def _model_switches(self, models, cloud, disabled):
        """舊版主控台的「模型位址: 開關」：本機模型照位址開關；雲端模型開關它擔任的所有角色。"""
        if not isinstance(models, dict) or not all(isinstance(v, bool) for v in models.values()):
            raise SettingsError('models 要是「模型位址: true/false」')
        local = {m.address for m in self.local}
        missing = set(models) - local - {m.address for m in cloud}
        if missing:
            raise SettingsError('設定檔裡沒有這些模型：' + '、'.join(sorted(missing)))
        for address, enabled in models.items():
            keys = [address] if address in local else [m.role for m in cloud if m.address == address]
            for key in keys:
                (disabled.discard if enabled else disabled.add)(key)
        return disabled

    def save(self):
        if self.settings_path is None:
            return
        data = {'v': SETTINGS_VERSION, 'spend_cap_usd': str(self.spend_cap_usd), 'cloud_enabled': self.cloud_enabled,
                'local_timeout_s': self.local_timeout_s, 'route': self.route, 'max_concurrent': self.max_concurrent,
                'roles': {m.role: m.address for m in self.cloud}, 'disabled': sorted(self.disabled),
                'updated_at': self.updated_at, 'updated_by': self.updated_by}
        path = Path(self.settings_path)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        os.replace(temporary, path)

    def load(self):
        """讀回存檔的設定；檔案不存在就照目前的值寫一份。已不在模型清單的位址、不認得的角色直接略過；
        舊存檔的開關記的是模型位址，換成它擔任的角色。"""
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
        if data.get('route') in ROUTES:
            self.route = data['route']
        if isinstance(data.get('max_concurrent'), int) and 1 <= data['max_concurrent'] <= MAX_CONCURRENT_LIMIT:
            self.max_concurrent = data['max_concurrent']
        known = self._known()
        for role, address in (data.get('roles') or {}).items():
            if role in ROLES and address in known:
                self.cloud = self._assign(role, address)
        local = {m.address for m in self.local}
        disabled = set()
        for key in data.get('disabled', ()):
            if key in local or key in ROLES:
                disabled.add(key)
            else:
                disabled.update(m.role for m in self.cloud if m.address == key)
        self.disabled = frozenset(disabled)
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
                'unknown_worst_usd': self._unknown_worst() if ledger else '0',
                'updated_at': self.updated_at, 'updated_by': self.updated_by}

    def _local(self):
        return [replace(m, timeout=self.local_timeout_s) if self.local_timeout_s is not None else m
                for m in self.local if m.address not in self.disabled]

    def _slots(self):
        """目前啟用的角色：``{角色: 模型}``；雲端總開關關掉時是空的。"""
        if not self.cloud_enabled:
            return {}
        return {m.role: m for m in self.cloud if m.role not in self.disabled}

    # ---- 算力請求 ----

    def handle(self, request, envelope):
        compute = portal()
        reply = lambda status, **fields: compute.ComputeReply(envelope.id, status, **fields)  # noqa: E731
        if self.answer_note:  # 單題才加；對話請求由提問端（agent）自己帶系統提示
            request = _with_note(request, self.answer_note)
        home_only = request.data_class == 'care' or request.prefer == 'local'
        why_home = ('照護資料只能交給在家裡跑的模型（ADR 0003）' if request.data_class == 'care'
                    else '提問者指定只用本機模型')
        overrides, problem = self._read_overrides(getattr(request, 'overrides', None), home_only, why_home)
        if problem is not None:
            status, code, why = problem
            return reply(status, reason=f'{why}（{code}）', **_with_code(compute, code))
        notes, local = [], []
        for model in self._local():
            if model.care_only and not home_only:
                continue
            blocked = self._quality_skip(model.address)
            (notes.append(blocked) if blocked else local.append(model))
        if home_only and not local:
            return reply('refused', reason='；'.join([why_home + '，但目前沒有可用的本機算力端', *notes]))
        steps = ('local',) if home_only else ('cloud', 'local') if request.prefer == 'cloud' else ('local', 'cloud')
        attempted = False
        for step in steps:
            if step == 'local':
                if not local:
                    notes.append('沒有可用的本機算力端')
                for model in local:
                    attempted = True
                    try:
                        answer = self._ask_local(model, request)
                    except LocalUnavailable as error:
                        notes.append(str(error))
                        continue
                    return reply('ok', text=answer.text, model=answer.model or model.address, cost_usd=0.0,
                                 reason=_worker_cost_note(model, answer))
                continue
            result, tried = self._answer_in_cloud(request, envelope.id, notes, overrides)
            if result is not None:
                status, fields = result
                log.info('%s %s: %s', envelope.id, status, fields.get('reason', ''))
                return reply(status, **fields)
            attempted = attempted or tried
        if home_only:
            return reply('refused', reason=why_home + '，不改送雲端；' + '；'.join(notes))
        if attempted:
            return reply('error', reason='；'.join(notes))
        return reply('refused', reason='沒有符合規則的模型：' + '；'.join(notes))

    # ---- 帶工具的對話請求（cloudyfami.compute.chat，#130／#122） ----

    def handle_chat(self, chat, envelope):
        """對話請求：規則與單題相同（照護題只派本機算力端、費用上限、付費只送一次），雲端只走路徑一
        （或覆寫指定的那一格），不經顧問。回覆是模型的下一個回合，工具呼叫原樣交回提問端。"""
        compute = portal()

        def reply(status, **fields):
            code = fields.pop('code', '')
            return compute.ChatReply(envelope.id, status, **fields, **({'code': code} if code else {}))

        try:  # 圖片（ADR 0050）：不合格就回固定錯誤代碼，不呼叫模型、記 0 元
            images, image_bytes = chat_images.check(chat.messages)
        except chat_images.ImageError as error:
            log.info('%s chat 圖片不合格：%s', envelope.id, error.code)
            return reply('error', reason=f'{error}（{error.code}）', code=error.code, cost_usd=0.0)
        if images:
            log.info('%s chat 帶 %d 張圖片，共 %d 位元組', envelope.id, images, image_bytes)
        home_only = chat.data_class == 'care' or chat.prefer == 'local'
        why_home = ('照護資料只交給 MRC 登記的本機算力端（ADR 0003、0042）' if chat.data_class == 'care'
                    else '提問者指定只用本機模型')
        overrides, problem = self._read_overrides(chat.overrides, home_only, why_home)
        if problem is None and overrides.get('route') == 'path2':
            problem = ('error', 'override_not_allowed', '對話請求只走路徑一（顧問先答不支援工具）')
        if problem is not None:
            status, code, why = problem
            return reply(status, reason=f'{why}（{code}）', code=code)
        notes, local = [], []
        for model in self._local():
            if model.care_only and not home_only:
                continue
            if images and not model.images:
                notes.append(f'本機算力端 {model.worker} 不收圖片')
                continue
            blocked = self._quality_skip(model.address)
            (notes.append(blocked) if blocked else local.append(model))
        if home_only and not local:
            if images and any('不收圖片' in note for note in notes):
                return reply('error', reason='；'.join([why_home + '，但能用的本機算力端都不收圖片', *notes])
                             + f'（{chat_images.IMAGE_UNSUPPORTED}）', code=chat_images.IMAGE_UNSUPPORTED,
                             cost_usd=0.0)
            return reply('refused', reason='；'.join([why_home + '，但目前沒有可用的本機算力端', *notes]),
                         code='no_home_worker')
        steps = ('local',) if home_only else ('cloud', 'local') if chat.prefer == 'cloud' else ('local', 'cloud')
        attempted = False
        for step in steps:
            if step == 'local':
                if not local:
                    notes.append('沒有可用的本機算力端')
                for model in local:
                    attempted = True
                    started = self.clock()
                    try:
                        answer = ask_worker_chat(self.portal_client, model.worker, chat, model.timeout)
                    except LocalUnavailable as error:
                        self.quality.record(model.address, False, self.clock() - started, str(error))
                        notes.append(str(error))
                        continue
                    self.quality.record(model.address, True, self.clock() - started)
                    return reply('ok', message=answer.message, model=answer.model or model.address, cost_usd=0.0,
                                 reason=_worker_cost_note(model, answer))
                continue
            result, tried = self._chat_in_cloud(chat, envelope.id, notes, overrides)
            if result is not None:
                status, fields = result
                log.info('%s chat %s: %s', envelope.id, status, fields.get('reason', ''))
                return reply(status, **fields)
            attempted = attempted or tried
        if home_only:
            return reply('refused', reason=why_home + '，不改送雲端；' + '；'.join(notes))
        if attempted:
            return reply('error', reason='；'.join(notes))
        if images:  # 沒有任何收得下圖片的模型：明確回錯誤，不丟掉圖片照樣回答
            return reply('error', reason='沒有收得下圖片的模型：' + '；'.join(notes)
                         + f'（{chat_images.IMAGE_UNSUPPORTED}）', code=chat_images.IMAGE_UNSUPPORTED, cost_usd=0.0)
        return reply('refused', reason='沒有符合規則的模型：' + '；'.join(notes))

    def _chat_in_cloud(self, chat, request_id, notes, overrides):
        if not self.cloud_enabled:
            notes.append('雲端模型已在設定中關閉')
            return None, False
        slots = {role: model for role, model in self._slots().items() if not self._quality_skip(model.address)}
        roles = [overrides['setting']] if 'setting' in overrides else list(_PATH1_ORDER)
        lead = f'指定模型：{ROLE_LABELS[roles[0]]}' if 'setting' in overrides else ROUTE_LABELS['open_first']
        limit = Decimal(str(chat.max_cost_usd))
        if 'max_usd' in overrides:
            limit = min(limit, overrides['max_usd'])
        messages, tools = chat_to_openai(chat)
        images = chat_images.image_count(messages)
        stored = None
        attempted = False
        for role in roles:
            model = slots.get(role)
            if model is None:
                continue
            if images and split_address(model.address, {OPENROUTER, ANTHROPIC})[0] != ANTHROPIC:
                notes.append(f'{model.address} 不走 Anthropic API，不送圖片')
                continue
            ceiling = model.chat_ceiling(messages, tools, chat.max_output_tokens)
            if ceiling > limit:
                notes.append(self._over(model, ceiling, limit))
                continue
            blocked = self._spend_blocked(ceiling) if ceiling > 0 else None
            if blocked:
                notes.append(blocked)
                continue
            blocked = self._reserve(ceiling)
            if blocked:
                notes.append(blocked)
                continue
            started = self.clock()
            payload = model.chat_payload(messages, tools, chat.max_output_tokens)
            if images:  # 帳本的意向檔不存圖片內容，只存媒體類型、位元組數與雜湊
                stored = {**payload, 'messages': chat_images.redact(payload['messages'])}
            try:
                record = self.client.call(_call_id(request_id, model), CHAT, payload, stored_payload=stored)
            except UnresolvedCallsError:
                notes.append(f'{model.address} 有一筆呼叫結果不明，MRC 暫停付費派工直到核帳')
                continue
            finally:
                self._release(ceiling)
            attempted = True
            status, fields = self._judge_chat(model, ceiling, record)
            _log_call(_call_id(request_id, model), model, status, fields, self.clock() - started)
            if not record.get('not_dispatched'):
                self.quality.record(model.address, status == 'ok', self.clock() - started,
                                    '' if status == 'ok' else fields['reason'])
            if status == 'ok' or ceiling > 0:
                return (status, _noted(fields, f'{lead}，{model.describe()}作答')), True
            notes.append(fields['reason'])
        if not slots:
            notes.append('沒有啟用的雲端模型')
        return None, attempted

    @staticmethod
    def _judge_chat(model, ceiling, record):
        info = usage(record)
        cost = None if info['cost_usd'] is None else Decimal(info['cost_usd'])
        fields = {'model': model.address, 'cost_usd': float(ceiling if cost is None else cost)}
        note = '' if cost is not None else f'實際費用未知，先以上限 US${ceiling:.6f} 計入已花費'
        if record.get('not_dispatched'):
            return 'error', {**fields, 'cost_usd': 0.0, 'reason': f'{model.address} 沒有送出：{record.get("error")}'}
        try:
            data = json.loads(record['raw']) if record.get('http_status') == 200 else None
            turn = openai_to_turn(data['choices'][0]['message']) if data else None
        except (TypeError, ValueError, KeyError, IndexError):
            turn = None
        if turn is None:
            return 'error', {**fields, 'reason': '；'.join(filter(None, [
                f'{model.address} 沒有給出可用的回合（HTTP {record.get("http_status")}）', note]))}
        if info['model'] not in {model.address, *model.accepted_models}:
            return 'error', {**fields, 'reason': '；'.join(filter(None, [
                f'回答的模型是 {info["model"]}，不是派工的 {model.address}，不採用', note]))}
        return 'ok', {**fields, 'message': turn, 'reason': note}

    def _read_overrides(self, raw, home_only, why_home):
        """逐項檢查這一題的覆寫（#130，ADR 0038）。回傳（整理好的覆寫, 問題）；問題是（狀態, 錯誤碼, 原因）。"""
        if raw is None:
            return {}, None
        if not isinstance(raw, dict):
            return None, ('error', 'overrides_not_object', 'overrides 要是物件')
        if not raw:
            return None, ('error', 'overrides_empty', 'overrides 是空的')
        unknown = sorted(set(raw) - set(OVERRIDE_FIELDS))
        if unknown:
            return None, ('error', 'unsupported_override_field',
                          '不支援的覆寫：' + '、'.join(unknown) + '；可用 ' + '、'.join(OVERRIDE_FIELDS))
        overrides = {}
        for field, choices in OVERRIDE_CHOICES.items():
            if field in raw:
                if raw[field] not in choices:
                    return None, ('error', 'invalid_override_value', f'{field} 要是 ' + ' 或 '.join(choices))
                overrides[field] = raw[field]
        if 'max_usd' in raw:
            value = raw['max_usd']
            try:
                amount = Decimal(str(value)) if not isinstance(value, bool) else None
            except ArithmeticError:
                amount = None
            if amount is None or not amount.is_finite() or amount < 0:
                return None, ('error', 'invalid_override_value', 'max_usd 要是 0 以上的金額（美元）')
            overrides['max_usd'] = amount
        if 'setting' in raw:
            role = raw['setting']
            if role not in _SETTABLE_ROLES:
                return None, ('error', 'invalid_override_value',
                              'setting 要是角色名稱：' + '、'.join(_SETTABLE_ROLES))
            if role not in self._slots():
                return None, ('error', 'setting_not_in_pool', f'{ROLE_LABELS[role]}沒有指定模型、已關閉，或雲端已關')
            if overrides.get('escalation') == 'auto':
                return None, ('error', 'override_conflict', '指定模型只作答一次，不能同時要求自動升級')
            overrides['setting'] = role
        if home_only and ({'route', 'setting'} & set(overrides)):
            return None, ('refused', 'care_stays_home', why_home + '，覆寫不能改送雲端')
        return overrides, None

    def _answer_in_cloud(self, request, request_id, notes, overrides=None):
        """照設定的路徑（或這一題的覆寫）在雲端作答。回傳（結果, 是否送出過）；結果是（狀態, 回覆欄位），
        沒有定論時為 None，原因寫進 ``notes``。"""
        overrides = overrides or {}
        if not self.cloud_enabled:
            notes.append('雲端模型已在設定中關閉')
            return None, False
        slots = {}
        for role, model in self._slots().items():
            blocked = self._quality_skip(model.address)
            if blocked:
                notes.append(f'{ROLE_LABELS[role]} {blocked}')
            else:
                slots[role] = model
        if not slots:
            notes.append('沒有啟用的雲端模型')
            return None, False
        limit = Decimal(str(request.max_cost_usd))
        if 'max_usd' in overrides:
            limit = min(limit, overrides['max_usd'])
        if 'setting' in overrides:
            role = overrides['setting']
            if role not in slots:
                notes.append(f'指定的{ROLE_LABELS[role]}目前不能用（品質檢查未過）')
                return None, False
            return self._open_first(request, request_id, {role: slots[role]}, limit, notes,
                                    lead=f'指定模型：{ROLE_LABELS[role]}')
        route = _ROUTE_BY_OVERRIDE.get(overrides.get('route'), self.route)
        if route == 'advisor_triage':
            return self._triaged(request, request_id, slots, limit, notes, overrides)
        mark = len(notes)
        skipped = (f'提問者指定{ROUTE_LABELS[route]}，不經分流顧問'
                   if 'route' in overrides and self.route == 'advisor_triage' else None)
        if skipped:
            notes.append(skipped)
        if route == 'advisor_first':
            result = self._advisor_first(request, request_id, slots, limit, notes, risk=overrides.get('risk'))
            if result is not None:
                status, fields = result
                return (status, _noted(fields, skipped) if skipped else fields), True
        why_path_one = notes[mark:]  # 路徑二沒走成的原因，一併寫進派工紀錄
        result, attempted = self._open_first(request, request_id, slots, limit, notes)
        if result is not None and why_path_one:
            status, fields = result
            result = status, {**fields, 'reason': '；'.join([*why_path_one, fields['reason']])}
        return result, attempted

    def _triaged(self, request, request_id, slots, limit, notes, overrides):
        """顧問先分流（ADR 0038 第 1～3、6 點）：分流顧問判斷這題走路徑一或路徑二，再照那條路徑作答。

        分流費計入這一題的上限與回覆的 ``cost_usd``；判斷與理由寫在回覆的 ``reason`` 最前面。分流本身沒有作答，
        之後的路徑照原本的規則走（路徑二不成改走路徑一，也照舊）。"""
        route, spent, note = self._triage(request, request_id, slots, limit)
        remaining = limit - spent
        mark = len(notes)
        result, attempted = None, spent > 0
        if route == 'advisor_first':
            result = self._advisor_first(request, request_id, slots, remaining, notes, risk=overrides.get('risk'))
        if result is None:
            why_path_one = notes[mark:]
            result, tried = self._open_first(request, request_id, slots, remaining, notes)
            attempted = attempted or tried
            if result is not None and why_path_one:
                status, fields = result
                result = status, {**fields, 'reason': '；'.join([*why_path_one, fields['reason']])}
        else:
            attempted = True
        if result is None:
            if spent > 0:  # 分流已經花了錢：照實回報，不讓這筆錢在回覆裡消失
                return ('error', {'model': slots['triage'].address, 'cost_usd': float(spent),
                                  'reason': '；'.join([note, '分流之後沒有可作答的模型', *notes[mark:]])}), True
            notes.insert(mark, note)
            return None, attempted
        status, fields = result
        total = spent + Decimal(str(fields.get('cost_usd') or 0))
        return (status, {**fields, 'cost_usd': float(total), 'reason': '；'.join(filter(None, [note, fields.get('reason')]))}), True

    def _triage(self, request, request_id, slots, limit):
        """問分流顧問一次，格式錯就用同一提示重問一次，仍錯就走路徑二（ADR 0038 第 3 點）。
        回傳（路徑, 分流花費, 派工紀錄）。分流顧問看到的只有題目本身（``prompt``），和 2026-11-26 實測時一樣。"""
        from .triage import ROUTE_SYSTEM_V3, parse_route
        triager = slots.get('triage')
        if triager is None:
            return 'advisor_first', Decimal(0), '顧問先分流：分流顧問沒有指定模型或已關閉，依規則走路徑二'
        question = SimpleNamespace(system=ROUTE_SYSTEM_V3, prompt=request.prompt,
                                   max_output_tokens=TRIAGE_MAX_OUTPUT_TOKENS)
        ceiling = triager.ceiling(question)
        if 2 * ceiling > limit:  # 一次分流加一次重問都要先算進上限（第 6 點）
            return ('advisor_first', Decimal(0),
                    f'顧問先分流：分流兩次最多可能花 US${2 * ceiling:.6f}，超過上限 US${limit}，不分流、依規則走路徑二')
        spent, raws = Decimal(0), []
        for attempt in (1, 2):
            blocked = self._spend_blocked(ceiling) if ceiling > 0 else None
            if blocked:
                return 'advisor_first', spent, f'顧問先分流：{blocked}，依規則走路徑二'
            outcome = self._ask_cloud(triager, ceiling, question, f'{_call_id(request_id, triager)}.t{attempt}')
            if outcome is None:
                return ('advisor_first', spent,
                        f'顧問先分流：{triager.address} 有一筆呼叫結果不明，依規則走路徑二')
            if outcome[0] == BLOCKED:
                return 'advisor_first', spent, f'顧問先分流：{outcome[1]["reason"]}，依規則走路徑二'
            status, fields = outcome
            spent += Decimal(str(fields['cost_usd']))
            verdict = parse_route(_unfenced(fields.get('text'))) if status == 'ok' else None
            if verdict is not None:
                route = _ROUTE_BY_OVERRIDE[verdict['route']]
                again = '（重問一次後）' if attempt == 2 else ''
                reason = verdict['reason'].strip()[:200]
                log.info('%s 分流：%s%s；%s', request_id, verdict['route'], again, reason)
                return route, spent, f'顧問先分流{again}：{ROUTE_LABELS[route]}（{reason or "沒有寫理由"}）'
            raws.append(status)
        log.info('%s 分流兩次都沒有可用的回覆（%s），走路徑二', request_id, '、'.join(raws))
        return 'advisor_first', spent, '顧問先分流：分流顧問兩次都沒有給出可用的判斷，依規則走路徑二'

    @staticmethod
    def _over(model, ceiling, limit):
        return (f'{model.address} 這題最多可能花 US${ceiling:.6f}，超過上限 US${limit}' if limit
                else f'{model.address} 要付費，但這題的費用上限是 0')

    def _open_first(self, request, request_id, slots, limit, notes, *, lead=ROUTE_LABELS['open_first']):
        """路徑一：開源先答→低→中→高，派第一個符合規則的；付費呼叫送出後不換下一個。"""
        attempted = False
        for role in _PATH1_ORDER:
            model = slots.get(role)
            if model is None:
                continue
            ceiling = model.ceiling(request)
            if ceiling > limit:
                notes.append(self._over(model, ceiling, limit))
                continue
            blocked = self._spend_blocked(ceiling) if ceiling > 0 else None
            if blocked:
                notes.append(blocked)
                continue
            outcome = self._ask_cloud(model, ceiling, request, _call_id(request_id, model))
            if outcome is None:
                notes.append(f'{model.address} 有一筆呼叫結果不明，MRC 暫停付費派工直到核帳')
                continue
            if outcome[0] == BLOCKED:
                notes.append(outcome[1]['reason'])
                continue
            attempted = True
            status, fields = outcome
            if status == 'ok' or ceiling > 0:  # 付費呼叫送出後不換下一個付費模型
                return (status, _noted(fields, f'{lead}，{model.describe()}作答')), True
            notes.append(fields['reason'])
        return None, attempted

    def _advisor_first(self, request, request_id, slots, limit, notes, *, risk=None):
        """路徑二：顧問先答。顧問能答就直接回答；選擇改派時依它建議的順序，派第一個符合規則的池。

        顧問沒設定、沒有池可派、或連「顧問＋最便宜的池」都超過上限時不呼叫顧問，回傳 None 改走路徑一。
        顧問一旦送出就有定論：它的回答、派一次池內模型，或回 ``error``（費用含顧問那一筆）。"""
        from .advisor_flow import ADVISOR_SYSTEM, parse_decision
        advisor = slots.get('advisor')
        pools = {role: slots[role] for role in POOLS if role in slots}
        if advisor is None:
            notes.append('顧問先答沒有指定模型或已關閉，改走路徑一')
            return None
        if not pools:
            notes.append('低／中／高池都沒有啟用，顧問無處可派，改走路徑一')
            return None
        question = SimpleNamespace(system=ADVISOR_SYSTEM + ' ' + ADVISOR_ANSWER_FIRST,
                                   prompt=_advisor_prompt(request, pools),
                                   max_output_tokens=max(request.max_output_tokens, ADVISOR_MAX_OUTPUT_TOKENS))
        advisor_ceiling = advisor.ceiling(question)
        ceilings = {role: model.ceiling(request) for role, model in pools.items()}
        least = advisor_ceiling + min(ceilings.values())
        if least > limit:
            notes.append(f'顧問先答加上最便宜的池最多可能花 US${least:.6f}，超過上限 US${limit}，改走路徑一')
            return None
        blocked = self._spend_blocked(least) if least > 0 else None
        if blocked:
            notes.append(blocked)
            return None
        outcome = self._ask_cloud(advisor, advisor_ceiling, question, _call_id(request_id, advisor))
        if outcome is None:
            notes.append(f'{advisor.address} 有一筆呼叫結果不明，MRC 暫停付費派工直到核帳')
            return None
        if outcome[0] == BLOCKED:
            notes.append(outcome[1]['reason'])
            return None
        status, fields = outcome
        spent = Decimal(str(fields['cost_usd']))
        decision = (parse_decision(_unfenced(fields['text']), {role: {'tier': role} for role in pools})
                    if status == 'ok' else
                    {'outcome': 'incomplete', 'incomplete_reason': 'advisor_failed', 'recommendations': []})
        if decision['outcome'] == 'answer':
            return 'ok', _noted({**fields, 'text': decision['answer']},
                                f'{ROUTE_LABELS["advisor_first"]}，顧問 {advisor.address} 自己作答')
        order = [item['setting'] for item in decision['recommendations']]
        if order:
            source = '建議'
        else:
            source = f'回覆不能用（{decision["incomplete_reason"]}），依規則改'
            order = [role for role in _FALLBACK_POOLS if role in pools]
        if risk == 'high' and 'high' in pools:  # ADR 0038：高風險題改派時第一順位是高池
            order = ['high', *(role for role in order if role != 'high')]
            source += '（高風險，高池優先）'
        lead = f'{ROUTE_LABELS["advisor_first"]}，顧問 {advisor.address} {source}'
        for role in order:
            model, ceiling = pools[role], ceilings[role]
            if spent + ceiling > limit:
                notes.append(self._over(model, spent + ceiling, limit))
                continue
            blocked = self._spend_blocked(ceiling) if ceiling > 0 else None
            if blocked:
                notes.append(blocked)
                continue
            answer = self._ask_cloud(model, ceiling, request, _call_id(request_id, model))
            if answer is None:
                notes.append(f'{model.address} 有一筆呼叫結果不明，MRC 暫停付費派工直到核帳')
                continue
            if answer[0] == BLOCKED:
                notes.append(answer[1]['reason'])
                continue
            a_status, a_fields = answer
            if a_status != 'ok' and ceiling == 0:
                notes.append(a_fields['reason'])
                continue
            total = spent + Decimal(str(a_fields['cost_usd']))
            return a_status, _noted({**a_fields, 'cost_usd': float(total)},
                                    f'{lead}派{ROLE_LABELS[role]}，{model.describe()}作答')
        return 'error', {'model': advisor.address, 'cost_usd': float(spent),
                         'reason': '；'.join([f'{lead}，但沒有可派的池', *notes])}

    def _spend_blocked(self, ceiling):
        """MRC 自己的付費總額度：已花費＋這一題的最壞花費不得超過。

        費用不明的呼叫（例如連線在回應途中斷掉，#112）以它的最壞花費（牌價 × 送出的訊息與輸出上限）計入已花費，
        不再停掉全部付費派工；算不出上限的（模型不在清單、收據不完整）才停，等人核帳。"""
        if self.spend_cap_usd <= 0:
            return 'MRC 沒有付費額度（spend_cap_usd 為 0），不使用付費模型'
        spent, unknown, pending = self._spent()
        if pending is None:
            return 'MRC 帳本有費用不明、也算不出上限的呼叫，暫停付費派工直到核帳'
        spent += self._reserved
        if spent + ceiling > self.spend_cap_usd:
            counted = f'（含 {unknown} 筆費用不明、以上限計 US${pending}）' if unknown else ''
            return (f'MRC 付費額度不夠：已花 US${spent}{counted}，這題最多 US${ceiling:.6f}，'
                    f'總額度 US${self.spend_cap_usd}')
        return None

    def slots(self):
        """現在可同時處理幾題：設定的 ``max_concurrent``；機器負載高時只做一題。"""
        try:
            load = os.getloadavg()[0] / (os.cpu_count() or 1)
        except OSError:
            load = 0.0
        return 1 if load > self.max_load_per_cpu else self.max_concurrent

    def _reserve(self, ceiling):
        """同時處理多題時，送出前在同一把鎖裡「檢查並預扣」這一筆的最壞花費；不夠就回傳原因。"""
        if ceiling <= 0:
            return None
        with self._budget_lock:
            blocked = self._spend_blocked(ceiling)
            if blocked is None:
                self._reserved += ceiling
            return blocked

    def _release(self, ceiling):
        """送完（不論成敗）放開預扣；之後帳本裡的實際花費或上限接手計入。"""
        if ceiling > 0:
            with self._budget_lock:
                self._reserved -= ceiling

    def _unknown_worst(self):
        """設定回覆用：費用不明的呼叫以上限計的金額（字串）；算不出上限時回 None。"""
        pending = self._spent()[2]
        return None if pending is None else str(pending)

    def _spent(self):
        """回傳（已花費, 費用不明的筆數, 不明部分以上限計的金額）。已花費含不明部分的上限；
        有一筆算不出上限時，第三項為 None。"""
        ledger = summarize(self.client)
        known = Decimal(ledger['known_unique_cost_usd'])
        unknown = [row for row in ledger['rows'] if row['cost_unknown']]
        if not unknown:
            return known, 0, Decimal(0)
        pending = Decimal(0)
        for row in unknown:
            try:
                ceiling = self.intent_ceiling(json.loads(
                    (Path(self.client.root) / 'calls' / row['call_id'] / 'intent.json').read_text()))
            except (OSError, ValueError):
                ceiling = None
            if ceiling is None:
                return known, len(unknown), None
            pending += ceiling
        return known + pending, len(unknown), pending

    def intent_ceiling(self, intent):
        """一筆已送出呼叫的最壞花費（牌價 × 送出的訊息與輸出上限）；模型不在清單或收據不完整時回 None。
        也給 ``Client`` 判斷能不能放行費用不明的呼叫（``bounded_unknown``）。"""
        try:
            payload = intent['payload']
            known = self._known()
            address = payload['model']
            price = known[address].price if address in known else self.ledger_prices[address]
            bounds = ListPriceBounds({address: price},
                                     max_input_bytes=chat_images.ceiling_input_tokens(payload['messages']),
                                     max_output_tokens=payload['max_tokens'])
            return Decimal(bounds.ceiling(address))
        except (KeyError, TypeError, ValueError):
            return None

    def _quality_skip(self, address):
        reason = self.quality.blocked(address)
        return None if reason is None else f'{address} 品質檢查未過，暫停派工：{reason}'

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
        None；額度在預扣時不夠（別的題同時在花）回傳（``BLOCKED``, 原因）。沒送出的呼叫（``not_dispatched``）
        沒碰到模型，不算品質結果。"""
        blocked = self._reserve(ceiling)
        if blocked:
            return BLOCKED, {'model': model.address, 'cost_usd': 0.0, 'reason': blocked}
        started = self.clock()
        try:
            record = self.client.call(call_id, CHAT, model.payload(request))
        except UnresolvedCallsError:
            return None
        finally:
            self._release(ceiling)
        seconds = self.clock() - started
        status, fields = self._judge_cloud(model, ceiling, record)
        _log_call(call_id, model, status, fields, seconds)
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
        note = '' if cost is not None else f'實際費用未知，先以上限 US${ceiling:.6f} 計入已花費'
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
        active = {m.address: m for m in (*self._local(), *self._slots().values())}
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
        if outcome[0] == BLOCKED:
            log.info('quality 不探測 %s：%s', model.address, outcome[1]['reason'])
            return False
        return True


def _plain_head(text):
    text = ' '.join((text or '').split())
    return '「' + (text[:40] + '…' if len(text) > 40 else text) + '」'


def _log_call(call_id, model, status, fields, seconds):
    """照實際廠商記一行（#130 後續）：MRC 內部的呼叫都寫成 OpenRouter 的網址再由 ``VendorTransport`` 轉給
    實際廠商，httpx 自己的記錄會因此多一行假的 openrouter.ai，所以那一層不記，改記這行。"""
    log.info('呼叫 %s：%s（%s）%s，US$%s，%.1f 秒', call_id, model.address, ROLE_LABELS.get(model.role, model.role),
             status, fields.get('cost_usd'), seconds)


def _with_note(request, note):
    """在題目的系統提示前面加上 MRC 自己的作答須知；請求是 dataclass 就照原型別複製。"""
    system = note + ('\n\n' + request.system if request.system else '')
    if is_dataclass(request):
        return replace(request, system=system)
    return SimpleNamespace(**{**vars(request), 'system': system})


def _worker_cost_note(model, answer):
    """本機算力端回報的花費由它自己記帳（例如代測算力端），提問者這邊記 0；照實寫進派工紀錄。"""
    reason = getattr(answer, 'reason', '') or ''
    if not answer.cost_usd:
        return reason
    log.info('local worker %s reported cost %s; it keeps its own ledger, recorded here as 0', model.worker,
             answer.cost_usd)
    return '；'.join(filter(None, [f'本機算力端 {model.worker} 自己記帳的花費 US${answer.cost_usd:.6f}', reason]))


def _with_code(compute, code):
    """平台的回覆有 ``code`` 欄位（#130 之後）才帶上；舊版平台只看得到 reason 裡的錯誤碼。"""
    return {'code': code} if 'code' in getattr(compute.ComputeReply, '__dataclass_fields__', {}) else {}


def _call_id(request_id, model):
    """收據的呼叫代號：請求代號＋角色與模型的雜湊。同一個模型擔任顧問又作答時不會撞號。"""
    return f'{request_id}.{hashlib.sha256(f"{model.role}:{model.address}".encode()).hexdigest()[:12]}'


def _noted(fields, note):
    """在回覆的 reason 前面加上派工紀錄（走哪條路徑、哪個角色作答）。"""
    return {**fields, 'reason': '；'.join(filter(None, [note, fields.get('reason')]))}


def _unfenced(text):
    """去掉模型常加的 ```json 圍欄；其他照原樣交給嚴格解析。"""
    text = (text or '').strip()
    if text.startswith('```') and text.endswith('```'):
        text = text[3:-3]
        text = text[4:] if text.startswith('json') else text
    return text.strip()


def _advisor_prompt(request, pools):
    """顧問看到的內容：題目（含系統提示）與池內各角色的模型、努力程度、牌價；不含其他欄位。"""
    task = {'prompt': request.prompt, **({'system': request.system} if request.system else {})}
    pool = [{'setting': role, 'tier': role, 'model_version': model.address, 'effort': model.effort,
             'price': {'input_per_mtok': str(model.price.get('input_per_mtok')),
                       'output_per_mtok': str(model.price.get('output_per_mtok'))}}
            for role, model in pools.items()]
    return json.dumps({'task': task, 'pool': pool}, ensure_ascii=False, sort_keys=True)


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


class _SharedClient:
    """同時處理多題時，各執行緒共用的平台客戶端（#130 後續）。

    只有主迴圈向平台收訊；執行緒等的回覆（例如問本機算力端的 ``compute.ask``）由主迴圈轉交過來，
    不會被主迴圈當成其他訊息處理掉。送出、回覆、回條都經同一把鎖，避免同時寫客戶端的狀態檔。"""

    def __init__(self, client):
        self._client, self._lock = client, threading.Lock()
        self._mail = threading.Condition()
        self._waiting, self._delivered, self._unclaimed = set(), {}, {}

    def __getattr__(self, name):
        return getattr(self._client, name)

    @property
    def name(self):
        return self._client.name

    def send(self, *args, **kwargs):
        with self._lock:
            return self._client.send(*args, **kwargs)

    def reply(self, *args, **kwargs):
        with self._lock:
            return self._client.reply(*args, **kwargs)

    def ack(self, envelope):
        with self._lock:
            return self._client.ack(envelope)

    def receive(self, *, wait=0.0, limit=10, only=None):
        """執行緒等特定代號（``only``）的訊息；由主迴圈 ``offer`` 轉交。沒有 ``only`` 不支援。"""
        if not only:
            raise RuntimeError('shared client: only the main loop receives without `only`')
        wanted = set(only)
        deadline = time.monotonic() + max(0.0, wait)
        with self._mail:
            self._waiting |= wanted
            for envelope_id in wanted & set(self._unclaimed):
                self._delivered[envelope_id] = self._unclaimed.pop(envelope_id)[0]
            try:
                while not wanted & set(self._delivered):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return []
                    self._mail.wait(remaining)
                return [self._delivered.pop(envelope_id) for envelope_id in wanted & set(self._delivered)][:limit]
            finally:
                self._waiting -= wanted

    def offer(self, envelope):
        """主迴圈收到的訊息若是某個執行緒在等的，轉交並回傳 True。"""
        with self._mail:
            if envelope.id in self._waiting:
                self._delivered[envelope.id] = envelope
                self._mail.notify_all()
                return True
            return False

    def hold(self, envelope, now, keep_s=180.0):
        """沒人在等的訊息先留一會兒（回覆可能比等待的執行緒早到）；過了 ``keep_s`` 秒仍沒人領就回條丟棄。"""
        with self._mail:
            self._unclaimed.setdefault(envelope.id, (envelope, now))
            expired = [item for item, (_, since) in self._unclaimed.items() if now - since > keep_s]
            dropped = [self._unclaimed.pop(item)[0] for item in expired]
        for old in dropped:
            log.info('ignoring %s from %s: not a compute or settings request', old.id, old.sender)
            self.ack(old)


def serve(client, service, *, stop=None, wait=20.0, probe_every=30.0, backoff=(0.5, 1.0, 2.0, 5.0, 10.0)):
    """以平台客戶端 ``client`` 持續收訊：算力請求（單題與對話）交給執行緒池，同時處理的數量是
    ``service.slots()``（設定的 ``max_concurrent``，機器負載高時降成 1）；設定訊息在主迴圈直接回覆。

    算力請求看不懂回 ``error``；處理途中出錯就不回條，平台逾時後再交一次，回覆代號不變。處理中的題目
    被平台重交時不重做；超過可同時處理數量的題目排進 MRC 自己的佇列（還沒回條），前一題做完就接著做。品質探測也在池裡跑，
    一次一輪，不擋住收訊。"""
    from concurrent.futures import ThreadPoolExecutor

    compute = portal()
    shared = _SharedClient(client)
    own_client, service.portal_client = service.portal_client, shared
    stop = stop or threading.Event()
    pool = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_LIMIT + 1, thread_name_prefix='mrc')
    in_flight, queued, guard = set(), [], threading.Lock()  # queued：收下但還沒開始做的題（依到達順序）
    probing, next_probe = threading.Event(), time.monotonic() + probe_every

    def start_queued():
        """有空位就從佇列取題開始做；做完一題時、收到新題時都會呼叫。"""
        with guard:
            ready = []
            while queued and len(in_flight) < service.slots():
                envelope = queued.pop(0)
                in_flight.add(envelope.id)
                ready.append(envelope)
        for envelope in ready:
            pool.submit(work, envelope)

    def work(envelope):
        try:
            answer(envelope)
        finally:
            with guard:
                in_flight.discard(envelope.id)
            if not stop.is_set():
                start_queued()

    def answer(envelope):
        try:
            if getattr(compute, 'is_chat', None) is not None and compute.is_chat(envelope):
                try:
                    reply = service.handle_chat(compute.ChatRequest.from_body(envelope.body), envelope)
                except compute.ComputeError as error:
                    reply = compute.ChatReply(envelope.id, 'error', reason=str(error))
            else:
                try:
                    reply = service.handle(compute.ComputeRequest.from_body(envelope.body), envelope)
                except compute.ComputeError as error:
                    reply = compute.ComputeReply(envelope.id, 'error', reason=str(error))
            shared.reply(envelope, envelope.sender, reply.to_body())
        except Exception:
            log.exception('handler failed for message %s; it will be handed out again', envelope.id)
            return
        try:
            shared.ack(envelope)
        except Exception as error:  # 回覆已送出；回條沒成功時平台會再交一次，回覆代號相同、收據讀回不重付
            log.warning('receipt for %s not delivered: %s', envelope.id, error)

    def probe():
        try:
            service.run_due_probes()
        except Exception:
            log.exception('quality probes failed; will try again next round')
        finally:
            probing.clear()

    failures = 0
    try:
        while not stop.is_set():
            if time.monotonic() >= next_probe and not probing.is_set():
                probing.set()
                pool.submit(probe)
                next_probe = time.monotonic() + probe_every
            try:
                batch = client.receive(wait=min(wait, probe_every), limit=20)
                failures = 0
            except Exception as error:
                delay = backoff[min(failures, len(backoff) - 1)]
                log.warning('portal unreachable, retrying in %.1fs: %s', delay, error)
                stop.wait(delay)
                failures += 1
                continue
            for envelope in batch:
                if stop.is_set():
                    break
                if shared.offer(envelope):
                    continue
                is_work = compute.is_request(envelope) or (
                    getattr(compute, 'is_chat', None) is not None and compute.is_chat(envelope))
                if is_work:
                    with guard:
                        # 處理中或已排隊的題被平台重交時不重做；滿了就排隊，前一題做完立刻接著做
                        if envelope.id not in in_flight and all(item.id != envelope.id for item in queued):
                            queued.append(envelope)
                    start_queued()
                    continue
                data = _settings_data(envelope)
                if data is not None:
                    body = json.dumps(service.settings_reply(data, envelope), ensure_ascii=False).encode('utf-8')
                    shared.reply(envelope, envelope.sender, body)
                    shared.ack(envelope)
                    continue
                shared.hold(envelope, time.monotonic())
    finally:
        pool.shutdown(wait=False)
        service.portal_client = own_client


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


@dataclass(frozen=True)
class Config:
    """設定檔的內容：本機模型、各角色的雲端模型、備用模型清單、預設路徑。"""
    local: tuple = ()
    cloud: tuple = ()
    catalog: tuple = ()
    route: str = 'open_first'
    answer_note: str = ''
    ledger_prices: dict = None
    max_load_per_cpu: float = DEFAULT_MAX_LOAD_PER_CPU


def _cloud_model(item, role):
    return CloudModel(item['address'], role, item['price'], tuple(item.get('accepted_models', ())),
                      item.get('provider'), item.get('effort'))


def load_config(path):
    """讀設定檔。格式見 docs/portal-compute.md：``cloud`` 每一筆有 ``role``（舊檔用 ``tier``，``open_source``
    即開源先答）；``catalog`` 是沒有角色、可從主控台換上去的模型；``route`` 是預設路徑。"""
    data = json.loads(Path(path).read_text())
    local = tuple(LocalModel(item['address'], item['worker'], float(item.get('timeout', 120)),
                             bool(item.get('care_only', False)), bool(item.get('images', False)))
                  for item in data.get('local', []))
    cloud = tuple(_cloud_model(item, item.get('role') or item['tier']) for item in data.get('cloud', []))
    catalog = tuple(_cloud_model(item, 'low') for item in data.get('catalog', []))
    return Config(local, cloud, catalog, data.get('route', 'open_first'), str(data.get('answer_note', '')),
                  dict(data.get('ledger_prices') or {}),
                  float(data.get('max_load_per_cpu', DEFAULT_MAX_LOAD_PER_CPU)))


def load_quality_rules(path):
    """設定檔可選的 ``quality`` 物件；沒給就用預設門檻。"""
    return QualityRules.from_config(json.loads(Path(path).read_text()).get('quality'))


def build_service(portal_client, local, cloud, root, *, spend_cap_usd=0, openrouter_key=None, anthropic_key=None,
                  anthropic_workspace_id=None, transports=None, catalog=(), route='open_first', quality_rules=None,
                  clock=time.time, answer_note='', ledger_prices=None, max_load_per_cpu=DEFAULT_MAX_LOAD_PER_CPU):
    """組出 ``ComputeService``。``transports`` 給測試替換對外通道：``{'openrouter': ..., 'anthropic': ...}``。"""
    transports = transports or {}
    vendors = {}
    names = {OPENROUTER, ANTHROPIC}
    every = (*cloud, *catalog)
    anthropic_prices = {split_address(m.address, names)[1]: m.price for m in every
                        if split_address(m.address, names)[0] == ANTHROPIC}
    if anthropic_prices:
        if not anthropic_key:
            raise ValueError('雲端設定有 Anthropic 模型，需要 Anthropic 金鑰')
        vendors[ANTHROPIC] = AnthropicVendor(anthropic_key, anthropic_prices, transport=transports.get(ANTHROPIC),
                                             workspace_id=anthropic_workspace_id)
    if any(split_address(m.address, names)[0] == OPENROUTER for m in every) and not openrouter_key:
        raise ValueError('雲端設定有 OpenRouter 模型，需要 OpenRouter 金鑰')
    client = None
    if every:
        openrouter = transports.get(OPENROUTER) or (httpx.HTTPTransport() if openrouter_key else _NoOpenRouter())
        http = httpx.Client(transport=VendorTransport(openrouter, vendors))
        client = Client(http, openrouter_key or 'openrouter-not-configured', Path(root), concurrent=True)
    service = ComputeService(portal_client, local, cloud, client, Decimal(str(spend_cap_usd)), catalog=catalog,
                             route=route, quality_rules=quality_rules or QualityRules(), clock=clock,
                             answer_note=answer_note, ledger_prices=ledger_prices,
                             max_load_per_cpu=max_load_per_cpu)
    if client is not None:
        client.bounded_unknown = lambda intent: service.intent_ceiling(intent) is not None
    return service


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
    config = load_config(args.config)
    service = build_service(client, config.local, config.cloud, root, spend_cap_usd=spend_cap,
                            openrouter_key=key_from_args(args, OPENROUTER),
                            anthropic_key=key_from_args(args, ANTHROPIC),
                            anthropic_workspace_id=args.anthropic_workspace_id,
                            catalog=config.catalog, route=config.route,
                            quality_rules=load_quality_rules(args.config), answer_note=config.answer_note,
                            ledger_prices=config.ledger_prices, max_load_per_cpu=config.max_load_per_cpu)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s mrc-compute: %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)  # 改由 _log_call 照實際廠商記錄
    service.admins = tuple(args.admin or DEFAULT_ADMINS)
    service.settings_path = root / 'settings.json'
    service.load()
    service.quality.path = root / 'quality.json'
    service.quality.load()
    roles = '、'.join(f'{ROLE_LABELS[m.role]}={m.address}{"（暫代）" if m.stand_in else ""}'
                     f'{"（關）" if m.role in service.disabled else ""}' for m in service.cloud)
    log.info('serving as %s: %d local, %s, %s, spend cap US$%s, cloud %s, admins %s', args.name,
             len(service.local), roles or 'no cloud roles', ROUTE_LABELS[service.route], service.spend_cap_usd,
             'on' if service.cloud_enabled else 'off', '、'.join(service.admins))
    try:
        serve(client, service)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
