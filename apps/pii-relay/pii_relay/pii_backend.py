"""専用のマネージド ID で Azure Language と Cosmos DB に接続する。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import re
from threading import BoundedSemaphore, Lock
from time import monotonic

import httpx
from azure.cosmos import CosmosClient
from azure.cosmos.documents import ConnectionPolicy, RetryOptions
from azure.identity import ManagedIdentityCredential

from .pii_language import LanguageDetector
from .pii_rules import POLICY
from .pii_reuse import PiiReuse, RECEIPT_WRITE_SECONDS, configure_pii_logging
from urllib.parse import urlsplit
from uuid import UUID


# 任意の記録保存用ワーカー。空きがなければ保存を省略し、検査結果は返す。
RECEIPT_WRITE_WORKERS = min(32, (os.cpu_count() or 1) + 4)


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
                # DB から取得できない場合も Language で再検査できるよう初期化を遅延する。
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
        rows = self._open().read_items([(key, partition) for key in ids], max_concurrency=1)
        return {row["id"]: row for row in rows}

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


def _origin(key: str) -> str:
    value = os.environ.get(key, "")
    try:
        parsed = urlsplit(value)
        if (not parsed.hostname or not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname)
                or parsed.netloc.lower() not in (parsed.hostname, parsed.hostname + ":443")
                or parsed.scheme != "https" or parsed.path not in ("", "/")
                or "?" in value or "#" in value or not value.isprintable()):
            raise ValueError()
    except ValueError:
        raise ValueError("Invalid PII service origin") from None
    return value.rstrip("/")


class PiiBackend(PiiReuse):
    def __init__(self, key, store, detector, resources):
        super().__init__(key, POLICY, store, detector)
        self._resources = resources

    def close(self):
        self._resources.close()


def create_backend() -> PiiBackend:
    """接続設定と照合専用鍵を必須とし、他サービスの認証鍵を流用しない。"""
    endpoint = _origin("PII_COSMOS_ENDPOINT")
    language = _origin("PII_LANGUAGE_ENDPOINT")
    database = os.environ.get("PII_COSMOS_DATABASE", "")
    container = os.environ.get("PII_COSMOS_CONTAINER", "")
    client_id = os.environ.get("AZURE_CLIENT_ID", "")
    key = os.environ.get("PII_RECEIPT_KEY", "").encode("utf-8")
    if len(key) < 32 or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", n) for n in (database, container)):
        raise ValueError("Invalid PII receipt configuration")
    try:
        if not UUID(client_id).int or str(UUID(client_id)) != client_id.lower():
            raise ValueError()
    except ValueError:
        raise ValueError("Invalid PII managed identity") from None
    configure_pii_logging()
    with ExitStack() as resources:
        credential = resources.enter_context(ManagedIdentityCredential(client_id=client_id, retry_total=0))
        http = resources.enter_context(httpx.Client(trust_env=False, follow_redirects=False))
        store = CosmosReceipts(endpoint, database, container, credential)
        resources.callback(store.close)
        return PiiBackend(key, store, LanguageDetector(language, credential, http), resources.pop_all())
