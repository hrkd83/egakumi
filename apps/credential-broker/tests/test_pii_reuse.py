"""検査済み座標の照合、再起動、障害時の再検査を独立した合成データで確認する。"""
from concurrent.futures import Future, ThreadPoolExecutor
import copy
from io import StringIO
import json
import logging
from threading import Event
import unittest
from unittest.mock import patch

from credential_broker.pii_reuse import PiiDetectionError, PiiLimitError, PiiReuse, PiiUnavailable, configure_pii_logging


class Store:
    def __init__(self):
        self.items = {}
        self.reads = []
        self.writes = []
        self.fail_read = self.fail_write = False

    def read_many(self, partition, ids):
        self.reads.append(list(ids))
        if self.fail_read:
            raise RuntimeError()
        return {key: self.items[key] for key in ids if key in self.items}

    def write_many(self, partition, records, *, deadline):
        self.writes.append(copy.deepcopy(records))
        if self.fail_write:
            raise RuntimeError()
        for row in records:
            self.items[row['id']] = copy.deepcopy(row)


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.calls = []
        self.subject = 'synthetic-principal'
        self.mail = ('en', '🦊 synthetic@example.invalid')
        self.clean = ('en', 'ordinary sample')
        self.mask = [[3, 25]]
        self.secret = bytes(range(32))

    def detector(self, documents, *, deadline=None):
        self.calls.append(documents)
        return [self.mask if text == self.mail[1] else [] for _, text in documents]

    def service(self, *, policy='test rules', detector=None, **kwargs):
        return PiiReuse(self.secret, policy, self.store, detector or self.detector, **kwargs)

    def test_span_memory_limit_keeps_dense_records_available_in_cosmos(self):
        service = self.service(l1_span_limit=0)
        service.inspect(self.subject, [self.mail])
        self.assertEqual([self.mask], service.inspect(self.subject, [self.mail]))
        self.assertEqual(len(self.store.reads), 2)
        self.assertEqual(len(self.calls), 1)

    def test_resume_reorder_edit_and_duplicate_without_client_ids(self):
        first = self.service()
        self.assertEqual(first.inspect(self.subject, [self.clean, self.mail, self.mail]), [[], self.mask, self.mask])
        self.assertEqual(self.calls, [[self.clean, self.mail]])
        self.assertEqual(len(self.store.reads[0]), 2)
        self.assertEqual(len(self.store.items), 2)
        persisted = json.dumps(self.store.items)
        for value in [self.subject, self.clean[1], 'synthetic@example.invalid', 'test rules']:
            self.assertNotIn(value, persisted)
        self.assertTrue(all(set(i) == {'pk', 'id', 'units', 'spans', 'mac'} for i in self.store.items.values()))
        changed = ('en', 'ordinary sample!')
        first.inspect(self.subject, [self.mail, changed, self.clean])
        self.assertEqual(self.calls[-1], [changed])
        resumed = self.service()
        self.assertEqual(resumed.inspect(self.subject, [self.mail, changed, self.clean]), [self.mask, [], []])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.store.reads[-1]), 3)

    def test_receipts_are_isolated_by_principal_policy_language_and_secret(self):
        for service, subject, doc in [(self.service(), self.subject, self.mail),
                                      (self.service(), 'synthetic-second', self.mail),
                                      (self.service(policy='changed'), self.subject, self.mail),
                                      (self.service(), self.subject, ('ja', self.mail[1])),
                                      (PiiReuse(bytes(reversed(self.secret)), 'test rules', self.store, self.detector),
                                       self.subject, self.mail)]:
            self.assertEqual(service.inspect(subject, [doc]), [self.mask])
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(len(self.store.items), 5)

    def test_corrupted_receipt_is_rechecked_even_if_coordinates_are_in_bounds(self):
        service = self.service(l1_size=0)
        service.inspect(self.subject, [self.mail])
        key = next(iter(self.store.items))
        self.store.items[key]['spans'] = []
        self.assertEqual(service.inspect(self.subject, [self.mail]), [self.mask])
        self.assertEqual(len(self.calls), 2)
        self.store.items[key]['pk'] = 'wrong-partition'
        self.assertEqual(service.inspect(self.subject, [self.mail]), [self.mask])
        self.assertEqual(len(self.calls), 3)

    def test_partial_or_invalid_batch_produces_no_reusable_result(self):
        for invalid in [[], [[[0, 1]]], [[], [[-1, 1]]], [[], [[0, True]]],
                        [[], [[0, 0]]], [[], [[1, 1]]], [[], [[0, 1]]], [[], [[99, 1]]], [[], None]]:
            with self.subTest(invalid=invalid):
                service = self.service(detector=lambda docs, *, deadline: invalid)
                with self.assertRaises(PiiDetectionError):
                    service.inspect(self.subject, [self.clean, self.mail])
                self.assertEqual(self.store.writes, [])

    def test_utf16_offsets_and_overlapping_ranges(self):
        service = self.service(detector=lambda docs, *, deadline: [[[3, 2], [1, 2], [3, 1]]])
        self.assertEqual(service.inspect(self.subject, [('en', 'x😀abz')]), [[[1, 4]]])
        self.assertEqual(next(iter(self.store.items.values()))['units'], 6)

    def test_success_console_reports_only_counts_for_cold_warm_and_restart(self):
        log = logging.getLogger('credential_broker.pii_reuse')
        self.addCleanup(log.setLevel, log.level)
        with patch.object(log, 'handlers', []), patch.object(log, 'propagate', True), \
                patch('sys.stderr', new_callable=StringIO) as console:
            configure_pii_logging()
            configure_pii_logging()
            service = self.service()
            service.inspect(self.subject, [self.mail, self.mail])
            service.inspect(self.subject, [self.mail, self.clean])
            self.service().inspect(self.subject, [self.mail, self.clean])
            self.assertEqual(console.getvalue().splitlines(), [
                'PII reuse total=2 unique=1 l1_hits=0 db_hits=0 in_flight_hits=0 new_documents=1',
                'PII reuse total=2 unique=2 l1_hits=1 db_hits=0 in_flight_hits=0 new_documents=1',
                'PII reuse total=2 unique=2 l1_hits=0 db_hits=2 in_flight_hits=0 new_documents=0',
            ])

    def test_read_outage_falls_back_and_write_outage_preserves_checked_output(self):
        self.store.fail_read = self.store.fail_write = True
        service = self.service()
        with self.assertLogs('credential_broker.pii_reuse', level='WARNING') as logs:
            self.assertEqual(service.inspect(self.subject, [self.mail]), [self.mask])
        self.assertNotIn('synthetic@', str(logs.output))
        self.assertEqual(service.inspect(self.subject, [self.mail]), [self.mask])
        self.assertEqual(len(self.calls), 1)
        with self.assertLogs('credential_broker.pii_reuse', level='WARNING'):
            self.service().inspect(self.subject, [self.mail])
        self.assertEqual(len(self.calls), 2)

    def test_detector_failure_cannot_return_or_cache_partial_results(self):
        def broken(docs, *, deadline):
            raise RuntimeError('test exception containing input')

        with self.assertRaises(PiiDetectionError) as captured:
            self.service(detector=broken).inspect(self.subject, [self.mail])
        self.assertNotIn('input', str(captured.exception))
        self.assertFalse(self.store.writes)

    def test_receipt_lookup_consumes_the_shared_inspection_budget(self):
        now = 10

        def slow_read(partition, keys):
            nonlocal now
            now += 140
            return {}

        with patch.object(self.store, 'read_many', side_effect=slow_read), \
                patch('credential_broker.pii_reuse.monotonic', side_effect=lambda: now):
            with self.assertRaises(PiiUnavailable):
                self.service().inspect(self.subject, [self.mail])
        self.assertFalse(self.calls)
        self.assertFalse(self.store.writes)

    def test_limit_counts_new_unique_documents_and_l1_does_evict(self):
        service = self.service(max_new_docs=1, l1_size=1)
        with self.assertRaises(PiiLimitError):
            service.inspect(self.subject, [self.mail, self.clean])
        self.assertFalse(self.calls)
        service.inspect(self.subject, [self.mail, self.mail])
        service.inspect(self.subject, [self.clean, self.mail])
        self.assertEqual(self.calls, [[self.mail], [self.clean]])
        self.assertEqual(service.inspect(self.subject, [self.mail]), [self.mask])
        self.assertEqual(self.store.reads[-1], [next(iter(self.store.items))])
        self.assertEqual(len(self.calls), 2)

    def test_reconnect_shares_work_releases_waiters_and_allows_other_requests(self):
        for fail in (False, True):
            with self.subTest(owner_fails=fail):
                started, waiting, release = Event(), Event(), Event()
                store, calls = Store(), []

                class ObservedFuture(Future):
                    def result(self, timeout=None):
                        waiting.set()
                        return super().result(timeout)

                def detector(docs, *, deadline):
                    calls.append(docs)
                    if self.mail in docs and not started.is_set():
                        started.set()
                        if not release.wait(5):
                            raise AssertionError('independent request blocked')
                        if fail:
                            return [[], None]
                    return [self.mask if doc == self.mail else [] for doc in docs]

                service = PiiReuse(self.secret, 'test', store, detector)
                other = ('en', 'independent text')
                with patch('credential_broker.pii_reuse.Future', ObservedFuture), \
                        ThreadPoolExecutor(max_workers=3) as pool, \
                        self.assertLogs('credential_broker.pii_reuse', level='INFO') as logs:
                    first = pool.submit(service.inspect, self.subject, [self.clean, self.mail])
                    try:
                        self.assertTrue(started.wait(3))
                        replay = pool.submit(service.inspect, self.subject, [self.mail, self.clean, self.mail])
                        self.assertTrue(waiting.wait(3))
                        separate = pool.submit(service.inspect, self.subject, [other])
                        self.assertEqual(separate.result(timeout=3), [[]])
                    finally:
                        release.set()
                    if fail:
                        for job in (first, replay):
                            with self.assertRaises(PiiDetectionError):
                                job.result(timeout=3)
                        self.assertEqual(len(store.items), 1)
                        self.assertEqual(service.inspect(self.subject, [self.clean, self.mail]), [[], self.mask])
                        self.assertEqual(calls, [[self.clean, self.mail], [other], [self.clean, self.mail]])
                    else:
                        self.assertEqual(first.result(timeout=3), [[], self.mask])
                        self.assertEqual(replay.result(timeout=3), [self.mask, [], self.mask])
                        self.assertEqual(calls, [[self.clean, self.mail], [other]])
                        self.assertTrue(any('in_flight_hits=2 new_documents=0' in line for line in logs.output))
                self.assertEqual(len(store.items), 3)

    def test_overlapping_requests_analyse_the_changed_fragment_without_waiting_for_history(self):
        first_started, changed_checked = Event(), Event()

        def detector(docs, *, deadline):
            if docs == [self.mail]:
                first_started.set()
                self.assertTrue(changed_checked.wait(3))
            elif docs == [self.clean]:
                changed_checked.set()
            return self.detector(docs)

        service = self.service(detector=detector)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(service.inspect, self.subject, [self.mail])
            self.assertTrue(first_started.wait(3))
            appended = pool.submit(service.inspect, self.subject, [self.mail, self.clean])
            self.assertEqual(appended.result(timeout=3), [self.mask, []])
            self.assertEqual(first.result(timeout=3), [self.mask])
        self.assertCountEqual(self.calls, [[self.clean], [self.mail]])

    def test_empty_request_bad_input_and_encoded_length(self):
        service = self.service()
        self.assertEqual(service.inspect(self.subject, []), [])
        for doc in [('en', ''), ('en', '\ud800'), ('unsupported', 'hello')]:
            with self.assertRaises(ValueError):
                service.inspect(self.subject, [doc])
        with self.assertRaises(PiiLimitError):
            service.inspect(self.subject, [('en', '😀' * 2401)])
        self.assertFalse(self.store.reads)
