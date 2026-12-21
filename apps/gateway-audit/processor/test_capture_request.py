"""Synthetic tests for the sanitized Capture request reader."""

import base64
import gzip
import unittest
from unittest.mock import patch

import capture_request
from capture_request import CHUNK_BYTES, MAX_CHUNKS, read_request


AUDIT_ID = "a" * 32
BODY = '{"input":[{"role":"user","content":"合成テスト"}]}'.encode()


def event(kind, seq, **props):
    return dict(schemaVersion=1, auditId=AUDIT_ID, direction="request",
                mediaType="json", kind=kind, sequence=seq, **props)


def chunk(seq, body):
    return event("chunk", seq, bodyGzipBase64=base64.b64encode(gzip.compress(body)).decode())


def terminal(count=1, size=len(BODY)):
    return event("terminal", count, observedBytes=size + 9, capturedBytes=size,
                 complete=True, reason="complete")


class CaptureRequestTests(unittest.TestCase):
    def test_reordered_replay_with_separate_response(self):
        first, last = chunk(0, BODY[:10]), chunk(1, BODY[10:])
        end = terminal(2)
        response = dict(last, direction="response", mediaType="sse")
        records = iter([end, last, response, first, end.copy(), last.copy()])
        self.assertEqual(read_request(records, AUDIT_ID), BODY)

    def test_missing_extra_and_late_conflicts(self):
        start, end = chunk(0, BODY), terminal()
        for trial in (
            [], [start], [end], [start, terminal(2)], [chunk(1, BODY), end],
            [start, end, chunk(1, BODY)], [start, end, chunk(0, b"other")],
            [start, end, terminal(2)], [start, end, dict(end, observedBytes=1)],
            [start, end, dict(start, auditId="b" * 32)],
        ):
            with self.subTest(length=len(trial)), self.assertRaises(ValueError):
                read_request(trial, AUDIT_ID)

    def test_reject_incomplete_and_ineligible_records(self):
        for update in (
            {"complete": 1}, {"complete": False}, {"reason": "no_body"},
            {"reason": "capture_queue_full"}, {"mediaType": "text"}, {"observedBytes": None},
            {"capturedBytes": len(BODY) - 1}, {"sequence": True}, {"sequence": MAX_CHUNKS + 1},
            {"schemaVersion": True}, {"kind": "connection"}, {"direction": "unknown"},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                read_request([chunk(0, BODY), terminal() | update], AUDIT_ID)

    def test_gzip_member_must_be_exactly_one_and_complete(self):
        member = gzip.compress(BODY)
        for raw in (b"invalid", member[:-1], member + b"tail", member + gzip.compress(b""),
                    gzip.compress(b""), gzip.compress(b"a" * (CHUNK_BYTES + 1))):
            rec = event("chunk", 0, bodyGzipBase64=base64.b64encode(raw).decode())
            with self.assertRaisesRegex(ValueError, "invalid or oversized audit chunk"):
                read_request([rec, terminal()], AUDIT_ID)
        with self.assertRaises(ValueError) as caught:
            read_request([event("chunk", 0, bodyGzipBase64="!synthetic!")], AUDIT_ID)
        self.assertNotIn("synthetic", str(caught.exception))
        self.assertIsNone(caught.exception.__context__)

    def test_bounds_apply_to_distinct_uncompressed_bytes(self):
        full = chunk(0, b"x" * CHUNK_BYTES)
        with patch.object(capture_request, "MAX_REQUEST_BYTES", CHUNK_BYTES):
            self.assertEqual(read_request([full, full, terminal(1, CHUNK_BYTES)], AUDIT_ID),
                             b"x" * CHUNK_BYTES)
            with self.assertRaisesRegex(ValueError, "conversion budget"):
                read_request([full, chunk(1, b"x")], AUDIT_ID)


if __name__ == "__main__":
    unittest.main()
