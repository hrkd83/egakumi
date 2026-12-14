"""内部 HTTP の信頼境界と、Azure の応答から作る本文非保持の検査記録を確かめる。"""
from contextlib import ExitStack
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from credential_broker.app import create_app
from credential_broker.pii_backend import CosmosReceipts, PiiBackend
from credential_broker.pii_language import LanguageDetector, MODEL_VERSION, POLICY
from credential_broker.pii_reuse import PiiReuse
from _broker_support import BrokerTestCase, KEY


class AzureDouble:
    def __init__(self):
        self.rows, self.analysed = {}, []

    def read_items(self, items, **kwargs):
        return [self.rows[item] for item in items if item in self.rows]

    def read(self):
        return {"partitionKey": {"paths": ["/pk"]}}

    def execute_item_batch(self, operations, partition_key, **kwargs):
        for verb, (row,) in operations:
            assert verb == "upsert" and partition_key == row["pk"]
            self.rows[(row["id"], row["pk"])] = row

    def language(self, request):
        assert request.headers["Authorization"].startswith("Bearer ")
        body = json.loads(request.content)
        assert body["parameters"] == {"loggingOptOut": True, "modelVersion": MODEL_VERSION,
                                      "stringIndexType": "Utf16CodeUnit"}
        docs = body["analysisInput"]["documents"]
        assert 0 < len(docs) <= 5
        rows = []
        for doc in docs:
            self.analysed.append(doc["text"])
            rows.append({"id": doc["id"], "warnings": [], "entities": [
                {"offset": 2, "length": 1, "category": "Email"}] if doc["text"].startswith("😀") else []})
        return httpx.Response(200, json={"kind": "PiiEntityRecognitionResults",
            "results": {"modelVersion": MODEL_VERSION, "errors": [], "documents": rows[::-1]}})


class PiiBackendTests(BrokerTestCase):
    def setUp(self):
        super().setUp()
        self.azure = AzureDouble()
        self.call = self.azure.language

    def client(self):
        stack = ExitStack()
        http = stack.enter_context(httpx.Client(transport=httpx.MockTransport(lambda req: self.call(req))))
        credential = Mock()
        credential.get_token.return_value = SimpleNamespace(token="synthetic")
        store = CosmosReceipts("https://example.com", "test", "receipts", credential)
        stack.callback(store.close)
        store._container = self.azure
        service = PiiReuse(b"x" * 32, POLICY, store, LanguageDetector("https://example.com", credential, http))
        self.addCleanup(stack.close)
        return TestClient(create_app(self.service, pii_backend=PiiBackend(service, stack, store)))

    def post(self, client, texts, key=KEY):
        request = {"schemaVersion": 1, "callerId": "subscription:example",
                   "documents": [{"id": str(i), "language": "en", "text": text} for i, text in enumerate(texts)]}
        return client.post("/internal/pii/mask-spans", headers={"X-Core-Broker-Key": key}, json=request)

    def test_cold_process_reuses_records_and_validated_utf16_offsets(self):
        before = ["😀a"] + ["public " + str(i) for i in range(8)]
        with self.client() as client:
            self.assertEqual(200, client.get("/health/pii-masking-v1").status_code)
            self.assertEqual(401, self.post(client, before, "incorrect").status_code)
            self.assertEqual([], self.azure.analysed)
            first = self.post(client, before)
            self.assertEqual(200, first.status_code)
            self.assertEqual([{"offset": 2, "length": 1}], first.json()["documents"][0]["spans"])
        self.assertCountEqual(before, self.azure.analysed)
        self.azure.analysed.clear()
        with self.client() as fresh:
            second = self.post(fresh, before + ["extra"])
            self.assertEqual(200, second.status_code)
            self.assertEqual(first.json()["documents"], second.json()["documents"][:-1])
            self.assertEqual(["extra"], self.azure.analysed)
        for row in self.azure.rows.values():
            self.assertEqual({"pk", "id", "units", "spans", "mac"}, set(row))

    def test_failure_modes_stop_before_returning_partial_or_empty_results(self):
        base = {"kind": "PiiEntityRecognitionResults", "results": {
            "modelVersion": MODEL_VERSION, "errors": [], "documents": [
                {"id": "0", "warnings": [], "entities": []}]}}
        with self.client() as client:
            for change, expected in [
                ({"warnings": [{"code": "DocumentTruncated"}]}, 413),
                ({"warnings": [{"code": "other"}]}, 502), ({"id": "2"}, 502),
                ({"entities": [{"category": "Person", "offset": 0, "length": 90}]}, 502)]:
                def reply(request):
                    data = json.loads(json.dumps(base))
                    data["results"]["documents"][0].update(change)
                    return httpx.Response(200, json=data)
                self.call = reply
                response = self.post(client, ["test"])
                self.assertEqual(expected, response.status_code)
                self.assertNotIn("documents", response.json())
            self.call = lambda req: httpx.Response(429)
            self.assertEqual(503, self.post(client, ["test"]).status_code)
        self.assertEqual({}, self.azure.rows)

    def test_retry_uses_same_documents_and_only_one_budget(self):
        calls = []
        def flaky(request):
            calls.append(request.content)
            return httpx.Response(504) if len(calls) == 1 else self.azure.language(request)
        self.call = flaky
        with self.client() as client, patch("credential_broker.pii_language.Event.wait", return_value=False):
            self.assertEqual(200, self.post(client, ["new"]).status_code)
            self.assertEqual([calls[0], calls[0]], calls)
            self.call = lambda req: httpx.Response(504)
            self.assertEqual(503, self.post(client, ["another"]).status_code)

    def test_blocked_receipt_write_preserves_mask_and_does_not_queue(self):
        started, release, complete = Event(), Event(), Event()
        write = self.azure.execute_item_batch

        def blocked_write(operations, partition_key, **kwargs):
            started.set()
            if release.wait(5):
                write(operations, partition_key, **kwargs)
                complete.set()

        with patch("credential_broker.pii_backend.RECEIPT_WRITE_WORKERS", 1), \
                patch("credential_broker.pii_backend.RECEIPT_WRITE_SECONDS", 0.5), \
                patch.object(self.azure, "execute_item_batch", side_effect=blocked_write) as writes:
            try:
                with self.client() as client:
                    response = self.post(client, ["😀a"])
                    self.assertTrue(started.is_set())
                    self.assertFalse(complete.is_set())
                    self.assertEqual(200, response.status_code)
                    self.assertEqual([{"offset": 2, "length": 1}], response.json()["documents"][0]["spans"])
                    self.assertEqual(200, self.post(client, ["additional sample"]).status_code)
                    self.assertEqual(1, writes.call_count)
            finally:
                release.set()
            self.assertTrue(complete.wait(3))

    def test_missing_configuration_leaves_other_broker_features_available(self):
        with TestClient(create_app(self.service)) as client:
            self.assertEqual(200, client.get("/health").status_code)
            self.assertEqual(503, client.get("/health/pii-masking-v1").status_code)
            self.assertEqual(503, self.post(client, ["test"]).status_code)
