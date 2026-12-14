"""新規の断片だけを Text PII に渡し、元の文書順で UTF-16 の検出範囲を返す。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
import time

import httpx

from .pii_reuse import PiiDetectionError, PiiLimitError, PiiUnavailable


API_VERSION = "2025-11-01"
MODEL_VERSION = "2026-05-01"
PRESERVED = frozenset({
    "Person", "Organization", "JPMyNumberCorporate", "Date", "Age", "City", "State",
    "GPE", "Location", "Airport", "URL", "SWIFTCode", "ABARoutingNumber", "SortCode",
})
# 検出・分割・カテゴリの条件が変わると、過去の検査記録を参照しない。
POLICY = "/".join(("text-pii-v1", API_VERSION, MODEL_VERSION, "utf16-4800-256",
                   ",".join(sorted(PRESERVED))))


class LanguageRejected(PiiDetectionError):
    pass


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
            category = entity.get("category")
            if isinstance(category, str) and category in PRESERVED:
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


class LanguageDetector:
    def __init__(self, endpoint, credential, http):
        self.url = endpoint + "/language/:analyze-text?api-version=" + API_VERSION
        self.credential, self.http = credential, http

    def __call__(self, documents, *, deadline):
        batches = iter(range(0, len(documents), 5))
        results = [None] * len(documents)
        lock, stopped = Lock(), Event()
        retry_available = True

        def worker():
            nonlocal retry_available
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
                        "parameters": {"loggingOptOut": True, "modelVersion": MODEL_VERSION,
                                       "stringIndexType": "Utf16CodeUnit"},
                    }
                    while not stopped.is_set():
                        if time.monotonic() >= deadline:
                            raise PiiUnavailable()
                        token = self.credential.get_token("https://cognitiveservices.azure.com/.default")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise PiiUnavailable()
                        try:
                            response = self.http.post(self.url, json=body, timeout=min(15, remaining),
                                                      headers={"Authorization": "Bearer " + token.token})
                        except httpx.TransportError:
                            response = None
                        if response is not None and response.status_code not in (408, 504):
                            break
                        with lock:
                            if not retry_available:
                                raise PiiUnavailable()
                            retry_available = False
                        stopped.wait(min(1, max(0, deadline - time.monotonic())))
                    if stopped.is_set():
                        return
                    if response.status_code == 413:
                        raise PiiLimitError()
                    if response.status_code == 429 or time.monotonic() > deadline:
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
