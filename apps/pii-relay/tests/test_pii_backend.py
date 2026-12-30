"""Azure SDK の境界を合成応答に置き換え、検出結果・書込み・再試行を検証する。"""
from datetime import datetime, timezone
from email.utils import format_datetime
import json
import os
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import httpx

from pii_relay.masking import MaskError, create_backend, mask_payload
from pii_relay.pii_backend import CosmosReceipts
from pii_relay.pii_language import LanguageDetector, mask_ranges, retry_after
from pii_relay.pii_reuse import InspectionBudget, PiiDetectionError, PiiReuse, PiiUnavailable
from pii_relay.pii_rules import MODEL_VERSION


def reply(entities):
    return {
        "kind": "PiiEntityRecognitionResults",
        "results": {
            "modelVersion": MODEL_VERSION, "errors": [],
            "documents": [{"id": str(i), "warnings": [], "entities": values}
                          for i, values in enumerate(entities)],
        },
    }


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.success = httpx.Response(200, json=reply([[{"offset": 0, "length": 3, "category": "Email"}]]))
        self.http = Mock()
        credential = Mock()
        credential.get_token.return_value.token = "synthetic"
        self.detector = LanguageDetector("https://language.invalid", credential, self.http)
        self.doc = [("en", "ordinary sample")]

    def test_keep_categories_and_mask_unknown_entities(self):
        for category, kind in (("Person", None), ("IPAddress", None), ("Numeric", "Quantity")):
            self.assertEqual(mask_ranges(reply([[{"category": category, "type": kind, "offset": 1,
                                                   "length": 2}]]), self.doc), [[]])
        entities = [{"offset": 0, "length": 1, "category": "Unknown"},
                    {"offset": 1, "length": 3, "category": "Numeric", "type": "Other"}]
        self.assertEqual(mask_ranges(reply([entities]), [("ja", "😀合成")]), [[[0, 2], [0, 4]]])
        with self.assertRaises(PiiDetectionError):
            mask_ranges(reply([[], []]), self.doc)

    def test_429_waits_for_retry_after_and_reuses_one_budget(self):
        busy = httpx.Response(429, headers={"Retry-After": "2"})
        self.http.post.side_effect = [busy, self.success, busy]
        options = dict(deadline=monotonic() + 10, retry_budget=InspectionBudget().retry)
        with patch("pii_relay.pii_language.Event.wait") as wait:
            self.assertEqual(self.detector(self.doc, **options), [[[0, 3]]])
            with self.assertRaises(PiiUnavailable):
                self.detector(self.doc, **options)
        wait.assert_called_once_with(2)
        self.assertEqual(self.http.post.call_count, 3)
        one, two, _ = self.http.post.call_args_list
        self.assertEqual(one.kwargs["json"], two.kwargs["json"])
        self.assertTrue(one.kwargs["json"]["parameters"]["loggingOptOut"])

    def test_429_honors_http_date_and_never_shortens_wait_to_fit(self):
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)
        date = format_datetime(now, usegmt=True)
        with patch("pii_relay.pii_language.time.time", return_value=now.timestamp() - 3):
            self.assertEqual(retry_after(httpx.Response(429, headers={"Retry-After": date})), 3)
        for value in ("20", "-1", "broken", "1, 2"):
            self.http.post.reset_mock()
            self.http.post.return_value = httpx.Response(429, headers={"Retry-After": value})
            with self.assertRaises(PiiUnavailable):
                self.detector(self.doc, deadline=monotonic() + 5)
            self.http.post.assert_called_once()

    def test_incomplete_inspection_is_never_forwarded(self):
        for response, status in [
            (httpx.Response(413), 413),
            (httpx.Response(429, headers={"Retry-After": "60"}), 503),
            (httpx.Response(200, json=reply([])), 502),
            (httpx.Response(200, json={"kind": "PiiEntityRecognitionResults",
                                      "results": {"modelVersion": MODEL_VERSION, "errors": [{}]}}), 422),
        ]:
            self.http.post.return_value = response
            store = Mock(read_many=Mock(return_value={}))
            backend = PiiReuse(bytes(range(32)), "synthetic", store, self.detector)
            with self.assertRaises(MaskError) as error:
                mask_payload({"input": "sample"}, "responses", "subscription:demo", backend,
                             deadline=monotonic() + 15)
            self.assertEqual(error.exception.status_code, status)
            store.write_many.assert_not_called()

    def test_non_success_and_expired_replies(self):
        self.http.post.side_effect = [httpx.ConnectError("synthetic"), self.success]
        with patch("pii_relay.pii_language.Event.wait") as wait:
            self.assertEqual(self.detector(self.doc, deadline=monotonic() + 10), [[[0, 3]]])
        wait.assert_called_once_with(1)
        with patch("pii_relay.pii_language.time.monotonic", side_effect=[1, 2, 4]):
            self.http.post.side_effect = [self.success]
            with self.assertRaises(PiiUnavailable):
                self.detector(self.doc, deadline=3)

    def test_receipt_persistence_failure_does_not_cancel_completed_detection(self):
        store = CosmosReceipts("https://cosmos.invalid", "db", "receipts", Mock())
        self.addCleanup(store.close)
        container = Mock()
        container.read_items.return_value = []
        container.execute_item_batch.side_effect = TimeoutError()
        self.http.post.return_value = self.success
        with patch.object(store, "_open", return_value=container), self.assertLogs("pii_relay.pii_reuse", "WARNING"):
            backend = PiiReuse(bytes(range(32)), "synthetic", store, self.detector)
            self.assertEqual(backend.inspect("subscription:demo", self.doc), [[[0, 3]]])
            container.execute_item_batch.assert_called_once()
            operations = container.execute_item_batch.call_args.args[0]
            self.assertNotIn("ordinary sample", json.dumps(operations))
            self.assertNotIn("subscription:demo", json.dumps(operations))

    def test_startup_requires_fixed_origins_and_independent_key(self):
        config = {
            "PII_LANGUAGE_ENDPOINT": "https://language.invalid",
            "PII_COSMOS_ENDPOINT": "https://cosmos.invalid", "PII_COSMOS_DATABASE": "db",
            "PII_COSMOS_CONTAINER": "receipts", "PII_RECEIPT_KEY": "test" * 10,
            "AZURE_CLIENT_ID": str(UUID(int=1)),
        }
        for field, value in (("PII_RECEIPT_KEY", ""), ("PII_LANGUAGE_ENDPOINT", "http://language.invalid"),
                             ("PII_COSMOS_ENDPOINT", "https://cosmos.invalid/path"),
                             ("AZURE_CLIENT_ID", "invalid")):
            with patch.dict(os.environ, {**config, field: value}, clear=True), self.assertRaises(ValueError):
                create_backend()
        with patch.dict(os.environ, config, clear=True), patch("pii_relay.pii_backend.ManagedIdentityCredential"), \
                patch("pii_relay.pii_backend.httpx.Client"), patch("pii_relay.pii_backend.configure_pii_logging"):
            backend = create_backend()
            backend.close()
