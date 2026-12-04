"""MRC 的模型品質登錄表（#111）：每個模型一筆狀態機，連續失敗就封鎖派工，探測通過才解除。

白話：每次真實派工或 MRC 自己出的探測題，都算一筆「成功／失敗」。最近 4 筆有 2 筆失敗，模型就進入封鎖，
``ComputeService`` 不再派題給它；封鎖期間每 10 分鐘探測一次，連續答對 2 次才解除。

只有 ``ComputeService`` 的主執行緒寫這個登錄表，所以沒有鎖。與 ``scores/health.py`` 的 ``HealthStore`` 無關：
那個是研究用、只看 OpenRouter 供應商的外部觀測、要人明確核可才恢復；這裡要涵蓋 Anthropic 直連與本機算力端，
靠自己出題探測並自動恢復。
"""
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import unicodedata

log = logging.getLogger(__name__)
QUALITY_VERSION = 1
OK, BLOCKED = 'ok', 'blocked'


@dataclass(frozen=True)
class QualityRules:
    """門檻；設定檔的 ``"quality"`` 物件可逐項覆寫。``probe_max_output_tokens`` 要夠推理模型想完再答。"""
    window: int = 4
    max_failures: int = 2
    recover_probes: int = 2
    idle_probe_minutes: float = 60.0
    blocked_probe_minutes: float = 10.0
    cloud_timeout_s: float = 30.0
    daily_probe_cap_usd: Decimal = Decimal('0.20')
    probe_max_output_tokens: int = 512

    def __post_init__(self):
        object.__setattr__(self, 'daily_probe_cap_usd', Decimal(str(self.daily_probe_cap_usd)))
        if not 1 <= self.max_failures <= self.window or self.recover_probes < 1 or self.probe_max_output_tokens < 1:
            raise ValueError('quality 門檻不合理：要 1 <= max_failures <= window、recover_probes >= 1')
        if min(self.idle_probe_minutes, self.blocked_probe_minutes, self.cloud_timeout_s) <= 0 \
                or self.daily_probe_cap_usd < 0:
            raise ValueError('quality 的分鐘、秒數要大於 0，每日探測上限不得為負')

    @classmethod
    def from_config(cls, data):
        data = data or {}
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError('quality 設定不認得：' + '、'.join(sorted(unknown)))
        return cls(**data)


def _plain(text):
    """全形轉半形、去掉 ``<think>`` 推理區塊與空白；只看最終答案。"""
    text = re.sub(r'<think>.*?</think>', '', text or '', flags=re.S | re.I)
    return unicodedata.normalize('NFKC', text).strip()


def _has_number(text, wanted):
    return wanted in re.findall(r'\d+', _plain(text))


@dataclass(frozen=True)
class Probe:
    prompt: str
    check: object

    def passes(self, text):
        return bool(self.check(text))


PROBES = (
    Probe('17 加 25 等於多少？只回答阿拉伯數字。', lambda text: _has_number(text, '42')),
    Probe('台灣的首都是哪一個城市？只回答城市名稱。',
          lambda text: any(name in _plain(text).lower() for name in ('台北', '臺北', 'taipei'))),
    Probe('請把這四個字原樣重複一遍，不要加其他字：藍色雲朵',
          lambda text: '藍色雲朵' in re.sub(r'\s+', '', _plain(text))),
)


@dataclass
class ModelQuality:
    """一個模型的品質紀錄。``results`` 是最近的結果（每筆 ``at``、``ok``、``seconds``、``reason``、``probe``）。"""
    address: str
    since: float
    state: str = OK
    results: list = field(default_factory=list)
    reason: str = ''
    probe_passes: int = 0
    last_at: float | None = None
    probes_sent: int = 0


def _locked(method):
    """平台算力服務會同時處理好幾題（#130 後續）：同一份品質紀錄一次只讓一個執行緒讀寫。"""
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    wrapper.__name__, wrapper.__doc__ = method.__name__, method.__doc__
    return wrapper


class QualityRegistry:
    """全部模型的品質紀錄。``clock`` 回傳 epoch 秒，測試可注入。``path`` 給了就在每次變動後原子存檔。"""

    def __init__(self, addresses, rules=None, *, clock=time.time, path=None):
        self.rules, self.clock, self.path = rules or QualityRules(), clock, path
        self._lock = threading.RLock()
        now = clock()
        self.models = {a: ModelQuality(a, since=now) for a in addresses}
        self.probe_day, self.probe_spent = self._day(), Decimal(0)

    def _day(self):
        return datetime.fromtimestamp(self.clock()).date().isoformat()

    @_locked
    def blocked(self, address):
        model = self.models.get(address)
        return model.reason or '沒有說明' if model and model.state == BLOCKED else None

    @_locked
    def view(self, address):
        model = self.models.get(address)
        if model is None:
            return {'state': OK, 'reason': '', 'since': None}
        return {'state': model.state, 'reason': model.reason,
                'since': datetime.fromtimestamp(model.since).astimezone().isoformat(timespec='seconds')}

    @_locked
    def record(self, address, ok, seconds, reason='', probe=False):
        model = self.models.get(address)
        if model is None:
            return
        now = self.clock()
        model.last_at = now
        entry = {'at': now, 'ok': bool(ok), 'seconds': round(seconds, 3), 'reason': reason, 'probe': bool(probe)}
        log.log(logging.INFO if ok else logging.WARNING, 'quality %s %s%s%s', address, '探測' if probe else '派工',
                '通過' if ok else '失敗', '' if ok else '：' + reason)
        if model.state == OK:
            model.results = [*model.results, entry][-self.rules.window:]
            failures = [r for r in model.results if not r['ok']]
            if len(failures) >= self.rules.max_failures:
                model.state, model.since, model.reason, model.probe_passes = BLOCKED, now, failures[-1]['reason'], 0
                log.warning('quality %s 封鎖派工：最近 %d 筆有 %d 筆失敗（%s）', address, len(model.results),
                            len(failures), model.reason)
        elif probe:
            model.results = [*model.results, entry][-self.rules.window:]
            model.probe_passes = model.probe_passes + 1 if ok else 0
            if not ok:
                model.reason = reason
            if model.probe_passes >= self.rules.recover_probes:
                model.state, model.since, model.reason, model.probe_passes, model.results = OK, now, '', 0, []
                log.warning('quality %s 解除封鎖：連續 %d 次探測通過', address, self.rules.recover_probes)
        self.save()

    @_locked
    def due_probes(self, addresses=None):
        """該探測的模型位址（可限定在 ``addresses``，例如只看啟用中的）。沒有任何結果的模型以登錄時間起算。"""
        now = self.clock()
        due = []
        for address, model in self.models.items():
            if addresses is not None and address not in addresses:
                continue
            minutes = self.rules.blocked_probe_minutes if model.state == BLOCKED else self.rules.idle_probe_minutes
            if now - (model.last_at if model.last_at is not None else model.since) >= minutes * 60:
                due.append(address)
        return due

    @_locked
    def next_probe(self, address):
        """取下一題並把輪替計數加一（輪流用三題）。"""
        model = self.models[address]
        probe = PROBES[model.probes_sent % len(PROBES)]
        model.probes_sent += 1
        return probe

    @_locked
    def probe_room(self, ceiling):
        """今天的探測花費（最壞花費累計）再加這一題是否還在上限內；跨日歸零。"""
        if self._day() != self.probe_day:
            self.probe_day, self.probe_spent = self._day(), Decimal(0)
        return self.probe_spent + Decimal(ceiling) <= self.rules.daily_probe_cap_usd

    @_locked
    def add_probe_spend(self, ceiling):
        self.probe_spent += Decimal(ceiling)
        self.save()

    @_locked
    def save(self):
        if self.path is None:
            return
        data = {'v': QUALITY_VERSION, 'probe_day': self.probe_day, 'probe_spent_usd': str(self.probe_spent),
                'models': {a: {'since': m.since, 'state': m.state, 'results': m.results, 'reason': m.reason,
                               'probe_passes': m.probe_passes, 'last_at': m.last_at, 'probes_sent': m.probes_sent}
                           for a, m in self.models.items()}}
        path = Path(self.path)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        os.replace(temporary, path)

    @_locked
    def load(self):
        """讀回存檔；檔案不存在就寫一份。設定檔已移除的模型略過。"""
        if self.path is None:
            return
        path = Path(self.path)
        if not path.exists():
            self.save()
            return
        data = json.loads(path.read_text())
        self.probe_day, self.probe_spent = data.get('probe_day', self.probe_day), Decimal(
            data.get('probe_spent_usd', '0'))
        for address, saved in data.get('models', {}).items():
            if address in self.models:
                self.models[address] = ModelQuality(
                    address, since=saved['since'], state=saved['state'], results=list(saved['results']),
                    reason=saved['reason'], probe_passes=saved['probe_passes'], last_at=saved['last_at'],
                    probes_sent=saved.get('probes_sent', 0))
