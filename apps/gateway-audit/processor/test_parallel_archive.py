"""Parallel ingestion from synthetic Capture Avro, with no Azure connection."""

import base64
import gzip
import io
import json
import os
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastavro import reader

from capture_request import read_request
from index_archive import run
from parallel_job import ParallelArchive, main, receipt_name, settings
from request_history import RequestHistory
from test_capture_request import AUDIT_ID, BODY, chunk, terminal
from test_processor import PREFIX, avro
from test_request_history import MemoryStore, KEY


class ParallelArchiveTests(unittest.TestCase):
    def setUp(self):
        self.created = datetime.now(UTC).replace(minute=30, second=0, microsecond=0) - timedelta(hours=1)
        self.name = PREFIX + self.created.strftime("%Y/%m/%d/%H/%M/00/0.avro")
        self.entry = SimpleNamespace(name=self.name, creation_time=self.created, blob_type="BlockBlob")
        self.end = terminal() | {"operationId": "responses-create", "codexClient": True,
                                 "observedAt": self.created.isoformat()}
        self.data = {}
        self.store = MemoryStore()
        self.store.container = Mock()
        self.archive = Mock()
        self.archive.get_blob_client.side_effect = self.blob
        self.archive.list_blob_names.side_effect = lambda name_starts_with: [
            name for name in self.data if name.startswith(name_starts_with)]
        self.history = RequestHistory(self.store, KEY, "synthetic", 21)
        self.job = ParallelArchive(self.archive, PREFIX, reader, self.history,
                                   self.created - timedelta(minutes=5))

    def blob(self, name):
        result = Mock()
        result.download_blob.return_value.chunks.side_effect = lambda: iter([self.data[name]])
        return result

    def receipt(self):
        return json.loads(gzip.decompress(self.store.data[receipt_name(self.name)][32:]))

    def test_terminal_only_opt_in_preserves_sse_and_rechecks_the_same_request(self):
        record = avro(chunk(0, BODY), self.end, dict(chunk(0, b"data: done"), direction="response",
                                                    mediaType="sse"))
        self.data[self.name] = record
        self.assertEqual(self.job.index_blob(self.entry)["historyVerified"], 1)
        original = dict(self.store.data)
        self.job.index_blob(self.entry)
        self.assertEqual(self.store.data, original)
        self.assertEqual(self.data[self.name], record)
        self.assertEqual(self.receipt()["requests"], {AUDIT_ID: "history"})
        self.assertEqual(self.history.restore(AUDIT_ID, self.created), BODY)

    def test_join_capture_windows_on_the_same_partition_only(self):
        prior = PREFIX + (self.created - timedelta(minutes=1)).strftime("%Y/%m/%d/%H/%M/00/")
        self.data[prior + "0.avro"] = avro(chunk(0, BODY[:10]))
        self.data[prior + "1.avro"] = b"never read"
        self.data[self.name] = avro(dict(self.end, sequence=2), chunk(1, BODY[10:]))
        self.assertEqual(self.job.index_blob(self.entry)["historyVerified"], 1)
        self.assertEqual(self.history.restore(AUDIT_ID, self.created), BODY)

    def test_unmarked_clients_unsupported_operations_and_disconnect_stay_in_capture(self):
        events = [terminal(), self.end | {"codexClient": False}, self.end | {"operationId": "other"},
                  self.end | {"complete": False}, self.end | {"direction": "response"}]
        self.data[self.name] = avro(chunk(0, BODY), *events)
        self.assertEqual(self.job.index_blob(self.entry)["captureConfirmed"], 1)
        self.assertFalse(self.receipt()["requests"])
        self.assertFalse(self.store.manifests())

    def test_responses_websocket_event_array_reassembles_and_stays_in_capture(self):
        body = b'[{"type":"response.create","previous_response_id":"example","input":[]}]'
        turn = {"connectionId": "c" * 32, "turnSequence": 1, "observedAt": self.created.isoformat()}
        end = terminal(2, len(body)) | turn | {"operationId": "responses-ws"}
        source = avro(chunk(1, body[10:]) | turn, end, chunk(0, body[:10]) | turn)
        self.data[self.name] = source
        self.assertEqual(self.job.index_blob(self.entry)["captureConfirmed"], 1)
        self.assertFalse(self.receipt()["requests"])
        self.assertFalse(self.store.manifests())
        events = (json.loads(row["Body"]) for row in reader(io.BytesIO(self.data[self.name])))
        self.assertEqual(read_request(events, AUDIT_ID), body)

    def test_unsupported_body_records_fallback(self):
        self.data[self.name] = avro(chunk(0, b"!" * len(BODY)), self.end)
        self.assertEqual(self.job.index_blob(self.entry)["captureFallback"], 1)
        self.assertEqual(self.receipt()["requests"], {AUDIT_ID: "capture"})
        self.assertFalse(self.store.manifests())

    def test_late_arrival_gets_converted_on_replay(self):
        self.data[self.name] = avro(self.end)
        self.assertEqual(self.job.index_blob(self.entry)["historyPending"], 1)
        self.assertNotIn(receipt_name(self.name), self.store.data)
        prior = self.created - timedelta(minutes=1)
        self.data[PREFIX + prior.strftime("%Y/%m/%d/%H/%M/00/0.avro")] = avro(chunk(0, BODY))
        self.assertEqual(self.job.index_blob(self.entry)["historyVerified"], 1)
        self.assertEqual(self.history.restore(AUDIT_ID, self.created), BODY)

    def test_unknown_event_does_not_block_later_requests(self):
        self.data[self.name] = avro({"schemaVersion": 999}, chunk(0, BODY), self.end)
        result = self.job.index_blob(self.entry)
        self.assertEqual(result["invalidAuditRecord"], 1)
        self.assertEqual(result["historyVerified"], 1)

    def test_listed_receipt_requires_verified_readback(self):
        name = receipt_name(self.name)
        self.data[self.name] = avro(chunk(0, BODY), self.end)
        self.job.index_blob(self.entry)
        self.store.container.list_blobs.return_value = [SimpleNamespace(name=name)]
        self.assertEqual(list(self.job.missing_indexes(PREFIX, [self.entry])), [])
        self.store.data[name] = b"not a valid receipt"
        with self.assertRaises(ValueError):
            list(self.job.missing_indexes(PREFIX, [self.entry]))

    def test_uncertain_storage_does_not_commit_receipt_and_retry_recovers(self):
        self.data[self.name] = avro(chunk(0, BODY), self.end)
        with patch.object(self.store, "put", side_effect=ValueError("retention not verified")):
            with self.assertRaises(ValueError):
                self.job.index_blob(self.entry)
        self.assertFalse(self.store.data)
        with patch.object(self.history, "restore", return_value=b"wrong"):
            with self.assertRaises(RuntimeError):
                self.job.index_blob(self.entry)
        self.assertNotIn(receipt_name(self.name), self.store.data)
        self.assertEqual(self.job.index_blob(self.entry)["historyVerified"], 1)

    def test_pre_start_data_is_never_read(self):
        self.job.start = self.created + timedelta(minutes=1)
        self.assertEqual(self.job.index_blob(self.entry), {"beforeStart": 1})
        self.archive.get_blob_client.assert_not_called()
        self.assertFalse(self.store.data)

    def test_start_floor_limits_primary_and_replay_and_failure_preserves_cursor(self):
        checkpoint = Mock()
        from index_archive import Cursor
        checkpoint.load.side_effect = lambda key, fallback, step: Cursor(fallback)
        self.job.list_page = Mock(return_value=([self.entry], None))
        self.job.missing_indexes = Mock(return_value=[self.entry])
        self.job.index_blob = Mock(side_effect=OSError("retry"))
        with self.assertRaises(OSError):
            run(self.job, checkpoint, 7, 60, 30, 1, self.created + timedelta(minutes=6),
                start_at=self.created)
        checkpoint.save.assert_not_called()
        self.assertEqual(self.job.list_page.call_args.args[0], PREFIX + self.created.strftime("%Y/%m/%d/%H/%M/"))

    def test_only_report_fixed_status_on_error(self):
        with (patch("parallel_job.execute", side_effect=OSError("synthetic private content")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(main(), 1)
        self.assertEqual(json.loads(errors.getvalue()), {"historyUnconfirmed": 1})

    def test_storage_endpoint_and_key_must_match_the_development_plan(self):
        config = dict(AUDIT_STORAGE_ID="/storageAccounts/synthetic", AUDIT_STORAGE_ACCOUNT_URL="https://synthetic.example.com/",
                      AUDIT_ARCHIVE_CONTAINER="gateway-audit-payload", AUDIT_HISTORY_CONTAINER="gateway-audit-history",
                      AUDIT_CHECKPOINT_CONTAINER="gateway-audit-state", AUDIT_RETENTION_DAYS="21", AUDIT_REPLAY_DAYS="7",
                      AUDIT_HISTORY_KEY=base64.b64encode(KEY).decode(), AUDIT_CAPTURE_NAMESPACE="example",
                      AUDIT_EVENT_HUB_NAME="example", AUDIT_START_UTC="2025-01-01T12:00:00Z")
        with patch.dict(os.environ, config), patch("parallel_job.BLOB_SUFFIX", "example.com"):
            self.assertEqual(settings()[4], KEY)
            for key, value in (("AUDIT_STORAGE_ACCOUNT_URL", "https://example.invalid/"),
                               ("AUDIT_RETENTION_DAYS", "1"), ("AUDIT_HISTORY_KEY", "AA=="),
                               ("AUDIT_HISTORY_CONTAINER", "gateway-audit-index")):
                with patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                    settings()
