"""Durable OpenRouter transport. No automatic paid retry or fee estimate.

The caller owns authorization, profile admission and budget reservation. This
client additionally stops NEW paid requests while any local call is unresolved.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from time import perf_counter

from .receipt_store import ReceiptStore
# Keep the existing storage helper imports available to current package callers.
from .receipt_store import _encoded as _encoded, _read as _read
from .receipt_store import _fsync_dir as _fsync_dir, _immutable as _immutable

CHAT = "https://openrouter.ai/api/v1/chat/completions"
DECISIONS = "https://openrouter.ai/api/alpha/decisions"
GENERATION = "https://openrouter.ai/api/v1/generation"
_GID = re.compile(r"gen-[A-Za-z0-9_-]{1,160}\Z")


class UnresolvedCallsError(RuntimeError):
    pass


class RequestNotSent(RuntimeError):
    """The durable intent never reached the provider; the call is a verified zero."""


NOT_DISPATCHED_ERRORS = frozenset({'enforcement_denied_before_post', 'connect_failed_before_request'})


def _now():
    return datetime.now(timezone.utc).isoformat()


def _money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            return None
        return str(amount)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs, parse_float=str)


def not_dispatched(record):
    """Trusted transport evidence that the durable intent never reached POST."""
    return (record.get('not_dispatched') is True and record.get('http_status') is None
            and record.get('raw') is None and record.get('error') in NOT_DISPATCHED_ERRORS)


def _failed_before_request(http, url, error):
    """httpcore raises ConnectError/ConnectTimeout only while opening the TCP, TLS
    or proxy connection, before any request byte is written. Trust that only for
    a stock httpx client whose response hooks cannot raise after a send."""
    import httpx
    if not isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        return False
    if type(http) is not httpx.Client or http.event_hooks['response']:
        return False
    try:
        transport = http._transport_for_url(httpx.URL(url))
    except Exception:
        return False
    return type(transport) in (httpx.HTTPTransport, httpx.MockTransport)


def usage(record):
    """Use API aggregate cost once; generation receipts supersede, never add."""
    if record.get('execution_kind') == 'local':
        from .local import local_usage
        return local_usage(record)
    result = {"generation_id": None, "model": None, "provider": None, "usage": {},
              "cost_usd": None, "cost_source": "unknown", "elapsed_ms": record.get("elapsed_ms")}
    try:
        data = _strict_json(record.get("raw"))
        if not isinstance(data, dict):
            data = {}
    except (ValueError, TypeError, RecursionError):
        data = {}
    gid = data.get("id") or record.get("headers", {}).get("x-generation-id")
    if isinstance(gid, str) and _GID.fullmatch(gid):
        result["generation_id"] = gid
    result.update(model=data.get("model"), provider=data.get("provider"))
    api_usage = data.get("usage", {})
    if isinstance(api_usage, dict):
        result["usage"] = api_usage
        result["cost_usd"] = _money(api_usage.get("cost"))
        if result["cost_usd"] is not None:
            result["cost_source"] = "response_usage_cost"
    reconciliation = record.get("reconciliation", {})
    if (isinstance(reconciliation, dict) and reconciliation.get("verified") is True
            and reconciliation.get("generation_id") == result["generation_id"]):
        cost = _money(reconciliation.get("total_cost"))
        if cost is not None:
            result.update(cost_usd=cost, cost_source="generation_total_cost")
            result["model"] = reconciliation.get("model") or result["model"]
            result["provider"] = reconciliation.get("provider_name") or result["provider"]
    policy = record.get('rejection_fee_evidence', {})
    if (result['cost_usd'] is None and isinstance(policy, dict) and policy.get('verified') is True
            and policy.get('generation_id') == result['generation_id']
            and policy.get('request_sha256') == record.get('request_sha256')
            and policy.get('cost_source') == 'provider_error_no_charge_policy'
            and policy.get('cost_usd') == '0'):
        result.update(cost_usd='0', cost_source='provider_error_no_charge_policy')
    if not_dispatched(record):
        result.update(cost_usd="0", cost_source="not_dispatched")
    result["cost_unknown"] = result["cost_usd"] is None
    return result


def rate_limit_rejection(record, requested_model, accepted_models, provider_name):
    """Recognize an explicit no-answer 429, never infer its billing cost.

    A rejection may omit actual model identity. Match the frozen request and
    reported provider without inventing an actual generated model. The caller
    must still require resolved fees, a unique generation ID and durable intent.
    """
    if record.get('http_status') != 429 or requested_model not in accepted_models:
        return False
    try:
        data = _strict_json(record.get('raw'))
        if not isinstance(data, dict) or data.get('choices') not in (None, []):
            return False
        error = data.get('error')
        if not isinstance(error, dict) or type(error.get('code')) is not int or error['code'] != 429:
            return False
        metadata = error.get('metadata', {})
        route = data.get('openrouter_metadata', {})
        if not isinstance(metadata, dict) or not isinstance(route, dict):
            return False
        info = usage(record)
        providers = [v for v in (info['provider'], metadata.get('provider_name')) if v is not None]
        return (bool(providers) and all(v == provider_name for v in providers)
                and (info['model'] is None or info['model'] in accepted_models)
                and (route.get('requested') is None or route['requested'] in accepted_models))
    except (ValueError, TypeError, RecursionError):
        return False


class Client(ReceiptStore):
    def __init__(self, http, key, root: Path, *, rejection_fee_policy=None, chat_timeout_s=180,
                 bounded_unknown=None, concurrent=False):
        if not isinstance(key, str) or not key:
            raise ValueError("A nonempty credential must be supplied without logging it")
        super().__init__(root)
        self.http, self.key = http, key
        self.rejection_fee_policy = rejection_fee_policy
        # 呼叫端（平台算力服務，#112）可放行費用不明、但已有回應且呼叫端能算出上限的呼叫：
        # ``bounded_unknown(intent)`` 回傳 True 時不擋新的付費呼叫，金額由呼叫端以上限計入。預設 None＝照舊全擋。
        self.bounded_unknown = bounded_unknown
        # 同時呼叫（平台算力服務，#130 後續）：檔案鎖只在寫意向與寫結果時握，送出期間放開；「有未完成的
        # 呼叫就擋新付費」跳過本程序正在進行的呼叫（_inflight）。上一個程序當掉留下的未完成呼叫照樣擋。
        # 預設 False＝照舊一次一筆、整段握鎖。只支援沒有 before_post／dispatch 的呼叫。
        self.concurrent = concurrent
        self._inflight, self._inflight_lock = set(), threading.Lock()
        # 單次生成請求的等待上限；高推理強度的長答可調高（盲測用 600 秒），避免送出後才逾時留下未知費用。
        self.chat_timeout_s = chat_timeout_s
        # 收據摘要快取（MRC 平台算力服務延遲修正）：每次付費呼叫前要掃整個 calls 目錄好幾次（已花費、未結呼叫、
        # 重複 generation），每次都重讀全部收據，收據越多越慢。收據檔寫出後不再改，所以記住解析結果，
        # 目錄裡有檔案新增或變動就重讀；判斷結果與每次重讀相同（見 ``_receipt``）。
        self._receipts, self._receipts_lock = {}, threading.Lock()

    def _original_record(self, directory):
        record = super()._load(directory)
        if not isinstance(record, dict) or set(record) & {
                'reconciliation', 'rejection_fee_evidence', 'duplicate_generation_id'}:
            raise ValueError('Original response contains invalid derived evidence')
        return record

    def _actual_record(self, directory):
        """Load original/actual receipts without requiring policy-zero validity.

        Explicit GET reconciliation must remain available after policy expiry;
        actual receipts can replace an expired attribution, never the reverse.
        """
        record = self._original_record(directory)
        # Successfully verified reconciliation is immutable. Failed GET attempts
        # remain separate receipts and cannot resolve unknown paid costs.
        receipt = directory / "reconciled.json"
        if receipt.exists():
            record["reconciliation"] = _read(receipt)
        if (directory / "duplicate-generation.json").exists():
            record["duplicate_generation_id"] = True
        return record

    def _load(self, directory):
        record = self._actual_record(directory)
        policy_path = directory / 'rejection-fee.json'
        if self.rejection_fee_policy is not None and policy_path.exists() and usage(record)['cost_unknown']:
            # Validate against the original immutable response, not an invented API body.
            original = self._original_record(directory)
            evidence = _read(policy_path)
            if not self.rejection_fee_policy.validate_saved(_read(directory / 'intent.json'), original, evidence):
                raise ValueError('Rejection fee evidence no longer matches its scope or response')
            record['rejection_fee_evidence'] = evidence
        return record

    def _receipt(self, directory):
        """一筆呼叫的收據摘要：``{'intent', 'info', 'not_dispatched', 'duplicate'}``。讀不到或不完整時丟出與
        直接讀檔相同的例外（``OSError``／``ValueError``／``TypeError``）。

        快取依目錄裡每個檔案的名稱、大小、修改時間：新增核帳等補充證據、或檔案被原地改寫（例如有人竄改
        response.json），簽章都會變而重讀，不會沿用舊判斷。讀失敗（例如還在進行中的呼叫）不快取，每次重讀。"""
        signature = frozenset((entry.name, info.st_ino, info.st_size, info.st_mtime_ns)
                              for entry in os.scandir(directory) for info in (entry.stat(),))
        with self._receipts_lock:
            cached = self._receipts.get(directory.name)
        if cached is not None and cached[0] == signature:
            return cached[1]
        intent = _read(directory / "intent.json")
        record = self._load(directory)
        value = {"intent": intent, "info": usage(record), "not_dispatched": not_dispatched(record),
                 "duplicate": bool(record.get("duplicate_generation_id"))}
        with self._receipts_lock:
            self._receipts[directory.name] = (signature, value)
        return value

    def _assert_resolved(self):
        seen = set()
        with self._inflight_lock:
            inflight = set(self._inflight)
        for directory in sorted((self.root / "calls").iterdir()):
            if not directory.is_dir() or directory.name in inflight:
                continue
            if not (directory / "intent.json").exists() or not (directory / "response.json").exists():
                raise UnresolvedCallsError("Incomplete call evidence blocks a new paid request: " + directory.name)
            try:
                receipt = self._receipt(directory)
            except (ValueError, TypeError, OSError):
                raise UnresolvedCallsError("Unreadable call evidence blocks a new paid request") from None
            if receipt["not_dispatched"]:
                continue
            info = receipt["info"]
            gid = info["generation_id"]
            if (info["cost_unknown"] or not gid) and self.bounded_unknown is not None \
                    and self.bounded_unknown(receipt["intent"]):
                continue
            if info["cost_unknown"] or not gid:
                raise UnresolvedCallsError("Unknown cost or generation identity blocks a new paid request: " + directory.name)
            if gid in seen or receipt["duplicate"]:
                raise UnresolvedCallsError("Duplicate generation identity blocks a new paid request")
            seen.add(gid)

    def _generation_seen(self, gid, directory):
        """別的呼叫的收據是否已有同一個 generation id（重複計費防線）。讀不到的收據照舊丟出例外。"""
        for path in (self.root / "calls").glob("*/response.json"):
            if path.parent == directory:
                continue
            try:
                receipt = self._receipt(path.parent)
            except (ValueError, TypeError, OSError):
                # 這裡只需要收據本身：意向檔有問題的目錄照舊只讀 response.json 判斷（讀不到照舊丟出例外）
                receipt = {"info": usage(self._load(path.parent))}
            if receipt["info"]["generation_id"] == gid:
                return True
        return False

    def call(self, cid, url, payload, *, before_post=None, dispatch=None, stored_payload=None):
        """``stored_payload``：意向檔改存這一份（例如圖片換成張數與雜湊，ADR 0050），送出的仍是 ``payload``；
        核對續跑用的 ``request_sha256`` 照舊以實際送出的內容計算。"""
        if url not in (CHAT, DECISIONS):
            raise ValueError("Unexpected paid endpoint")
        directory = self._directory(cid)
        request_hash = hashlib.sha256(_encoded({"url": url, "payload": payload})).hexdigest()
        if self.concurrent and before_post is None and dispatch is None:
            return self._call_concurrently(cid, url, payload, directory, request_hash, stored_payload)
        with self._lock():
            intent = directory / "intent.json"
            if intent.exists():
                if _read(intent)["request_sha256"] != request_hash:
                    raise ValueError("Resume payload or endpoint changed")
                if (directory / "response.json").exists():
                    return self._load(directory)
                raise UnresolvedCallsError("Unresolved existing intent; paid request will not be resent")
            self._assert_resolved()
            prepared, capacity = None, {}
            if dispatch is not None:
                from .capacity_dispatch import prepare_request
                prepared = prepare_request(self.http, url, payload,
                    headers={"Authorization": "Bearer " + self.key, "X-OpenRouter-Metadata": "enabled"})
                capacity = dispatch.prepare(cid, prepared)
            directory.mkdir(exist_ok=True, mode=0o700)
            _fsync_dir(directory.parent)
            _immutable(intent, {"call_id": cid, "url": url,
                                "payload": payload if stored_payload is None else stored_payload,
                                "request_sha256": request_hash, "started_at": _now(),
                                **({"dispatch": capacity} if dispatch is not None else {})})
            started = perf_counter()
            denied_code = None
            if before_post is not None or dispatch is not None:
                try:
                    admitted = (before_post is None or before_post() is True)
                    if admitted and dispatch is not None:
                        admitted = dispatch.before_post() is True
                except Exception as error:
                    from .capacity_dispatch import CapacityDenied
                    denied_code = error.code if isinstance(error, CapacityDenied) else None
                    admitted = False
                if not admitted:
                    record = {"call_id": cid, "request_sha256": request_hash, "http_status": None,
                              "raw": None, "not_dispatched": True, "error": "enforcement_denied_before_post",
                              "elapsed_ms": (perf_counter() - started) * 1000, "finished_at": _now()}
                    if denied_code:
                        record['capacity_denial_code'] = denied_code
                    _immutable(directory / "response.json", record)
                    if dispatch is not None:
                        dispatch.release()
                    return record
            try:
                response = (self.http.send(prepared, follow_redirects=False) if dispatch is not None else
                    self.http.post(url, json=payload,
                    headers={"Authorization": "Bearer " + self.key, "X-OpenRouter-Metadata": "enabled"},
                    timeout=self.chat_timeout_s, follow_redirects=False))
                record = {"call_id": cid, "request_sha256": request_hash,
                          "http_status": response.status_code, "elapsed_ms": (perf_counter() - started) * 1000,
                          "raw": response.text.replace(self.key, "[REDACTED]"),
                          "headers": {k.lower(): v for k, v in response.headers.items()
                                      if k.lower() in {"x-generation-id", "x-request-id"} and self.key not in v},
                          "finished_at": _now()}
            except Exception as error:
                record = {"call_id": cid, "request_sha256": request_hash, "http_status": None,
                          "elapsed_ms": (perf_counter() - started) * 1000, "raw": None,
                          "transport_error": type(error).__name__, "finished_at": _now()}
                if _failed_before_request(self.http, url, error):
                    record.update(not_dispatched=True, error="connect_failed_before_request")
                else:
                    record.update(interrupted=True, error="transport_failure")
            observe = getattr(dispatch, 'response_headers', None)
            if record['http_status'] is not None and callable(observe):
                try:
                    window_headers = observe(response)
                except Exception:
                    window_headers = {'protocol': 'capacity-window-headers-v1', 'values': [],
                                      'invalid': True, 'observed_at': None}
                if window_headers is not None:
                    record['window_headers'] = window_headers
            # Durable answer/receipt precedes any downstream interpretation.
            _immutable(directory / "response.json", record)
            gid = usage(record)["generation_id"]
            if gid:
                duplicate = self._generation_seen(gid, directory)
                if duplicate:
                    _immutable(directory / "duplicate-generation.json", {"generation_id": gid})
                    record["duplicate_generation_id"] = True
            if dispatch is not None:
                dispatch.complete(record)
            return record

    def _call_concurrently(self, cid, url, payload, directory, request_hash, stored_payload=None):
        """同時呼叫：握鎖寫意向 → 放鎖送出 → 握鎖寫結果。意向與結果的寫法與 ``call`` 相同。"""
        with self._lock():
            intent = directory / "intent.json"
            if intent.exists():
                if _read(intent)["request_sha256"] != request_hash:
                    raise ValueError("Resume payload or endpoint changed")
                if (directory / "response.json").exists():
                    return self._load(directory)
                raise UnresolvedCallsError("Unresolved existing intent; paid request will not be resent")
            self._assert_resolved()
            directory.mkdir(exist_ok=True, mode=0o700)
            _fsync_dir(directory.parent)
            _immutable(intent, {"call_id": cid, "url": url,
                                "payload": payload if stored_payload is None else stored_payload,
                                "request_sha256": request_hash, "started_at": _now()})
            with self._inflight_lock:
                self._inflight.add(cid)
        try:
            started = perf_counter()
            try:
                response = self.http.post(url, json=payload,
                                          headers={"Authorization": "Bearer " + self.key,
                                                   "X-OpenRouter-Metadata": "enabled"},
                                          timeout=self.chat_timeout_s, follow_redirects=False)
                record = {"call_id": cid, "request_sha256": request_hash,
                          "http_status": response.status_code, "elapsed_ms": (perf_counter() - started) * 1000,
                          "raw": response.text.replace(self.key, "[REDACTED]"),
                          "headers": {k.lower(): v for k, v in response.headers.items()
                                      if k.lower() in {"x-generation-id", "x-request-id"} and self.key not in v},
                          "finished_at": _now()}
            except Exception as error:
                record = {"call_id": cid, "request_sha256": request_hash, "http_status": None,
                          "elapsed_ms": (perf_counter() - started) * 1000, "raw": None,
                          "transport_error": type(error).__name__, "finished_at": _now()}
                if _failed_before_request(self.http, url, error):
                    record.update(not_dispatched=True, error="connect_failed_before_request")
                else:
                    record.update(interrupted=True, error="transport_failure")
            with self._lock():
                _immutable(directory / "response.json", record)
                gid = usage(record)["generation_id"]
                if gid and self._generation_seen(gid, directory):
                    _immutable(directory / "duplicate-generation.json", {"generation_id": gid})
                    record["duplicate_generation_id"] = True
            return record
        finally:
            with self._inflight_lock:
                self._inflight.discard(cid)

    def reconcile(self, cid):
        """GET existing generation only; returns the original record plus receipt.

        Known failed GETs may be retried explicitly; a successful receipt is
        reused. Neither operation resends a generation/decision request.
        """
        directory = self._directory(cid)
        with self._lock():
            record = self._actual_record(directory)
            if (directory / "reconciled.json").exists():
                return record
            gid = usage(record)["generation_id"]
            if not gid:
                raise UnresolvedCallsError("No generation identity is available for reconciliation")
            attempts = sorted(directory.glob("reconcile-*.json"))
            started = perf_counter()
            try:
                response = self.http.get(GENERATION, params={"id": gid},
                    headers={"Authorization": "Bearer " + self.key}, timeout=30, follow_redirects=False)
                attempt = {"generation_id": gid, "http_status": response.status_code,
                           "elapsed_ms": (perf_counter() - started) * 1000,
                           "raw": response.text.replace(self.key, "[REDACTED]"), "finished_at": _now()}
            except Exception:
                attempt = {"generation_id": gid, "http_status": None, "raw": None,
                           "elapsed_ms": (perf_counter() - started) * 1000,
                           "error": "transport_failure", "finished_at": _now()}
            _immutable(directory / f"reconcile-{len(attempts) + 1:04d}.json", attempt)
            try:
                data = _strict_json(attempt["raw"])["data"]
                cost = _money(data.get("total_cost"))
                if attempt["http_status"] == 200 and data.get("id") == gid and cost is not None:
                    receipt = {"verified": True, "generation_id": gid, "total_cost": cost,
                               "model": data.get("model"), "provider_name": data.get("provider_name"),
                               "original_response_cost_usd": usage(record)["cost_usd"],
                               "source": "generation_total_cost", "finished_at": _now()}
                    _immutable(directory / "reconciled.json", receipt)
                    record["reconciliation"] = receipt
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                pass
            if self.rejection_fee_policy is not None and usage(record)['cost_unknown']:
                evidence = self.rejection_fee_policy.evidence(_read(directory / 'intent.json'), self._original_record(directory))
                if evidence is not None:
                    target = directory / 'rejection-fee.json'
                    if target.exists():
                        if _read(target) != evidence:
                            raise ValueError('Conflicting immutable rejection fee evidence')
                    else:
                        _immutable(target, evidence)
                    record['rejection_fee_evidence'] = evidence
            return record
