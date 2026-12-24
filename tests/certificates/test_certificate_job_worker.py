"""Offline tests for the certificate job process and its durable publication gate."""
from importlib import util
import base64
import hashlib
import json
import subprocess
import unittest
from unittest.mock import MagicMock, patch
from tests import REPOSITORY
from tests.support.powershell import PWSH

ROOT = REPOSITORY
SPEC = util.spec_from_file_location("certificate_job_worker", ROOT / "apps/certificate-jobs/job.py")
worker = util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


class CertificateJobWorkerTests(unittest.TestCase):
    def setUp(self):
        self.env = {"CERTIFICATE_MODE": "tls", "CERTIFICATE_ACTION": "initial",
                    "CERTIFICATE_ATTEMPT_ID": "a" * 32, "CERTIFICATE_CONFIG_JSON": "{}"}
        der = b"0" + b"a" * 200
        self.result = {"certificateId": "synthetic-certificate", "secretId": "synthetic-secret",
                       "certificateThumbprint": hashlib.sha1(der, usedforsecurity=False).hexdigest(),
                       "notBefore": 1, "expires": 3600, "publicCertificate": base64.b64encode(der).decode(),
                       "dnsNames": ["gateway.example.com"]}
        self.storage = MagicMock()
        self.storage.read_json.return_value = None
        self.lease = MagicMock()
        self.outcome = "tls-check-confirmed"
        self.receipt_path = "receipts/" + self.env["CERTIFICATE_ATTEMPT_ID"] + ".json"

    def run_job(self):
        with patch.object(worker, "Storage", return_value=self.storage), \
                patch.object(worker, "Lease", return_value=self.lease), \
                patch.object(worker, "run_worker", return_value=(self.result, self.outcome)) as run_worker:
            self.run_worker = run_worker
            return worker.run(self.env)

    def test_receipt_is_bound_to_attempt_mode_action_and_verified_lease(self):
        self.assertEqual(self.run_job(), "succeeded")
        self.run_worker.assert_called_once_with(self.lease.__enter__.return_value, "tls", "initial")
        self.lease.__enter__.return_value.verify.assert_called_once()
        self.storage.write_json.assert_called_once_with(self.receipt_path, {
            "attemptId": self.env["CERTIFICATE_ATTEMPT_ID"], "mode": "tls", "action": "initial",
            "result": self.result,
        }, new=True)

    def test_receipt_is_not_written_when_lease_was_lost(self):
        self.lease.__enter__.return_value.verify.side_effect = worker.JobError("lease-lost")
        with self.assertRaisesRegex(worker.JobError, "lease-lost"):
            self.run_job()
        self.storage.write_json.assert_not_called()

    def test_same_attempt_reuses_receipt_and_conflicting_receipt_stops(self):
        self.storage.read_json.return_value = {
            "attemptId": self.env["CERTIFICATE_ATTEMPT_ID"], "mode": "tls", "action": "initial", "result": self.result,
        }
        self.assertEqual(self.run_job(), "already-succeeded")
        self.run_worker.assert_not_called()
        self.storage.read_json.return_value["action"] = "renew"
        with self.assertRaisesRegex(worker.JobError, "unrelated-existing-receipt"):
            self.run_job()
        self.run_worker.assert_not_called()

    def test_scheduled_non_divisor_renewal_respects_durable_check_interval(self):
        self.env = {"CERTIFICATE_MODE": "tls", "CERTIFICATE_ACTION": "renew",
                    "CERTIFICATE_CONFIG_JSON": json.dumps({"renewIntervalHours": 5})}
        self.storage.read_json.side_effect = [None, {"checkedAt": 100}]
        with patch.object(worker.time, "time", return_value=110):
            self.assertEqual(self.run_job(), "not-due")
        self.run_worker.assert_not_called()
        self.storage.write_json.assert_not_called()

    def test_scheduled_check_and_publication_have_distinct_normal_notifications(self):
        self.env["CERTIFICATE_ACTION"] = "renew"
        del self.env["CERTIFICATE_ATTEMPT_ID"]
        for outcome in ("tls-check-confirmed", "tls-version-published"):
            with self.subTest(outcome=outcome), patch("builtins.print") as output:
                self.outcome = outcome
                self.assertEqual(self.run_job(), "succeeded")
                output.assert_any_call(f"certificate-maintenance:{outcome}", flush=True)
                leaf = base64.b64decode(self.result["publicCertificate"])
                output.assert_any_call(json.dumps({"scheduledTlsExpiry": self.result["expires"],
                                                   "publicLeafSha256": hashlib.sha256(leaf).hexdigest()}), flush=True)

    def test_scheduled_failure_and_manual_success_do_not_emit_normal_notification(self):
        with patch("builtins.print") as output:
            self.assertEqual(self.run_job(), "succeeded")
            output.assert_called_once_with("certificate-job-expiry-unix:3600", flush=True)
        self.env["CERTIFICATE_ACTION"] = "renew"
        del self.env["CERTIFICATE_ATTEMPT_ID"]
        self.storage.write_json.side_effect = worker.JobError("receipt-write-failed")
        with patch("builtins.print") as output, self.assertRaisesRegex(worker.JobError, "receipt-write-failed"):
            self.run_job()
        output.assert_not_called()

    def test_finite_lease_is_verified_and_released_with_exact_identifier(self):
        lease = worker.Lease(self.storage, "locks/tls.lock")
        self.storage.blob.return_value = ({"x-ms-lease-id": lease.identifier}, b"")
        with patch.object(worker.threading, "Thread") as heartbeat:
            with lease:
                lease.verify()
        heartbeat.return_value.start.assert_called_once()
        self.assertTrue(lease.stop.is_set())
        self.storage.write.assert_called_once_with("locks/tls.lock", b"", new=True)
        acquire, renew, release = self.storage.blob.call_args_list
        self.assertEqual(acquire.args[2], {
            "x-ms-lease-action": "acquire", "x-ms-lease-duration": "60",
            "x-ms-proposed-lease-id": lease.identifier,
        })
        self.assertEqual(renew.args[2], {"x-ms-lease-action": "renew", "x-ms-lease-id": lease.identifier})
        self.assertEqual(release.args[2], {"x-ms-lease-action": "release", "x-ms-lease-id": lease.identifier})

    def test_heartbeat_failure_fences_later_receipt_publication(self):
        lease = worker.Lease(self.storage, "locks/tls.lock")
        with patch.object(lease.stop, "wait", return_value=False), \
                patch.object(lease, "change", side_effect=worker.HttpFailure(412)):
            lease.renew()
            self.assertTrue(lease.lost.is_set())
            with self.assertRaisesRegex(worker.JobError, "lease-lost"):
                lease.verify()

    def test_token_endpoint_is_local_and_redirect_free(self):
        self.assertEqual(worker.local_identity_url("http://localhost:10000/msi/token"),
                         "http://localhost:10000/msi/token")
        with self.assertRaises((worker.JobError, ValueError)):
            worker.local_identity_url("http://example.com/identity")
        with self.assertRaises(worker.JobError):
            worker.local_identity_url("http://localhost/token?resource=other")

    def test_worker_failure_reports_only_a_controlled_stage(self):
        process = MagicMock(returncode=1)
        process.poll.return_value = 1
        process.communicate.return_value = (
            b"SYNTHETIC_PRIVATE_VALUE\nCERTIFICATE_STAGE:acme-state-backup\n"
            b"CERTIFICATE_STAGE:SYNTHETIC_PRIVATE_VALUE\n", None,
        )
        self.lease.lost.is_set.return_value = False
        with patch.object(worker.subprocess, "Popen", return_value=process) as start:
            with self.assertRaisesRegex(worker.JobError, "^acme-state-backup$"):
                worker.run_worker(self.lease, "tls", "renew")
        self.assertEqual(start.call_args.kwargs["stderr"], subprocess.DEVNULL)

    @unittest.skipUnless(PWSH, "PowerShell is required to exercise ACME order logic")
    def test_acme_order_intent_precedes_creation_and_uncertain_order_blocks_new_request(self):
        process = subprocess.run(
            [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
             str(ROOT / "tests/certificates/certificate-job-order-offline.ps1")],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)


if __name__ == "__main__":
    unittest.main()
