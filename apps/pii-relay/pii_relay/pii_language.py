"""新規の断片だけを Text PII に渡し、元の文書順で UTF-16 の検出範囲を返す。"""
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from threading import Event, Lock, Semaphore
import time

import httpx

from .pii_reuse import PiiDetectionError, PiiLimitError, PiiUnavailable
from .pii_rules import API_VERSION, MODEL_VERSION, PARAMETERS, is_preserved


# Azure Public Cloud の共通サービス audience。アカウント固有の接続 URL は使わない。
COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"


class LanguageRejected(PiiDetectionError):
    status_code = 422


def mask_ranges(reply, documents):
    if not isinstance(reply, dict) or reply.get("kind") != "PiiEntityRecognitionResults":
        raise PiiDetectionError()
    result = reply.get("results")
    if not isinstance(result, dict) or result.get("modelVersion") != MODEL_VERSION:
        raise PiiDetectionError()
    if not isinstance(result.get("errors"), list):
        raise PiiDetectionError()
    if result["errors"]:
        raise LanguageRejected()
    rows = result.get("documents")
    if not isinstance(rows, list) or len(rows) != len(documents):
        raise PiiDetectionError()
    expected = {str(i) for i in range(len(documents))}
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] not in expected:
            raise PiiDetectionError()
        expected.remove(row["id"])
        warnings = row.get("warnings")
        if not isinstance(warnings, list) or not isinstance(row.get("entities"), list):
            raise PiiDetectionError()
        if any(isinstance(w, dict) and w.get("code") == "DocumentTruncated" for w in warnings):
            raise PiiLimitError()
        if warnings:
            raise PiiDetectionError()
        text = documents[int(row["id"])][1].encode("utf-16-le")
        units = len(text) // 2
        spans = []
        for entity in row["entities"]:
            if not isinstance(entity, dict):
                raise PiiDetectionError()
            offset, length = entity.get("offset"), entity.get("length")
            if type(offset) is not int or type(length) is not int or offset < 0 or length < 1 or offset + length > units:
                raise PiiDetectionError()
            if is_preserved(entity):
                continue
            # Language の範囲がペアの途中に掛かる場合、元の APIM と同じくペア全体を伏せる。
            end = offset + length
            if 0xdc <= text[offset * 2 + 1] <= 0xdf:
                offset -= 1
            if end < units and 0xdc <= text[end * 2 + 1] <= 0xdf:
                end += 1
            spans.append([offset, end - offset])
        by_id[row["id"]] = spans
    return [by_id[str(i)] for i in range(len(documents))]


def retry_after(response):
    """秒またはHTTP-date。指定された待機を短縮したり、不正値で直ちに再試行しない。"""
    value = response.headers.get("Retry-After")
    if value is None:
        return 1.0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        target = parsedate_to_datetime(value)
        if target.tzinfo is None:
            raise ValueError()
        return max(0.0, target.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        raise PiiUnavailable() from None


class LanguageDetector:
    def __init__(self, endpoint, credential, http):
        self.url = endpoint + "/language/:analyze-text?api-version=" + API_VERSION
        self.credential, self.http = credential, http

    def __call__(self, documents, *, deadline, retry_budget=None):
        batches = iter(range(0, len(documents), 5))
        results = [None] * len(documents)
        lock, stopped = Lock(), Event()
        if retry_budget is None:
            retry_budget = Semaphore(1)

        def worker():
            try:
                while not stopped.is_set():
                    with lock:
                        start = next(batches, None)
                    if start is None:
                        return
                    chunk = documents[start:start + 5]
                    body = {
                        "kind": "PiiEntityRecognition",
                        "analysisInput": {"documents": [
                            {"id": str(i), "language": language, "text": text}
                            for i, (language, text) in enumerate(chunk)]},
                        "parameters": PARAMETERS,
                    }
                    while not stopped.is_set():
                        if time.monotonic() >= deadline:
                            raise PiiUnavailable()
                        token = self.credential.get_token(COGNITIVE_SCOPE)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise PiiUnavailable()
                        try:
                            response = self.http.post(self.url, json=body, timeout=min(15, remaining),
                                                      headers={"Authorization": "Bearer " + token.token})
                        except httpx.TransportError:
                            response = None
                        if response is not None and response.status_code not in (408, 429, 504):
                            break
                        if not retry_budget.acquire(blocking=False):
                            raise PiiUnavailable()
                        # 全断片で再試行は1回。待機を含めて検査期限内のときだけ再送する。
                        delay = retry_after(response) if response is not None else 1.0
                        if delay >= deadline - time.monotonic():
                            raise PiiUnavailable()
                        stopped.wait(delay)
                    if stopped.is_set():
                        return
                    if response.status_code == 413:
                        raise PiiLimitError()
                    if time.monotonic() >= deadline:
                        raise PiiUnavailable()
                    if response.status_code != 200:
                        raise PiiDetectionError()
                    results[start:start + len(chunk)] = mask_ranges(response.json(), chunk)
            except Exception:
                stopped.set()
                raise

        if len(documents) <= 5:
            worker()
        else:
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(worker) for _ in range(2)]
                for future in futures:
                    future.result()
        return results
