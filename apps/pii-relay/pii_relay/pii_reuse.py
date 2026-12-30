"""現在の入力にだけ使う検出範囲を照合し、本文を含まない検査記録を再利用する。"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, field
from hashlib import sha256
import hmac
import json
import logging
from threading import Lock, Semaphore
from time import monotonic
from typing import Protocol


logger = logging.getLogger(__name__)
Document = tuple[str, str]  # (Language の言語指定, 本文)
Spans = tuple[tuple[int, int], ...]  # UTF-16 の (開始位置, 長さ)
MAX_DOCUMENT_UNITS = 4800
# 個別照合の既定値。中継は要求全体で共通の期限を渡す。
INSPECTION_SECONDS = 140
RECEIPT_WRITE_SECONDS = 3


@dataclass
class InspectionBudget:
    """順次処理する全バッチで Language の再試行と任意の書込み待ち時間を共有する。"""
    retry: Semaphore = field(default_factory=lambda: Semaphore(1))
    write_wait: float = RECEIPT_WRITE_SECONDS


def configure_pii_logging() -> None:
    # アクセスログを有効にせず、このモジュールの本文を含まない集計だけをコンソールへ出す。
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    logger.propagate = False


class PiiLimitError(ValueError):
    """本文を転送せず、検査量の上限超過を返す。"""


class PiiDetectionError(RuntimeError):
    """全対象の検査を確定できなかった。例外には本文や上流応答を含めない。"""
    status_code = 502


class PiiUnavailable(PiiDetectionError):
    """検査に必要な処理が利用できないか、制限時間までに完了しなかった。"""


class ReceiptStore(Protocol):
    def read_many(self, partition: str, ids: list[str]) -> dict[str, dict]: ...

    def write_many(self, partition: str, records: list[dict], *, deadline: float, budget=None) -> None: ...


class Detector(Protocol):
    def __call__(self, documents: list[Document], *, deadline: float, retry_budget=None) -> list: ...


def checked_spans(raw: object, utf16: bytes) -> Spans:
    """範囲を検査し、重複・隣接だけを統合する。サロゲートペアの内部は境界にしない。"""
    if not isinstance(raw, (tuple, list)):
        raise PiiDetectionError()
    units = len(utf16) // 2
    ranges = []
    for item in raw:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise PiiDetectionError()
        offset, length = item
        if type(offset) is not int or type(length) is not int or offset < 0 or length < 1:
            raise PiiDetectionError()
        end = offset + length
        if end > units:
            raise PiiDetectionError()
        for boundary in (offset, end):
            if boundary < units and 0xdc <= utf16[2 * boundary + 1] <= 0xdf:
                raise PiiDetectionError()
        ranges.append((offset, end))
    merged = []
    for offset, end in sorted(ranges):
        if merged and offset <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((offset, end))
    return tuple((offset, end - offset) for offset, end in merged)


class PiiReuse:
    def __init__(self, secret: bytes, policy: str, store: ReceiptStore,
                 detector: Detector, *, max_new_docs: int = 1024,
                 l1_size: int = 4096, l1_span_limit: int = 65536):
        if not isinstance(secret, bytes) or len(secret) < 32 or not isinstance(policy, str) or not policy:
            raise ValueError("Invalid receipt configuration")
        if max_new_docs < 1 or l1_size < 0 or l1_span_limit < 0:
            raise ValueError("Invalid receipt limits")
        self._secret = secret
        self._policy = policy
        self._store = store
        self._detector = detector
        self._max_new_docs = max_new_docs
        self._l1_size = l1_size
        self._l1_span_limit = l1_span_limit
        self._l1_spans = 0
        self._l1: OrderedDict[str, Spans] = OrderedDict()
        self._in_flight: dict[str, Future[Spans]] = {}
        self._lock = Lock()

    def _digest(self, purpose: str, *values) -> str:
        # JSON 配列でフィールド境界を固定する。本文を正規化しない。
        payload = json.dumps([purpose, *values], ensure_ascii=False, separators=(",", ":"))
        return hmac.new(self._secret, payload.encode("utf-8"), sha256).hexdigest()

    def _read_receipt(self, item: dict, partition: str, key: str, utf16: bytes) -> Spans:
        units = len(utf16) // 2
        if (not isinstance(item, dict) or item.get("id") != key or item.get("pk") != partition
                or type(item.get("units")) is not int or item["units"] != units):
            raise PiiDetectionError()
        spans = checked_spans(item.get("spans"), utf16)
        mac = item.get("mac")
        expected = self._digest("receipt-v1", partition, key, units, spans)
        if not isinstance(mac, str) or not mac.isascii() or not hmac.compare_digest(mac, expected):
            raise PiiDetectionError()
        return spans

    def inspect(self, principal: str, documents: list[Document], *, deadline: float | None = None,
                budget: InspectionBudget | None = None) -> list[list[list[int]]]:
        """検証済み主体と、入口で分割した文書を受け取る。入力と同じ順で検出範囲を返す。"""
        if deadline is None:
            deadline = monotonic() + INSPECTION_SECONDS
        if not isinstance(principal, str) or not principal:
            raise ValueError("Verified principal required")
        partition = self._digest("partition-v1", principal, self._policy)
        keys = []
        unique: dict[str, Document] = {}
        for language, text in documents:
            if language not in ("en", "ja") or not isinstance(text, str) or not text:
                raise ValueError("Invalid analysis document")
            if len(text) > MAX_DOCUMENT_UNITS:
                raise PiiLimitError()
            try:
                key = self._digest("document-v1", partition, language, text)
            except UnicodeEncodeError:
                raise ValueError("Invalid analysis text") from None
            keys.append(key)
            unique[key] = (language, text)

        resolved: dict[str, Spans] = {}
        owned: dict[str, Future[Spans]] = {}
        waiting: dict[str, Future[Spans]] = {}
        with self._lock:
            for key in unique:
                if key in self._l1:
                    resolved[key] = self._l1[key]
                    self._l1.move_to_end(key)
                elif key in self._in_flight:
                    waiting[key] = self._in_flight[key]
                else:
                    owned[key] = self._in_flight[key] = Future()
        l1_hits = len(resolved)
        # 他の要求を待つ前に、自分の担当分をすべて確定・通知する。I/O 中はロックを保持しない。
        try:
            checked, new_count = self._inspect_owned(partition, {key: unique[key] for key in owned}, deadline, budget)
        except BaseException as error:
            # 中断時も全待機者を解放する。元の例外の traceback や本文を共有しない。
            failure = type(error) if isinstance(error, (PiiLimitError, PiiDetectionError)) else PiiDetectionError
            try:
                public_error = failure()
            except TypeError:
                public_error = PiiDetectionError()
            with self._lock:
                for key, future in owned.items():
                    del self._in_flight[key]
                    future.set_exception(public_error)
            raise
        with self._lock:
            for key, spans in checked.items():
                self._l1[key] = spans
                self._l1_spans += len(spans)
                while len(self._l1) > self._l1_size or self._l1_spans > self._l1_span_limit:
                    _, evicted = self._l1.popitem(last=False)
                    self._l1_spans -= len(evicted)
                del self._in_flight[key]
                owned[key].set_result(spans)
        resolved.update(checked)
        for key, future in waiting.items():
            try:
                resolved[key] = future.result(timeout=max(0, deadline - monotonic()))
            except TimeoutError:
                raise PiiUnavailable() from None
        if monotonic() >= deadline:
            raise PiiUnavailable()
        logger.info("PII reuse total=%d unique=%d l1_hits=%d db_hits=%d in_flight_hits=%d new_documents=%d",
                    len(keys), len(unique), l1_hits, len(owned) - new_count, len(waiting), new_count)
        return [[list(pair) for pair in resolved[key]] for key in keys]

    def _inspect_owned(self, partition: str, unique: dict[str, Document], deadline: float, budget) -> tuple[dict[str, Spans], int]:
        if monotonic() >= deadline:
            raise PiiUnavailable()
        resolved: dict[str, Spans] = {}
        pending = {key: document[1].encode("utf-16-le") for key, document in unique.items()}
        if any(len(utf16) > MAX_DOCUMENT_UNITS * 2 for utf16 in pending.values()):
            raise PiiLimitError()

        if pending:
            try:
                records = self._store.read_many(partition, list(pending))
                if not isinstance(records, dict):
                    raise ValueError()
            except Exception:
                logger.warning("PII receipt read unavailable")
                records = {}
            for key, utf16 in pending.items():
                if key in records:
                    try:
                        resolved[key] = self._read_receipt(records[key], partition, key, utf16)
                    except PiiDetectionError:
                        # 改変・破損を「検出ゼロ」と扱わず、原文を再検査する。
                        continue

        missing = [key for key in pending if key not in resolved]
        if len(missing) > self._max_new_docs:
            raise PiiLimitError()
        if missing:
            try:
                if monotonic() >= deadline:
                    raise PiiUnavailable()
                options = {"retry_budget": budget.retry} if budget is not None else {}
                results = self._detector([unique[key] for key in missing], deadline=deadline, **options)
            except (PiiLimitError, PiiDetectionError):
                raise
            except Exception:
                raise PiiDetectionError() from None
            if not isinstance(results, (tuple, list)) or len(results) != len(missing):
                raise PiiDetectionError()
            writes = []
            for key, raw in zip(missing, results):
                utf16 = pending[key]
                spans = checked_spans(raw, utf16)
                units = len(utf16) // 2
                writes.append({"pk": partition, "id": key, "units": units,
                               "spans": [list(pair) for pair in spans],
                               "mac": self._digest("receipt-v1", partition, key, units, spans)})
                resolved[key] = spans
            try:
                options = {"budget": budget} if budget is not None else {}
                self._store.write_many(partition, writes, deadline=deadline, **options)
            except Exception:
                # 今回の検査は完了済み。未保存分はプロセス再起動後に再検査する。
                logger.warning("PII receipt write unavailable")

        return resolved, len(missing)
