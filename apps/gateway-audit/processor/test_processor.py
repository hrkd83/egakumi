"""Synthetic tests for Capture indexing and the opt-in inspection proof."""

import base64
import gzip
import io
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastavro import reader, writer

from index_archive import (
    AzureArchive, BlobStream, Checkpoint, Cursor, acquire_checkpoint, index_name, locator, main, reconcile_paths,
    reconcile_sequences, run, run_scan, unindexed, write_index,
)
from inspection_mock import Inspection, TransientInspectionError, mock_evaluate


AUDIT_ID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
UNAUTHORIZED_ID = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
TIME = "2026-01-03T10:23:15.0000000Z"
PREFIX = "example-namespace/payload-audit/"
BUCKET = PREFIX + "2026/01/03/10/23/"
SOURCE = BUCKET + "15/0.avro"


def record(kind, sequence, audit_id=AUDIT_ID, direction="response", **payload):
    return {"schemaVersion": 1, "kind": kind, "auditId": audit_id, "direction": direction,
            "sequence": sequence, "observedAt": TIME, **payload}


def chunk(sequence, data, **values):
    return record("chunk", sequence, bodyGzipBase64=base64.b64encode(gzip.compress(data)).decode(), **values)


def socket_terminal(turn, capture, sequence=1, direction="response", complete=False):
    return record("terminal", sequence, direction=direction, connectionId="c" * 32, turnSequence=0,
                  complete=complete, turnStatus=turn, captureStatus=capture)


def avro(*events):
    result = io.BytesIO()
    schema = {"name": "EventData", "type": "record", "fields": [
        {"name": "SequenceNumber", "type": "long"},
        {"name": "Offset", "type": "string"},
        {"name": "EnqueuedTimeUtc", "type": "string"},
        {"name": "SystemProperties", "type": {"type": "map", "values": "string"}},
        {"name": "Properties", "type": {"type": "map", "values": "string"}},
        {"name": "Body", "type": ["null", "bytes"]},
    ]}
    writer(result, schema, (
        {"SequenceNumber": sequence, "Offset": str(sequence), "EnqueuedTimeUtc": TIME,
         "SystemProperties": {}, "Properties": {"source": "synthetic"}, "Body": json.dumps(event).encode()}
        for sequence, event in enumerate(events)
    ))
    return result.getvalue()


class CaptureIndexTests(unittest.TestCase):
    def test_streams_real_avro_and_preserves_only_locator_fields(self):
        body = avro(chunk(0, b"synthetic-only-contents"), record("terminal", 1), {"schemaVersion": 99})
        out = io.BytesIO()
        with BlobStream(body[pos:pos + 13] for pos in range(0, len(body), 13)) as stream:
            self.assertEqual(write_index(reader(stream), SOURCE, out), (1, 1))

        lines = gzip.decompress(out.getvalue()).splitlines()
        self.assertEqual([json.loads(line) for line in lines], [
            {"observedAt": "2026-01-03T10:23:15.000000Z", "auditId": AUDIT_ID, "blob": SOURCE},
        ])
        self.assertNotIn(b"contents", b"".join(lines))

    def test_websocket_turns_are_locatable_from_handshake_even_in_a_later_blob(self):
        handshake = "c" * 32
        body = avro(chunk(0, b"synthetic", connectionId=handshake, turnSequence=0),
                    socket_terminal("interrupted", "captured"),
                    record("terminal", 0, audit_id="d" * 32, connectionId=handshake, turnSequence=1))
        out = io.BytesIO()
        self.assertEqual(write_index(reader(io.BytesIO(body)), SOURCE, out), (3, 0))
        self.assertCountEqual([json.loads(line) for line in gzip.decompress(out.getvalue()).splitlines()], [
            {"observedAt": "2026-01-03T10:23:15.000000Z", "auditId": key, "blob": SOURCE}
            for key in (AUDIT_ID, handshake, "d" * 32)
        ])

    def test_untrusted_capture_fields_do_not_become_locator_fields(self):
        for envelope in (
            record("unknown", 0), record("chunk", 0, audit_id="malformed"),
            record("chunk", 0, observedAt="2026-01-03T10:23:15+05:00"),
            record("chunk", True), record("chunk", -1), record("terminal", 0, direction="neither"),
            record("chunk", 0, connectionId="invalid", turnSequence=0),
            record("chunk", 0, connectionId=AUDIT_ID, turnSequence=1),
            record("chunk", 0, connectionId="c" * 32, turnSequence=True),
            record("terminal", 0, connectionId="c" * 32, turnSequence=-1),
        ):
            with self.subTest(envelope=envelope), self.assertRaises(ValueError):
                locator({"Body": json.dumps(envelope).encode()}, SOURCE)

    def test_reconciles_split_out_of_order_avro_by_direction(self):
        first = avro(record("terminal", 2, complete=True), chunk(1, b"part"), chunk(1, b"part"),
                     record("terminal", 0, direction="request", complete=True))
        second = avro(chunk(0, b"start"), record("terminal", 2, complete=True),
                      chunk(2, b"unrelated", audit_id=UNAUTHORIZED_ID))
        result = reconcile_sequences(chain(reader(io.BytesIO(first)), reader(io.BytesIO(second))), AUDIT_ID)
        self.assertTrue(result["request"]["sequenceComplete"])
        self.assertTrue(result["response"]["sequenceComplete"])
        self.assertEqual(result["response"]["observedChunks"], 2)
        self.assertEqual(result["response"]["missingChunks"], 0)
        self.assertIsNone(result["response"]["turnStatus"])
        self.assertIsNone(result["response"]["captureStatus"])

    def test_reconciles_turn_capture_and_chunk_gaps_independently(self):
        for turn, capture, count, contiguous in (
            ("interrupted", "captured", 1, True), ("interrupted", "captured", 2, False),
            ("interrupted", "partial", 1, True), ("interrupted", "failed", 2, False),
            ("unknown", "failed", 1, True),
        ):
            with self.subTest(turn=turn, capture=capture, count=count):
                end = socket_terminal(turn, capture, count)
                source = avro(end, chunk(0, b"fragment"), end, socket_terminal(turn, "empty", 0, "request"))
                result = reconcile_sequences(reader(io.BytesIO(source)), AUDIT_ID)
                self.assertEqual(result["request"]["captureStatus"], "empty")
                self.assertTrue(result["request"]["chunksContiguous"])
                self.assertFalse(result["request"]["sequenceComplete"])
                response = result["response"]
                self.assertEqual((response["turnStatus"], response["captureStatus"]), (turn, capture))
                self.assertEqual(response["missingChunks"], count - 1)
                self.assertIs(response["chunksContiguous"], contiguous)
                self.assertFalse(response["sequenceComplete"])

    def test_ended_turn_with_unfinished_request_preserves_complete_response(self):
        source = avro(socket_terminal("ended", "partial", 0, "request"), chunk(0, b"response"),
                      socket_terminal("ended", "captured", complete=True))
        result = reconcile_sequences(reader(io.BytesIO(source)), AUDIT_ID)
        self.assertEqual(result["request"]["turnStatus"], "ended")
        self.assertEqual(result["request"]["captureStatus"], "partial")
        self.assertFalse(result["request"]["sequenceComplete"])
        self.assertTrue(result["response"]["sequenceComplete"])

    def test_rejects_malformed_status_and_never_echoes_untrusted_values(self):
        end = socket_terminal("ended", "captured", complete=True)
        for change in (
            {"turnStatus": "interrupted"}, {"captureStatus": "partial"}, {"captureStatus": "failed"},
            {"captureStatus": "empty"}, {"turnStatus": "untrusted"}, {"captureStatus": ["untrusted"]},
            {"turnStatus": None}, {"connectionId": "untrusted"}, {"turnSequence": True}, {"sequence": -1},
        ):
            with self.subTest(change=change):
                source = avro(end | change, chunk(0, b"untrusted"), end)
                response = reconcile_sequences(reader(io.BytesIO(source)), AUDIT_ID)["response"]
                self.assertEqual(response["invalidRecords"], 1)
                self.assertIsNone(response["turnStatus"])
                self.assertIsNone(response["captureStatus"])
                self.assertIsNone(response["chunksContiguous"])
                self.assertFalse(response["sequenceComplete"])
                self.assertNotIn("untrusted", json.dumps(response))

    def test_status_on_a_chunk_cannot_override_a_valid_terminal(self):
        source = avro(socket_terminal("ended", "captured", complete=True),
                      chunk(0, b"data"), chunk(0, b"data", turnStatus="untrusted"))
        result = reconcile_sequences(reader(io.BytesIO(source)), AUDIT_ID)
        self.assertEqual(result["response"]["turnStatus"], "ended")
        self.assertEqual(result["response"]["invalidRecords"], 1)
        self.assertFalse(result["response"]["chunksContiguous"])
        self.assertFalse(result["response"]["sequenceComplete"])
        self.assertNotIn("untrusted", json.dumps(result))

    def test_rejects_disagreement_with_repeated_or_opposite_terminal(self):
        end = socket_terminal("interrupted", "captured")
        legacy = record("terminal", 1, connectionId="c" * 32, turnSequence=0, complete=False)
        for other in (
            end | {"captureStatus": "failed"}, legacy,
            socket_terminal("ended", "empty", 0, "request", True),
            socket_terminal("interrupted", "empty", 0, "request") | {"turnSequence": 1},
        ):
            with self.subTest(other=other):
                source = avro(end, chunk(0, b"data"), other)
                result = reconcile_sequences(reader(io.BytesIO(source)), AUDIT_ID)
                self.assertTrue(result["response"]["conflictingTerminal"])
                self.assertIsNone(result["response"]["turnStatus"])
                self.assertIsNone(result["response"]["captureStatus"])
                self.assertIsNone(result["response"]["chunksContiguous"])
                self.assertFalse(result["request"]["sequenceComplete"])

    def test_legacy_websocket_terminal_does_not_infer_loss_from_incomplete(self):
        source = avro(record("terminal", 0, connectionId="c" * 32, turnSequence=0, complete=False))
        result = reconcile_sequences(reader(io.BytesIO(source)), AUDIT_ID)
        self.assertIsNone(result["response"]["turnStatus"])
        self.assertIsNone(result["response"]["captureStatus"])
        self.assertTrue(result["response"]["chunksContiguous"])
        self.assertFalse(result["response"]["sequenceComplete"])
        self.assertIsNone(result["request"]["chunksContiguous"])

    def test_reports_gap_outside_terminal_and_incomplete_capture(self):
        body = avro(chunk(1, b"one"), chunk(4, b"outside"), record("terminal", 3, complete=False))
        result = reconcile_sequences(reader(io.BytesIO(body)), AUDIT_ID)
        self.assertFalse(result["request"]["terminalSeen"])
        self.assertIsNone(result["request"]["missingChunks"])
        self.assertFalse(result["response"]["terminalCaptureComplete"])
        self.assertFalse(result["response"]["sequenceComplete"])
        self.assertEqual(result["response"]["missingChunks"], 2)
        self.assertEqual(result["response"]["outsideTerminal"], 1)

    def test_conflicting_terminals_and_invalid_records_never_verify(self):
        body = avro(record("terminal", 0, complete=True), record("terminal", 1, complete=True),
                    record("terminal", 0, direction="request", complete="invalid"),
                    chunk(1 << 30, b"outside-bound", direction="request"),
                    record("chunk", 0, direction="request"))
        result = reconcile_sequences(reader(io.BytesIO(body)), AUDIT_ID)
        self.assertFalse(result["request"]["sequenceComplete"])
        self.assertEqual(result["request"]["invalidRecords"], 3)
        self.assertTrue(result["response"]["conflictingTerminal"])
        self.assertFalse(result["response"]["sequenceComplete"])
        self.assertIsNone(result["response"]["missingChunks"])

    def test_creates_one_index_per_landed_blob_and_recognizes_already_indexed(self):
        class AlreadyExists(Exception):
            pass

        class NotFound(Exception):
            error_code = "BlobNotFound"

        container = Mock()
        target = Mock()
        source_body = avro(record("terminal", 0))
        container.get_blob_client.return_value.download_blob.return_value.chunks.return_value = [source_body]
        content_settings = object()
        archive = AzureArchive(container, target, PREFIX, AlreadyExists, NotFound, content_settings, reader)
        written = []

        def upload(stream, **options):
            self.assertEqual(options, {"overwrite": False, "content_settings": content_settings})
            if written:
                raise AlreadyExists()
            written.append(stream.read())

        target.get_blob_client.return_value.upload_blob.side_effect = upload
        entry = SimpleNamespace(name=SOURCE)
        self.assertEqual(archive.index_blob(entry), {"indexedBlob": 1, "locatorRows": 1, "invalidAuditRecord": 0})
        self.assertEqual(archive.index_blob(entry), {"alreadyIndexed": 1})
        self.assertEqual(target.get_blob_client.call_args.args, (index_name(SOURCE),))
        self.assertEqual(json.loads(gzip.decompress(written[0]))["blob"], SOURCE)
        container.get_blob_client.return_value.download_blob.side_effect = NotFound()
        self.assertEqual(archive.index_blob(entry), {"missingCaptureBlob": 1})

    def test_bounded_scan_resumes_page_then_rolls_bucket(self):
        scanner = Mock(prefix=PREFIX)
        first = [SimpleNamespace(name=SOURCE)]
        later = [SimpleNamespace(name=BUCKET + "42/1.avro")]
        scanner.list_page.side_effect = [(first, "next-page"), (later, None)]
        scanner.missing_indexes.side_effect = lambda _, entries: entries
        scanner.index_blob.return_value = {"indexedBlob": 1}
        when = datetime(2026, 1, 3, 10, 23, tzinfo=UTC)
        minute = timedelta(minutes=1)
        checkpoint = []
        counters = {}
        with ThreadPoolExecutor(max_workers=2) as workers:
            initial, _ = run_scan(scanner, Cursor(when), minute, when + minute, 1,
                                  time.monotonic() + 1, checkpoint.append, workers, counters)
            final, _ = run_scan(scanner, initial, minute, when + minute, 1,
                                time.monotonic() + 1, checkpoint.append, workers, counters)
        self.assertEqual(final, Cursor(when + minute))
        self.assertEqual(checkpoint, [Cursor(when, "next-page"), Cursor(when + minute)])
        self.assertEqual(scanner.list_page.call_args.args, (BUCKET, "next-page", 1))
        self.assertEqual(counters, {"indexedBlob": 2, "scannedCaptureBlobs": 2})

    def test_replay_bypasses_existing_index_and_keeps_late_blob(self):
        current = SimpleNamespace(name=SOURCE)
        late = SimpleNamespace(name=BUCKET + "42/1.avro")
        indexed = [SimpleNamespace(name=index_name(SOURCE))]
        self.assertEqual(list(unindexed([current, late], indexed)), [late])

    def test_replay_resumes_a_checkpoint_after_the_event_hubs_window(self):
        now = datetime(2026, 4, 12, 12, tzinfo=UTC)
        primary = Cursor(now - timedelta(minutes=5))
        for retention_days in (7, 90):
            with self.subTest(retention_days=retention_days):
                late_hour = now - timedelta(days=retention_days + 4)
                entry = SimpleNamespace(name=PREFIX + late_hour.strftime("%Y/%m/%d/%H/15/30/0.avro"))
                scanner = Mock(prefix=PREFIX)
                scanner.list_page.return_value = ([entry], None)
                scanner.missing_indexes.side_effect = lambda _, entries: entries
                scanner.index_blob.return_value = {"indexedBlob": 1}
                checkpoint = Mock()
                checkpoint.load.side_effect = [primary, Cursor(late_hour, "next-page")]

                result = run(scanner, checkpoint, retention_days, 3, 60, 1, now=now)

                self.assertEqual(result["indexedBlob"], 1)
                scanner.list_page.assert_called_once_with(PREFIX + late_hour.strftime("%Y/%m/%d/%H/"), "next-page", 1)
                checkpoint.save.assert_called_once_with("replay", Cursor(late_hour + timedelta(hours=1)))
                checkpoint.flush.assert_called_once_with()

    def test_checkpoint_flushes_current_and_replay_cursors_under_lease(self):
        checkpoint_blob = Mock()
        checkpoint_blob.download_blob.return_value.readall.return_value = b'{"version":1}'
        lease = object()
        checkpoint = Checkpoint(checkpoint_blob, lease)
        current = Cursor(datetime(2026, 1, 3, 10, 23, tzinfo=UTC), "next-page")
        replay = Cursor(datetime(2026, 1, 1, tzinfo=UTC))
        checkpoint.save("current", current)
        checkpoint.save("replay", replay)
        checkpoint.flush()

        payload, options = checkpoint_blob.upload_blob.call_args
        self.assertEqual(json.loads(payload[0]), {
            "version": 1, "current": current.encode(), "replay": replay.encode()
        })
        self.assertEqual(options, {"overwrite": True, "lease": lease})

    def test_checkpoint_initialization_handles_concurrent_creation(self):
        class AlreadyExists(Exception):
            pass

        class NotFound(Exception):
            error_code = "BlobNotFound"

        blob = Mock()
        lease = object()
        blob.acquire_lease.side_effect = [NotFound(), lease, lease]
        blob.upload_blob.side_effect = AlreadyExists()

        self.assertIs(acquire_checkpoint(blob, AlreadyExists, NotFound), lease)
        self.assertIs(acquire_checkpoint(blob, AlreadyExists, NotFound), lease)
        blob.upload_blob.assert_called_once_with(b'{"version":1}', overwrite=False)


class ReconcileCliTests(unittest.TestCase):
    def test_reads_selected_files_and_prints_only_direction_summaries(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as output:
            root = Path(folder).resolve()
            paths = self.capture_paths(root)
            arguments = ["index_archive.py", "reconcile", "-", *map(str, paths)]
            with (patch("index_archive.__file__", str(root / "apps/gateway-audit/processor/index_archive.py")),
                  patch("sys.argv", arguments), patch("sys.stdin", io.StringIO(AUDIT_ID + "\n"))):
                self.assertEqual(main(), 0)
            result = json.loads(output.getvalue())
            self.assertTrue(result["request"]["sequenceComplete"])
            self.assertTrue(result["response"]["sequenceComplete"])
            self.assertNotIn(AUDIT_ID, output.getvalue())
            self.assertNotIn("synthetic", output.getvalue())

    def test_incomplete_turn_is_a_reconciliation_result_not_a_command_error(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as output:
            root = Path(folder).resolve()
            first, _ = self.capture_paths(root)
            first.write_bytes(avro(socket_terminal("interrupted", "captured")))
            with (patch("index_archive.__file__", str(root / "apps/gateway-audit/processor/index_archive.py")),
                  patch("sys.argv", ["index_archive.py", "reconcile", AUDIT_ID, str(first)])):
                self.assertEqual(main(), 0)
            result = json.loads(output.getvalue())["response"]
            self.assertEqual(result["turnStatus"], "interrupted")
            self.assertFalse(result["chunksContiguous"])
            self.assertFalse(result["sequenceComplete"])

    def test_rejects_exposed_alternate_and_linked_paths_without_echo(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stderr(io.StringIO()) as error:
            root = Path(folder).resolve()
            first, _ = self.capture_paths(root)
            link = first.with_name("outside-link.avro")
            link.symlink_to(first)
            exposed = first.with_name("exposed.avro")
            exposed.write_bytes(b"synthetic")
            exposed.chmod(0o644)
            for path in (link, exposed, root / "unprotected.avro"):
                with self.subTest(path=path.name), self.assertRaises(ValueError):
                    reconcile_paths([str(path)], root)
            with self.assertRaises(ValueError):
                reconcile_paths([str(first), str(first)], root)
            with (patch("index_archive.__file__", str(root / "apps/gateway-audit/processor/index_archive.py")),
                  patch("sys.argv", ["index_archive.py", "reconcile", AUDIT_ID, str(exposed)])):
                self.assertEqual(main(), 1)
            self.assertEqual(json.loads(error.getvalue()), {"auditReconcileFailure": 1})

    @staticmethod
    def capture_paths(root):
        folder = root
        for part in (".local", "example", "evidence"):
            folder /= part
            folder.mkdir(mode=0o700)
        first, second = folder / "synthetic-1.avro", folder / "synthetic-2.avro"
        first.write_bytes(avro(chunk(0, b"synthetic content"), record("terminal", 0, direction="request", complete=True)))
        second.write_bytes(avro(record("terminal", 1, complete=True)))
        for path in (first, second):
            path.chmod(0o600)
        return first, second


class InspectionTests(unittest.TestCase):
    def test_requires_authorization_and_complete_fragments_before_inspection(self):
        evaluate = Mock(side_effect=mock_evaluate)
        worker = Inspection({AUDIT_ID}, evaluate)
        worker.handle(chunk(0, b"unapproved input", audit_id=UNAUTHORIZED_ID))
        worker.handle(record("terminal", 1, audit_id=UNAUTHORIZED_ID, complete=True))
        worker.handle(chunk(1, b"TURE-NEEDS-REVIEW"))
        worker.handle(record("terminal", 2, complete=True))
        evaluate.assert_not_called()
        result = worker.handle(chunk(0, b"EGAKUMI-FIX"))
        self.assertEqual(result["decision"], "review")
        self.assertEqual(result["direction"], "response")
        self.assertIsNone(worker.handle(record("terminal", 2, complete=True)))
        evaluate.assert_called_once()

    def test_input_uses_same_idempotency_key_and_body_on_retry(self):
        attempts = []

        def evaluate(fragments, key):
            attempts.append((list(fragments), key))
            if len(attempts) == 1:
                raise TransientInspectionError()
            return "pass"

        worker = Inspection({AUDIT_ID}, evaluate)
        worker.handle(chunk(0, b"synthetic text", direction="request"))
        result = worker.handle(record("terminal", 1, direction="request", complete=True))
        self.assertEqual(attempts, [([b"synthetic text"], result["idempotencyKey"])] * 2)
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(result["direction"], "request")

    def test_incomplete_and_gapped_captures_never_send_to_adapter(self):
        evaluate = Mock(side_effect=mock_evaluate)
        worker = Inspection({AUDIT_ID}, evaluate)
        worker.handle(chunk(0, b"part", direction="request"))
        rejected = worker.handle(record("terminal", 1, direction="request", complete=False))
        self.assertEqual(rejected["reason"], "incomplete_capture")
        worker.handle(chunk(1, b"part"))
        worker.handle(record("terminal", 2, complete=True))
        self.assertEqual([event["reason"] for event in worker.finalize()], ["missing_capture_record"])
        self.assertEqual(worker.buffered, 0)
        evaluate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
