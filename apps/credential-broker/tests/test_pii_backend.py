"""内部 HTTP の信頼境界と、Azure の応答から作る本文非保持の検査記録を確かめる。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from credential_broker.app import create_app
from credential_broker.pii_backend import CosmosReceipts, PiiBackend
from credential_broker.pii_language import LanguageDetector, mask_ranges
from credential_broker.pii_reuse import InspectionBudget, PiiReuse
from credential_broker.pii_rules import MODEL_VERSION, POLICY
from credential_broker.pii_stream import SpanResponse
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
        assert str(request.url) == "https://example.com/language/:analyze-text?api-version=2026-05-01"
        assert request.headers["Authorization"].startswith("Bearer ")
        body = json.loads(request.content)
        assert body["kind"] == "PiiEntityRecognition"
        assert body["parameters"] == {
            "loggingOptOut": True,
            "modelVersion": "2026-05-01",
            "stringIndexType": "Utf16CodeUnit",
        }
        docs = body["analysisInput"]["documents"]
        assert 0 < len(docs) <= 5
        rows = []
        for doc in docs:
            self.analysed.append(doc["text"])
            rows.append({"id": doc["id"], "warnings": [], "entities": [
                {"offset": 2, "length": 1, "category": "Email"}] if doc["text"].startswith("😀") else []})
        return httpx.Response(200, json={"kind": "PiiEntityRecognitionResults",
            "results": {"modelVersion": MODEL_VERSION, "errors": [], "documents": rows[::-1]}})


class LanguageMaskTests(unittest.TestCase):
    def spans(self, text, entities):
        reply = {"kind": "PiiEntityRecognitionResults", "results": {
            "modelVersion": MODEL_VERSION, "errors": [], "documents": [
                {"id": "0", "warnings": [], "entities": entities}]}}
        return mask_ranges(reply, [("en", text)])[0]

    def test_preserves_selected_categories_and_generic_quantities(self):
        for tag in ("Person", "Organization", "JPMyNumberCorporate", "Age", "City", "State",
                    "GPE", "Location", "Airport", "URL", "SWIFTCode", "ABARoutingNumber", "SortCode",
                    "Date", "DateOfBirth", "ExpirationDate", "IPAddress", "PersonType", "DateTime", "Quantity"):
            with self.subTest(category=tag):
                entity = {"category": tag, "confidenceScore": 1.0, "offset": 0, "length": 6}
                self.assertEqual([], self.spans("sample", [entity]))

        for category, kind in (
                ("DateTime", "Date"), ("DateTime", "DateAndTime"), ("DateTime", "DateOfBirth"),
                ("DateTime", "ExpirationDate"), ("Quantity", "Age"), ("Quantity", "Number"),
                ("Numeric", "Age"), ("Numeric", "Quantity"), ("Numeric", "Number")):
            with self.subTest(category=category, kind=kind):
                entity = {"category": category, "type": kind, "offset": 0, "length": 4}
                self.assertEqual([], self.spans("1234", [entity]))

    def test_masks_returned_sensitive_ranges_without_a_score_threshold(self):
        for category, kind in (
                ("PhoneNumber", "PhoneNumber"), ("Email", "Email"), ("Address", "Address"),
                ("BankAccountNumber", "BankAccountNumber"), ("DriversLicenseNumber", "DriversLicenseNumber"),
                ("JPMyNumberPersonal", "JPMyNumberPersonal"), ("Numeric", "BankAccountNumber"),
                ("Numeric", "Unknown"), ("Numeric", None), ("Unknown", "Age"), (None, None)):
            with self.subTest(category=category, kind=kind):
                entity = {"category": category, "type": kind, "offset": 0, "length": 4,
                          "confidenceScore": 0.1}
                self.assertEqual([[0, 4]], self.spans("1234", [entity]))

    def test_overlapping_job_title_cannot_expose_an_email_address(self):
        email = "editor@example.com"
        entities = [{"category": "PersonType", "offset": 0, "length": 6},
                    {"category": "Email", "offset": 0, "length": len(email)}]
        self.assertEqual([[0, len(email)]], self.spans(email, entities))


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

    def post(self, client, texts, key=KEY, route="mask-spans"):
        request = {"schemaVersion": 1, "callerId": "subscription:example",
                   "documents": [{"id": str(i), "language": "en", "text": text} for i, text in enumerate(texts)]}
        return client.post("/internal/pii/" + route, headers={"X-Core-Broker-Key": key}, json=request)

    def test_responses_stream_preserves_large_replay_and_global_ids(self):
        # 4096件、8 MiB、1024新規断片の各境界を1件の通常の Responses 検査で越える。
        history = ["😀" + str(i) + "x" * 4190 for i in range(1025)]
        texts = history * 4
        with self.client() as client:
            self.assertEqual(200, client.get("/health/pii-masking-v2").status_code)
            self.assertEqual(401, self.post(client, ["x"], "incorrect", "mask-response-spans").status_code)
            response = self.post(client, texts, route="mask-response-spans")
            self.assertEqual(200, response.status_code)
            rows = response.json()["documents"]
            self.assertEqual([str(i) for i in range(len(texts))], [row["id"] for row in rows])
            self.assertTrue(all(row["spans"] == [{"offset": 2, "length": 1}] for row in rows))
            self.assertCountEqual(history, self.azure.analysed)
            self.assertEqual(413, self.post(client, texts).status_code)

    def test_responses_stream_rejects_malformed_tail_and_reuses_one_retry(self):
        route = "/internal/pii/mask-response-spans"
        headers = {"X-Core-Broker-Key": KEY, "Content-Type": "application/json"}
        def payload(docs):
            return json.dumps({"schemaVersion": 1, "callerId": "subscription:example", "documents": [
                {"id": str(i), "language": "en", "text": item} for i, item in enumerate(docs)]})
        with self.client() as client, patch("credential_broker.pii_stream.BATCH_DOCUMENTS", 1):
            for malformed in [
                payload(["x", "y"]).replace('"id": "1"', '"id": "0"'),
                payload(["x", "y"]).replace('"text": "y"', '"text": "y","text":"duplicate"'),
                payload(["x", "y"])[:-2], payload(["x"]) + "{}",
                payload(["x"]).replace("]}", ",]}"),
            ]:
                result = client.post(route, headers=headers, content=malformed)
                self.assertEqual(400, result.status_code)
                self.assertNotIn("documents", result.json())
            calls = []
            def flaky(request):
                text = json.loads(request.content)["analysisInput"]["documents"][0]["text"]
                calls.append(text)
                return httpx.Response(504) if calls.count(text) == 1 else self.azure.language(request)
            self.call = flaky
            with patch("credential_broker.pii_language.Event.wait", return_value=False):
                result = client.post(route, headers=headers, content=payload(["new-a", "new-b"]))
            self.assertEqual(503, result.status_code)
            self.assertNotIn("documents", result.json())
            self.assertEqual(["new-a", "new-a", "new-b"], calls)

    def test_responses_stream_handles_split_utf8_and_rejects_invalid_encoding(self):
        route = "/internal/pii/mask-response-spans"
        headers = {"X-Core-Broker-Key": KEY, "Content-Type": "application/json"}
        payload = json.dumps({"callerId": "subscription:example", "schemaVersion": 1, "documents": [
            {"language": "ja", "id": "0", "text": "😀あ"}]}, ensure_ascii=False).encode("utf-8")
        # デコーダーのブロック末尾に絵文字のUTF-8の1バイト目を置く。
        boundary = payload.index("😀".encode()) + 1
        with self.client() as client, patch("credential_broker.pii_stream.BLOCK_BYTES", boundary):
            result = client.post(route, headers=headers, content=payload)
            self.assertEqual([{"id": "0", "spans": [{"offset": 2, "length": 1}]}], result.json()["documents"])
            result = client.post(route, headers=headers, content=payload.replace("あ".encode(), b"\xff"))
            self.assertEqual(400, result.status_code)
            self.assertNotIn("documents", result.json())

    def test_optional_receipt_wait_is_shared_while_available_writers_keep_saving(self):
        store = CosmosReceipts("https://example.com", "test", "receipts", Mock())
        self.addCleanup(store.close)
        clock = [100.0]
        def wait_for_receipt(timeout):
            if clock[0] == 100:
                clock[0] += 0.125
                return
            clock[0] += timeout
            raise TimeoutError()
        budget = InspectionBudget(write_wait=0.5)
        with patch.object(store, "_writers") as writers, \
                patch("credential_broker.pii_backend.monotonic", side_effect=lambda: clock[0]):
            job = writers.submit.return_value
            job.result.side_effect = wait_for_receipt
            store.write_many("p", [], deadline=200, budget=budget)
            self.assertEqual(0.375, budget.write_wait)
            with self.assertRaises(TimeoutError):
                store.write_many("p", [], deadline=200, budget=budget)
            self.assertEqual(0, budget.write_wait)
            store.write_many("p", [], deadline=200, budget=budget)
            self.assertEqual(3, writers.submit.call_count)
            self.assertEqual(2, job.result.call_count)
            job.cancel.assert_not_called()

    def test_slow_or_disconnected_reader_holds_slot_until_spool_closes(self):
        send_stream = SpanResponse.stream_response
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect), self.client() as client:
                client.app.state.pii_capacity = asyncio.Semaphore(1)
                paused, resume, spools = Event(), Event(), []
                async def stream(response, send):
                    spools.append(response.spool)
                    async def slow_send(message):
                        if message.get("body"):
                            paused.set()
                            self.assertTrue(await asyncio.to_thread(resume.wait, 5))
                            if disconnect:
                                raise OSError("Synthetic disconnect")
                        await send(message)
                    await send_stream(response, slow_send)
                with patch.object(SpanResponse, "stream_response", stream), ThreadPoolExecutor(1) as worker:
                    active = worker.submit(self.post, client, ["a"], KEY, "mask-response-spans")
                    try:
                        self.assertTrue(paused.wait(5))
                        self.assertEqual(503, self.post(client, ["b"]).status_code)
                        self.assertFalse(spools[0].closed)
                    finally:
                        resume.set()
                    if disconnect:
                        # 途中切断後は既に送信したヘッダーの状態を検査しない。
                        active.exception(timeout=5)
                    else:
                        self.assertEqual(200, active.result(timeout=5).status_code)
                self.assertTrue(spools[0].closed)
                self.assertEqual(200, self.post(client, ["c"]).status_code)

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
                ({"entities": [{"category": "Person", "offset": 0, "length": 90}]}, 502),
                ({"entities": [{"category": "PersonType", "offset": -1, "length": 1}]}, 502),
                ({"entities": [{"category": "Numeric", "type": "Age", "offset": 2, "length": 3}]}, 502)]:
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
            self.assertEqual(503, client.get("/health/pii-masking-v2").status_code)
            self.assertEqual(503, self.post(client, ["test"]).status_code)
