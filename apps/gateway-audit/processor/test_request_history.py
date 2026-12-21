"""Synthetic, byte-exact round trips through a shared write-once store."""

import gzip
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Barrier, Lock
from unittest.mock import patch

from request_history import MAX_ITEMS, RequestHistory


DAY = datetime(2025, 1, 1, tzinfo=UTC)
END = DAY + timedelta(days=22)
FIRST, SECOND, THIRD = "a" * 32, "b" * 32, "c" * 32
KEY = bytes(range(32))
QUESTION = '{"role":"user","content":"合成テスト"}'.encode()
CALL = b'{"type":"function_call","name":"example","call_id":"one","arguments":"{}"}'
RESULT = b'{"type":"function_call_output","call_id":"one","output":"42"}'


def request(*items):
    return b' { "input" : [\n' + b', \n'.join(items) + b' ], "temperature": 1.0e-1 }\n'


class MemoryStore:
    def __init__(self):
        self.lock = Lock()
        self.data = {}
        self.expires = {}
        self.barrier = None

    def put(self, name, value, until):
        if self.barrier and "/requests/" in name:
            self.barrier.wait(timeout=5)
        with self.lock:
            self.data.setdefault(name, value)
            self.expires.setdefault(name, until)
            if self.get(name, until) != value:
                raise ValueError("write conflict")

    def get(self, name, until):
        if name not in self.data:
            raise FileNotFoundError
        if self.expires[name] < until:
            raise ValueError("short retention")
        return self.data[name]

    def items(self):
        return {name for name in self.data if "/items/" in name}

    def manifests(self):
        return {name for name in self.data if "/requests/" in name}


class RequestHistoryTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.history = RequestHistory(self.store, KEY, "example", 21)

    def test_append_edit_repeat_and_tool_result_preserve_each_request(self):
        bodies = {
            FIRST: request(QUESTION, CALL),
            SECOND: request(QUESTION, CALL, RESULT, QUESTION),
            THIRD: request(QUESTION, CALL, RESULT.replace(b"42", b"43"), QUESTION),
        }
        for audit_id, body in bodies.items():
            self.history.save(audit_id, DAY, body)
        self.assertEqual(len(self.store.items()), 4)
        self.assertEqual(len(self.store.manifests()), 3)
        for audit_id, body in bodies.items():
            self.assertEqual(self.history.restore(audit_id, DAY), body)

    def test_replay_and_retry_id_have_distinct_commit_semantics(self):
        body = request(QUESTION, QUESTION)
        self.assertEqual(self.history.save(FIRST, DAY, body), (2, 1))
        snapshot = self.store.data.copy()
        self.history.save(FIRST, DAY, body)
        self.assertEqual(self.store.data, snapshot)
        self.history.save(SECOND, DAY, body)
        self.assertEqual(len(self.store.items()), 1)
        self.assertEqual(len(self.store.manifests()), 2)
        self.assertEqual(self.history.restore(SECOND, DAY), body)
        with self.assertRaisesRegex(ValueError, "write conflict"):
            self.history.save(FIRST, DAY, body.rstrip())
        self.assertEqual(self.history.restore(FIRST, DAY), body)

    def test_concurrent_saves_commit_only_one_version_per_id(self):
        self.store.barrier = Barrier(2)
        bodies = [request(QUESTION, CALL), request(QUESTION, RESULT)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.history.save, FIRST, DAY, body) for body in bodies]
        successes = [i for i, future in enumerate(futures) if future.exception() is None]
        self.assertEqual(len(successes), 1)
        winner = successes[0]
        with self.assertRaisesRegex(ValueError, "write conflict"):
            futures[1 - winner].result()
        self.assertEqual(len(self.store.manifests()), 1)
        self.assertEqual(self.history.restore(FIRST, DAY), bodies[winner])

    def test_utc_day_boundary_renews_all_dependencies(self):
        tomorrow = DAY + timedelta(days=1)
        last = tomorrow - timedelta(microseconds=1)
        body = request(QUESTION)
        self.history.save(FIRST, DAY, body)
        self.history.save(SECOND, last, body)
        self.assertEqual(len(self.store.items()), 1)
        self.assertEqual(set(self.store.expires.values()), {END})
        previous = set(self.store.data)
        self.history.save(THIRD, tomorrow, body)
        self.assertEqual(len(self.store.items()), 2)
        self.assertEqual(len(self.store.data.keys() - previous), 2)
        for name in self.store.data.keys() - previous:
            self.assertEqual(self.store.expires[name], END + timedelta(days=1))
        self.assertEqual(self.history.restore(SECOND, last), body)
        self.assertEqual(self.history.restore(THIRD, tomorrow), body)

    def test_scope_and_retention_isolate_identical_items(self):
        other = RequestHistory(self.store, KEY, "another-example", 21)
        longer = RequestHistory(self.store, KEY, "example", 22)
        body = request(QUESTION)
        for history, audit_id in ((self.history, FIRST), (other, SECOND), (longer, THIRD)):
            history.save(audit_id, DAY, body)
            self.assertEqual(history.restore(audit_id, DAY), body)
        self.assertEqual(len(self.store.items()), 3)
        for history in (other, longer):
            with self.assertRaises(ValueError):
                history.restore(FIRST, DAY)

    def test_underprotected_dependency_prevents_manifest_commit(self):
        self.history.save(FIRST, DAY, request(QUESTION))
        existing = self.store.manifests()
        item, = self.store.items()
        self.store.expires[item] = END - timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, "short retention"):
            self.history.save(SECOND, DAY, request(CALL, QUESTION))
        self.assertEqual(self.store.manifests(), existing)
        with self.assertRaises(FileNotFoundError):
            self.history.restore(SECOND, DAY)
        with self.assertRaisesRegex(ValueError, "short retention"):
            self.history.restore(FIRST, DAY)

    def test_missing_or_replaced_item_cannot_restore(self):
        self.history.save(FIRST, DAY, request(QUESTION))
        item, = self.store.items()
        del self.store.data[item]
        with self.assertRaises(FileNotFoundError):
            self.history.restore(FIRST, DAY)
        self.store.data[item] = gzip.compress(RESULT)
        with self.assertRaises(ValueError):
            self.history.restore(FIRST, DAY)

    def test_swapped_manifests_cannot_restore_another_request(self):
        self.history.save(FIRST, DAY, request(QUESTION))
        first, = self.store.manifests()
        self.history.save(SECOND, DAY, request(CALL))
        second, = self.store.manifests() - {first}
        self.store.data[first] = self.store.data[second]
        with self.assertRaises(ValueError):
            self.history.restore(FIRST, DAY)

    def test_input_limits_before_any_write_and_on_restore(self):
        body = request(QUESTION, QUESTION)
        with patch("request_history.MAX_REQUEST_BYTES", len(body)):
            with self.assertRaises(ValueError):
                self.history.save(FIRST, DAY, body + b" ")
            with self.assertRaises(ValueError):
                self.history.save(FIRST, DAY, b"")
            self.assertFalse(self.store.data)
            self.history.save(FIRST, DAY, body)
            self.assertEqual(self.history.restore(FIRST, DAY), body)
        with patch("request_history.MAX_REQUEST_BYTES", len(body) - 1), self.assertRaises(ValueError):
            self.history.restore(FIRST, DAY)
        snapshot = self.store.data.copy()
        with self.assertRaises(ValueError):
            self.history.save(SECOND, DAY, request(*([b"0"] * (MAX_ITEMS + 1))))
        self.assertEqual(self.store.data, snapshot)
        limit = request(*([b"0"] * MAX_ITEMS))
        self.history.save(SECOND, DAY, limit)
        self.assertEqual(self.history.restore(SECOND, DAY), limit)

    def test_invalid_coordinates_do_not_write(self):
        for audit_id, created in (("../invalid", DAY), (FIRST, DAY.replace(tzinfo=None)),
                                  (FIRST, DAY.astimezone(timezone(timedelta(hours=1))))):
            with self.assertRaises(ValueError):
                self.history.save(audit_id, created, request(QUESTION))
        self.assertFalse(self.store.data)


if __name__ == "__main__":
    unittest.main()
