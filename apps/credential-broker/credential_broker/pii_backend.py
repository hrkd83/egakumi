"""内部 PII エンドポイントの Azure 接続と入出力契約。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hmac
import os
import re
from threading import BoundedSemaphore, Lock
from time import monotonic

import httpx
from azure.cosmos import CosmosClient
from azure.cosmos.documents import ConnectionPolicy, RetryOptions
from azure.identity import ManagedIdentityCredential

from .caller import UserCaller, storage_fields
from .pii_language import LanguageDetector
from .pii_rules import POLICY
from .pii_reuse import PiiReuse, PiiLimitError, RECEIPT_WRITE_SECONDS
from .settings import https_url


RECEIPT_WRITE_WORKERS = 4


class CosmosReceipts:
    """同一主体・同一世代の署名済み記録をパーティション内でまとめて扱う。"""

    def __init__(self, endpoint, database, container, credential):
        self._endpoint, self._database, self._name = endpoint, database, container
        self._credential = credential
        self._lock = Lock()
        self._stack = ExitStack()
        self._container = None
        self._writers = ThreadPoolExecutor(max_workers=RECEIPT_WRITE_WORKERS)
        self._write_slots = BoundedSemaphore(RECEIPT_WRITE_WORKERS)

    def _open(self):
        with self._lock:
            if self._container is None:
                # DB のメタデータ取得は遅延する。他の Broker 操作の起動を DB 障害に依存させない。
                policy = ConnectionPolicy()
                # retry_total=0 だけでは Cosmos SDK の429再試行は無効にならない。
                policy.RetryOptions = RetryOptions(max_retry_attempt_count=0)
                client = self._stack.enter_context(CosmosClient(
                    self._endpoint, credential=self._credential, connection_mode="Gateway",
                    connection_policy=policy, enable_endpoint_discovery=False, retry_total=0, connection_timeout=3,
                    read_timeout=5, timeout=5,
                ))
                self._container = client.get_database_client(self._database).get_container_client(self._name)
            return self._container

    def read_many(self, partition, ids):
        rows = self._open().read_items([(key, partition) for key in ids], max_concurrency=4)
        return {row["id"]: row for row in rows}

    def ensure_ready(self):
        properties = self._open().read()
        if properties.get("partitionKey", {}).get("paths") != ["/pk"]:
            raise RuntimeError("Invalid PII receipt container")

    def write_many(self, partition, records, *, deadline, budget=None):
        deadline = min(deadline, monotonic() + RECEIPT_WRITE_SECONDS)
        if deadline <= monotonic() or not self._write_slots.acquire(blocking=False):
            raise TimeoutError()
        # 書込みがタイムアウトしても検査済みの結果を返す。実行中の件数以上の書込みは待ち行列に積まない。
        try:
            pending = self._writers.submit(self._write_batches, partition, records, deadline)
        except BaseException:
            self._write_slots.release()
            raise
        pending.add_done_callback(lambda _: self._write_slots.release())
        started = monotonic()
        wait = max(0, deadline - started)
        if budget is not None:
            # 枠を取れた書込みは継続する。後続の検査を DB の待ち時間で止めない。
            if budget.write_wait <= 0:
                return
            wait = min(wait, budget.write_wait)
        try:
            pending.result(timeout=wait)
        except TimeoutError:
            if budget is None or monotonic() >= deadline:
                pending.cancel()
            raise
        finally:
            if budget is not None:
                budget.write_wait = max(0, budget.write_wait - (monotonic() - started))

    def _write_batches(self, partition, records, deadline):
        if deadline <= monotonic():
            raise TimeoutError()
        container = self._open()
        # 1断片は最大4800 UTF-16単位。交互に1単位ずつマスクする最悪ケースでも
        # 32件のトランザクションは Cosmos の2 MiB制限に収まる。
        for start in range(0, len(records), 32):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError()
            operations = [("upsert", (row,)) for row in records[start:start + 32]]
            container.execute_item_batch(operations, partition_key=partition,
                                         timeout=remaining, connection_timeout=remaining, read_timeout=remaining)

    def close(self):
        self._writers.shutdown(wait=True)
        self._stack.close()


class PiiBackend:
    @classmethod
    def from_environment(cls, settings):
        keys = ("PII_COSMOS_ENDPOINT", "PII_COSMOS_DATABASE", "PII_COSMOS_CONTAINER", "PII_LANGUAGE_ENDPOINT")
        endpoint, database, container, language = (os.environ.get(key, "") for key in keys)
        if not any((endpoint, database, container, language)):
            return None
        endpoint, language = https_url(endpoint, origin=True), https_url(language, origin=True)
        if not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name) for name in (database, container)):
            raise ValueError("Invalid PII persistence configuration")
        secret = hmac.digest(settings.shared_key.encode(), b"credential-broker/pii-receipts/v1", "sha256")
        with ExitStack() as resources:
            credential = resources.enter_context(ManagedIdentityCredential(
                client_id=settings.managed_identity_client_id, retry_total=0))
            http = resources.enter_context(httpx.Client(trust_env=False, follow_redirects=False))
            store = CosmosReceipts(endpoint, database, container, credential)
            resources.callback(store.close)
            reuse = PiiReuse(secret, POLICY, store, LanguageDetector(language, credential, http))
            return cls(reuse, resources.pop_all(), store)

    def __init__(self, reuse, resources, store):
        self._reuse, self._resources, self._store = reuse, resources, store

    def ensure_ready(self):
        self._store.ensure_ready()

    def close(self):
        self._resources.close()

    @staticmethod
    def validate_caller(version, principal):
        if type(version) is not int or version != 1:
            raise ValueError("Invalid PII request version")
        if not isinstance(principal, str):
            raise ValueError("Invalid verified caller")
        if principal.startswith("subscription:"):
            storage_fields(principal.removeprefix("subscription:"))
        else:
            UserCaller.parse(principal)
    def mask_spans(self, payload, *, deadline):
        principal = payload["callerId"]
        self.validate_caller(payload["schemaVersion"], principal)
        docs = payload["documents"]
        if not isinstance(docs, list):
            raise ValueError("Invalid PII documents")
        if len(docs) > 4096:
            raise PiiLimitError()
        return {"schemaVersion": 1, "documents": self.inspect_batch(principal, docs, start=0, deadline=deadline)}

    def inspect_batch(self, principal, docs, *, start, deadline, budget=None):
        fragments = []
        for idx, doc in enumerate(docs, start):
            if not isinstance(doc, dict) or set(doc) != {"id", "language", "text"} or doc["id"] != str(idx):
                raise ValueError("Invalid PII document")
            fragments.append((doc["language"], doc["text"]))
        spans = self._reuse.inspect(principal, fragments, deadline=deadline, budget=budget)
        return [
            {"id": str(i), "spans": [{"offset": start, "length": length} for start, length in ranges]}
            for i, ranges in enumerate(spans, start)]
