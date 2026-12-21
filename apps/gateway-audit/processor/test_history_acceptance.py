"""Offline comparison of request bytes only, excluding responses and indexes."""

import base64
import io
import json
import unittest
from collections import defaultdict
from unittest.mock import patch

from fastavro import reader

from capture_request import CHUNK_BYTES, read_request
from index_archive import audit_envelope
from request_history import RequestHistory
from test_processor import avro, chunk, record
from test_request_history import CALL, DAY, KEY, QUESTION, RESULT, MemoryStore, request


def conversation():
    items = []
    for turn in range(1, 21):
        if turn == 6:
            items.extend([CALL, RESULT])
        if turn == 12:
            items[0] = b'{"role":"user","content":"Revised instructions"}'
        items.append(QUESTION)
        body = request(*items)
        yield body, len(set(items))
        if turn == 17:
            yield body, len(set(items))  # Identical retry with a distinct audit ID.
        # A deterministic synthetic table makes later requests span several chunks.
        rows = [f"row {i}: {turn * i}, {turn + i * i}, {turn * 100 + i}" for i in range(64)]
        items.append(json.dumps({"role": "assistant", "content": "\n".join(rows)}).encode())


def events(audit_id, body):
    fields = dict(audit_id=audit_id, direction="request", mediaType="json")
    parts = range(0, len(body), CHUNK_BYTES)
    for sequence, offset in enumerate(parts):
        yield chunk(sequence, body[offset:offset + CHUNK_BYTES], **fields)
    yield record("terminal", len(parts), **fields, observedBytes=len(body), capturedBytes=len(body),
                 complete=True, reason="complete", operationId="responses-create", codexClient=True)


class HistoryAcceptanceTests(unittest.TestCase):
    def test_twenty_turn_capture_and_history(self):
        expected = {f"{i:032x}": pair for i, pair in enumerate(conversation(), 1)}
        capture = avro(*(event for uid, (body, _) in expected.items() for event in events(uid, body)))
        grouped = defaultdict(list)
        compressed = 0
        for row in reader(io.BytesIO(capture)):
            event = audit_envelope(row)
            grouped[event["auditId"]].append(event)
            if event["kind"] == "chunk":
                compressed += len(base64.b64decode(event["bodyGzipBase64"], validate=True))
        self.assertEqual(len(expected), 21)
        self.assertEqual(grouped.keys(), expected.keys())
        self.assertTrue(any(len(records) > 2 for records in grouped.values()))

        store = MemoryStore()
        history = RequestHistory(store, KEY, "synthetic", 21)
        for uid, (body, _) in expected.items():
            captured = read_request(grouped[uid], uid)
            self.assertEqual(captured, body)
            history.save(uid, DAY, captured)

        reads = []
        for uid, (body, distinct) in expected.items():
            with patch.object(store, "get", wraps=store.get) as get:
                self.assertEqual(history.restore(uid, DAY), body)
                self.assertEqual(get.call_count, 1 + distinct)
                reads.append(get.call_count)

        # Compare the existing raw gzip chunks, even without Base64 and Avro
        # overhead, with every stored gzip object including all reference lists.
        self.assertEqual(len(store.manifests()), len(expected))
        manifests = sum(len(store.data[name]) for name in store.manifests())
        total = sum(map(len, store.data.values()))
        self.assertLess(total, compressed)
        if __name__ == "__main__":
            print(dict(requests=len(reads), avroBytes=len(capture), chunkGzipBytes=compressed,
                       historyBytes=total, manifestBytes=manifests, items=len(store.items()),
                       reads=sum(reads), minReads=min(reads), maxReads=max(reads)))


if __name__ == "__main__":
    unittest.main()
