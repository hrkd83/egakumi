"""Synthetic investigation from decoded Capture rows. No storage or identity required."""

import base64
import gzip
import io
import json
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import UUID

from capture_request import MissingChunks, read_request
from index_archive import audit_envelope, reconcile_sequences, write_index
from investigation import compare_request
from request_history import RequestHistory
from test_request_history import DAY, FIRST, KEY, QUESTION, SECOND, MemoryStore, request


REQUEST_ID = UUID(int=1)


def capture_row(uid, direction, sequence, *, data=None, size=None, **fields):
    event = dict(schemaVersion=1, auditId=uid, direction=direction, sequence=sequence,
                 observedAt=DAY.isoformat(), mediaType="json", **fields)
    if data is not None:
        event.update(kind="chunk", bodyGzipBase64=base64.b64encode(gzip.compress(data)).decode())
    else:
        event.update(kind="terminal", complete=True, reason="complete",
                     observedBytes=size, capturedBytes=size)
    return {"Body": json.dumps(event).encode()}


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        self.body = request(QUESTION, QUESTION)
        self.created = DAY + timedelta(days=1)
        self.store = MemoryStore()
        self.history = RequestHistory(self.store, KEY, "synthetic", 21)
        self.history.save(FIRST, self.created, self.body)
        self.history.save(SECOND, self.created, request(QUESTION))

    def captures(self):
        return [
            (self.created + timedelta(days=1), [
                capture_row(SECOND, "response", 0, size=0),
                capture_row(FIRST, "response", 1, size=2, apimRequestId=str(REQUEST_ID))]),
            (self.created, [capture_row(FIRST, "request", 1, size=len(self.body))]),
            (DAY, [capture_row(FIRST, "request", 0, data=self.body),
                   capture_row(SECOND, "request", 0, data=b"unrelated")]),
        ]

    def compare(self, captures, history):
        return compare_request(iter(captures), history, audit_id=FIRST, apim_request_id=REQUEST_ID.hex)

    def test_existing_history_is_read_only_and_reports_only_the_request_match(self):
        before = self.store.data.copy()
        with patch.object(self.store, "put", side_effect=AssertionError), \
                patch.object(self.store, "get", wraps=self.store.get) as get:
            result = self.compare(self.captures(), self.history)
        self.assertEqual(result, {"responseIdMatched": True, "requestBytesMatched": True})
        self.assertEqual(get.call_count, 2)
        self.assertEqual(self.store.data, before)

    def test_wrong_missing_ambiguous_or_unreadable_input_never_opens_history(self):
        captures = self.captures()
        wrong = capture_row(FIRST, "response", 1, size=2, apimRequestId=str(UUID(int=2)))
        for trial in (captures[1:], captures[:-1], [(DAY, [wrong]), *captures[1:]],
                      [*captures, captures[0]], [*captures, captures[1]],
                      [captures[0], (DAY.replace(tzinfo=None), captures[1][1]), captures[2]],
                      [*captures, (DAY, [{"Body": b"invalid"}])]):
            history = Mock()
            with self.assertRaisesRegex(ValueError, "Capture correlation"):
                self.compare(trial, history)
            history.restore.assert_not_called()
        for invalid in ("", UUID(int=0).hex, str(REQUEST_ID) + " extra", None):
            with self.assertRaises(ValueError):
                compare_request(captures, history, audit_id=FIRST, apim_request_id=invalid)
            history.restore.assert_not_called()

    def test_missing_reference_mismatch_and_storage_errors_never_return_a_body(self):
        other = Mock()
        other.restore.return_value = b"other synthetic request"
        with self.assertRaisesRegex(ValueError, "^history differs from Capture$"):
            self.compare(self.captures(), other)
        other.restore.side_effect = OSError("sensitive storage details")
        del self.store.data[next(iter(self.store.items()))]
        for history in (other, self.history):
            with self.assertRaisesRegex(ValueError, "^history could not be verified$"):
                self.compare(self.captures(), history)

    def test_mixed_captures_and_terminal_day(self):
        # The request starts before midnight. Use the terminal Capture's creation
        # time to locate the manifest, even when event times are earlier.
        prefix = "example-namespace/payload-audit/"
        first = prefix + DAY.strftime("%Y/%m/%d/23/59/59/0.avro")
        last = prefix + self.created.strftime("%Y/%m/%d/00/00/01/0.avro")
        other = prefix + self.created.strftime("%Y/%m/%d/00/00/02/0.avro")
        captures = {
            last: [capture_row(FIRST, "request", 1, data=self.body[8:]),
                   capture_row(FIRST, "request", 2, size=len(self.body)),
                   capture_row(FIRST, "response", 0, data=b"{}"),
                   capture_row(FIRST, "response", 1, size=2)],
            first: [capture_row(SECOND, "request", 0, data=b"unrelated"),
                    capture_row(FIRST, "request", 0, data=self.body[:8])],
            other: [capture_row(SECOND, "request", 1, size=9)],
        }
        sources = set()
        for name, rows in captures.items():
            index = io.BytesIO()
            _, invalid = write_index(rows, name, index)
            self.assertEqual(invalid, 0)
            for line in gzip.decompress(index.getvalue()).splitlines():
                entry = json.loads(line)
                if entry["auditId"] == FIRST:
                    self.assertEqual(entry["blob"], name)
                    sources.add(entry["blob"])
        self.assertEqual(sources, {first, last})
        records = [row for name in sorted(sources, reverse=True) for row in captures[name]]
        stats = reconcile_sequences(records, FIRST)
        for side in ("request", "response"):
            self.assertTrue(stats[side]["sequenceComplete"])
        events = [audit_envelope(row) for row in records]
        selected = [event for event in events if event["auditId"] == FIRST]
        body = read_request(selected, FIRST)
        self.assertEqual(body, self.body)
        self.assertEqual(self.history.restore(FIRST, self.created), body)
        with self.assertRaises(FileNotFoundError):
            self.history.restore(FIRST, DAY)
        with self.assertRaises(ValueError):
            read_request(events, FIRST)
        with self.assertRaises(MissingChunks):
            read_request([audit_envelope(row) for row in captures[last]], FIRST)

    def test_missing_item_never_returns_partial_body(self):
        self.assertEqual(len(self.store.items()), 1)
        self.assertEqual(len(self.store.manifests()), 2)
        del self.store.data[next(iter(self.store.items()))]
        with self.assertRaises(FileNotFoundError):
            self.history.restore(FIRST, self.created)


if __name__ == "__main__":
    unittest.main()
