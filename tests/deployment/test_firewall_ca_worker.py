"""Exercise the A/B certificate state machine with synthetic Key Vault responses."""
import base64
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/operations"))

import firewall_ca_worker as worker
from firewall_ca_shared import AzureRequestError, SharedStateConflict, SharedStateError, SLOT_NAMES, Snapshot, new_state


VAULT = "https://" + ".".join(("example-vault", "vault", "azure", "net"))
NOW = datetime.now(timezone.utc)
EXPIRY = int((NOW + timedelta(days=20)).timestamp())


class Memory:
    def __init__(self, document):
        self.document = document

    @contextmanager
    def lease(self):
        yield self

    def read(self, **kwargs):
        return Snapshot(self.document, '"example"')

    def replace(self, snapshot, document):
        assert snapshot.document is self.document
        self.document = document
        return self.read()

    def verify_held(self):
        pass


def signed_cert(slot, version, public_bytes):
    return {"sid": f"{VAULT}/secrets/{SLOT_NAMES[slot]}/{version * 32}",
            "id": f"{VAULT}/certificates/{SLOT_NAMES[slot]}/{version * 32}",
            "cer": base64.b64encode(public_bytes).decode(),
            "attributes": {"exp": EXPIRY, "enabled": True}}


def pending(slot, *, request_id="3" * 32, status="inProgress", csr="YWJjZA"):
    return {"id": f"{VAULT}/certificates/{SLOT_NAMES[slot]}/pending",
            "request_id": request_id, "status": status, "csr": csr,
            "issuer": {"name": "Unknown"}, "cancellation_requested": False}


class IssuanceTests(unittest.TestCase):
    def setUp(self):
        self.trust = {"certificateVaultUrl": VAULT, "slotNames": SLOT_NAMES,
                      "rootCaData": "U1lOVEhFVElD", "rootKeyType": "RSA"}
        self.state = Memory(new_state(self.trust))
        self.vault = Mock(spec=worker.Vault)
        self.vault.origin = VAULT
        self.root = Mock()
        self.vaults = {}
        self.vault.certificate.side_effect = lambda slot, **kwargs: self.vaults.get(slot)
        self.vault.pinned_certificate.side_effect = lambda entry: self.vaults[entry["slot"]]
        self.policy = Mock()
        self.expiries = {self.trust["rootCaData"]: NOW + timedelta(days=1825)}
        self.enterContext(patch.object(worker, "_root_expiry", side_effect=self.expiries.get))

    def setup_request(self, *, slot, previous=False):
        certificate = signed_cert(slot, "1", b"synthetic-one")
        active = worker._entry(slot, certificate)
        self.vaults[slot] = certificate
        slots = {slot: active}
        if previous:
            prev_slot = "b" if slot == "a" else "a"
            self.vaults[prev_slot] = signed_cert(prev_slot, "2", b"synthetic-previous")
            slots[prev_slot] = worker._entry(prev_slot, self.vaults[prev_slot])
        self.state.document.update(active=active, slots=slots)
        return Memory(worker._request_for(active))

    def mock_issuance(self, slot, *, lose_merge_reply=False, lose_create_reply=False,
                      changed_csr=False, stale_latest=False, reject_once=None,
                      pending_alias=False, current_operation=None):
        path = f"certificates/{SLOT_NAMES[slot]}"
        cert = signed_cert(slot, "3", f"new-synthetic-der-{slot}".encode("ascii"))
        started = False
        completed = False

        def request(method, endpoint, body=None, **kwargs):
            nonlocal started, completed, reject_once
            if method == "POST" and reject_once is not None and endpoint == f"{path}/{reject_once}":
                reject_once = None
                raise worker._VaultResponseError("vault-certificate-create", status=429)
            if endpoint == f"{path}/pending":
                if kwargs.get("pending_id") is None:
                    if pending_alias and started and not completed:
                        return current_operation if current_operation is not None else pending(slot)
                    return None
                self.assertEqual(kwargs["pending_id"], "3" * 32)
                return pending(slot, status="completed" if completed else "inProgress",
                               csr="ZWZnaA" if changed_csr else "YWJjZA")
            if endpoint == f"{path}/create":
                self.assertEqual(body["policy"]["key_props"]["reuse_key"], False)
                self.assertEqual(body["policy"]["x509_props"]["subject"], f"CN=Firewall Inspection CA {slot.upper()}")
                self.assertEqual(self.state.document["issuance"]["phase"], "create-requested")
                if lose_create_reply:
                    raise SharedStateError("simulated lost create response")
                started = True
                return pending(slot)
            if endpoint == f"{path}/policy":
                return worker._intermediate_policy(slot)
            if endpoint == f"{path}/pending/merge":
                self.assertEqual(self.state.document["issuance"]["publicCertificate"], cert["cer"])
                self.assertEqual(self.state.document["issuance"]["phase"], "merge-requested")
                self.assertEqual(body, {"x5c": [cert["cer"]]})
                completed = True
                if not stale_latest:
                    self.vaults[slot] = cert
                if lose_merge_reply:
                    raise SharedStateError("simulated lost response")
                return cert
            self.fail(f"unexpected Vault request {method} {endpoint}")

        if pending_alias:
            def certificate(selected, **kwargs):
                if selected == slot and started and not completed:
                    raise worker._IncompleteCertificateAlias("The synthetic alias is awaiting publication")
                return self.vaults.get(selected)

            self.vault.certificate.side_effect = certificate
        self.vault.request.side_effect = request
        return cert

    def issue(self, requests, *, first_run=False, rehearsal=None, now=NOW, root_enabled=False):
        return worker.issue(self.state, self.trust, self.root, self.vault, now=now, rehearsal=rehearsal,
                            first_run=first_run, requests=requests, verify_policy=self.policy,
                            clock_sleep=Mock(), root_enabled=root_enabled)

    def dev_rehearsal(self):
        self.trust = {**self.trust, "capacityProfile": "dev", "environmentName": "dev"}
        self.state.document["trust"] = self.trust
        self.setup_request(slot="a")
        self.vaults["a"]["attributes"].update(
            created=int((NOW - timedelta(days=4)).timestamp()),
            exp=int((NOW + timedelta(days=600)).timestamp()),
        )
        return {"intervalDays": 3}

    def test_initial_a_and_subsequent_b_use_distinct_names(self):
        self.state.document["request"] = worker._request_for(None)
        a = self.mock_issuance("a")
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": a["cer"]})):
            self.assertTrue(self.issue(None, first_run=True))
        self.assertEqual(self.state.document["active"], worker._entry("a", a))
        self.vaults["a"]["attributes"]["exp"] = EXPIRY
        b = self.mock_issuance("b")
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
            self.assertTrue(self.issue(Memory(worker._request_for(self.state.document["active"]))))
        self.assertEqual(self.state.document["candidate"], worker._entry("b", b))
        self.assertEqual(self.state.document["active"], worker._entry("a", a))

    def test_pending_latest_alias_does_not_block_initial_certificate(self):
        self.state.document["request"] = worker._request_for(None)
        a = self.mock_issuance("a", pending_alias=True)
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": a["cer"]})):
            self.assertTrue(self.issue(None, first_run=True))
        self.assertEqual(self.state.document["active"], worker._entry("a", a))
        self.assertIsNone(self.state.document["issuance"])

    def test_pending_latest_alias_resumes_against_the_pinned_prior_certificate(self):
        requests = self.setup_request(slot="a", previous=True)
        prior = self.state.document["slots"]["b"]
        b = self.mock_issuance("b", pending_alias=True)
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", side_effect=SharedStateError("interrupted verification"))):
            with self.assertRaisesRegex(SharedStateError, "interrupted verification"):
                self.issue(requests)
        self.assertEqual(self.state.document["issuance"]["phase"], "pending-confirmed")
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
            self.assertTrue(self.issue(requests))
        self.assertIn(prior, [call.args[0] for call in self.vault.pinned_certificate.call_args_list])
        self.assertEqual(self.state.document["candidate"], worker._entry("b", b))
        path = f"certificates/{SLOT_NAMES['b']}"
        self.assertEqual([call.args[1] for call in self.vault.request.call_args_list if call.args[0] == "POST"],
                         [f"{path}/create", f"{path}/pending/merge"])

    def test_pending_latest_alias_refuses_an_unrelated_current_operation_or_csr(self):
        cases = ((pending("b", request_id="4" * 32), "different or canceled pending"),
                 (pending("b", csr="ZWZnaA"), "does not match its protected journal"))
        for current, message in cases:
            with self.subTest(message=message):
                self.setUp()
                requests = self.setup_request(slot="a")
                b = self.mock_issuance("b", pending_alias=True, current_operation=current)
                with (patch.object(worker, "_signing_key", return_value={}),
                      patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
                    with self.assertRaisesRegex(SharedStateError, message):
                        self.issue(requests)
                self.assertEqual(self.state.document["issuance"]["phase"], "signed")
                self.assertIsNone(self.state.document["candidate"])
                posts = [call.args[1] for call in self.vault.request.call_args_list if call.args[0] == "POST"]
                self.assertEqual(posts, [f"certificates/{SLOT_NAMES['b']}/create"])

    def test_incomplete_alias_without_an_issuance_journal_cannot_start_a_create(self):
        requests = self.setup_request(slot="a")
        self.vault.certificate.side_effect = [self.vaults["a"], worker._IncompleteCertificateAlias("pending")]
        with self.assertRaises(worker._IncompleteCertificateAlias):
            self.issue(requests)
        self.vault.request.assert_not_called()
        self.assertIsNone(self.state.document["issuance"])

    def test_a_after_b_recovers_from_ambiguous_merge_without_reissuing(self):
        requests = self.setup_request(slot="b", previous=True)
        a = self.mock_issuance("a", lose_merge_reply=True)
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": a["cer"]}) as crypto):
            with self.assertRaisesRegex(SharedStateError, "lost response"):
                self.issue(requests)
            self.vault.request.reset_mock()
            self.assertTrue(self.issue(requests))
            self.vault.request.assert_called_once_with(
                "GET", f"certificates/{SLOT_NAMES['a']}/pending", missing=True, pending_id="3" * 32,
            )
        self.assertEqual([call.args[0] for call in crypto.call_args_list], ["intermediate", "verify", "verify"])
        self.assertEqual(self.state.document["candidate"]["slot"], "a")
        self.assertEqual(self.state.document["active"]["slot"], "b")

    def test_live_policy_mismatch_blocks_issuance(self):
        requests = self.setup_request(slot="a")
        self.policy.side_effect = SharedStateError("pin mismatch")
        with self.assertRaisesRegex(SharedStateError, "pin mismatch"):
            self.issue(requests)
        self.vault.request.assert_not_called()

    def test_first_attempt_refuses_preexisting_pending_operation(self):
        requests = self.setup_request(slot="a")
        self.vault.request.return_value = pending("b")
        with patch.object(worker, "_crypto") as crypto:
            with self.assertRaisesRegex(SharedStateError, "unowned pending"):
                self.issue(requests)
        self.vault.request.assert_called_once_with("GET", f"certificates/{SLOT_NAMES['b']}/pending", missing=True)
        crypto.assert_not_called()
        self.assertIsNone(self.state.document["issuance"])

    def test_create_final_read_failure_can_retry_without_adopting_an_operation(self):
        requests = self.setup_request(slot="a")
        b = self.mock_issuance("b")
        self.policy.side_effect = [None, SharedStateError("synthetic policy read failed")]
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
            with self.assertRaisesRegex(SharedStateError, "policy read failed"):
                self.issue(requests)
            self.assertIsNone(self.state.document["issuance"])
            self.assertFalse(any(call.args[0] == "POST" for call in self.vault.request.call_args_list))
            self.policy.side_effect = None
            self.assertTrue(self.issue(requests))
        self.assertEqual(self.state.document["candidate"], worker._entry("b", b))

    def test_merge_final_read_failure_can_retry_only_merge(self):
        requests = self.setup_request(slot="a")
        b = self.mock_issuance("b")
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]}),
              patch.object(worker, "_check_inactive_version",
                           side_effect=[None, SharedStateError("synthetic certificate read failed"), None])):
            with self.assertRaisesRegex(SharedStateError, "certificate read failed"):
                self.issue(requests)
            self.assertEqual(self.state.document["issuance"]["phase"], "signed")
            self.assertTrue(self.issue(requests))
        posts = [call.args[1] for call in self.vault.request.call_args_list if call.args[0] == "POST"]
        prefix = f"certificates/{SLOT_NAMES['b']}"
        self.assertEqual(posts, [f"{prefix}/create", f"{prefix}/pending/merge"])
        self.assertEqual(self.state.document["candidate"], worker._entry("b", b))

    def test_explicit_vault_rejection_allows_only_the_rejected_write_to_retry(self):
        for rejected, prior_phase in (("create", None), ("pending/merge", "signed")):
            with self.subTest(rejected=rejected):
                self.setUp()
                requests = self.setup_request(slot="a")
                b = self.mock_issuance("b", reject_once=rejected)
                with (patch.object(worker, "_signing_key", return_value={}),
                      patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
                    with self.assertRaisesRegex(SharedStateError, "HTTP 429"):
                        self.issue(requests)
                    issuance = self.state.document["issuance"]
                    self.assertEqual(issuance["phase"] if issuance else None, prior_phase)
                    self.assertTrue(self.issue(requests))
                prefix = f"certificates/{SLOT_NAMES['b']}"
                posts = [call.args[1].removeprefix(f"{prefix}/") for call in self.vault.request.call_args_list
                         if call.args[0] == "POST"]
                self.assertEqual(posts.count(rejected), 2)
                self.assertEqual(len(posts), 3)
                self.assertEqual(self.state.document["candidate"], worker._entry("b", b))

    def test_vault_authorization_failure_occurs_before_http_send(self):
        vault = worker.Vault(VAULT, Mock(side_effect=SharedStateError("synthetic credential failure")))
        vault.http = Mock()
        with self.assertRaisesRegex(worker._VaultWriteNotSent, "could not acquire authorization"):
            vault.request("POST", "certificates/example/create", {})
        vault.http.request.assert_not_called()

    def test_lost_create_does_not_adopt_unpinned_operation_or_repeat_post(self):
        requests = self.setup_request(slot="a")
        self.mock_issuance("b", lose_create_reply=True)
        with patch.object(worker, "_crypto") as crypto:
            with self.assertRaisesRegex(SharedStateError, "lost create response"):
                self.issue(requests)
            self.vault.request.reset_mock()
            self.vault.request.side_effect = None
            self.vault.request.return_value = pending("b")
            with self.assertRaisesRegex(SharedStateError, "create response is unconfirmed"):
                self.issue(requests)
        crypto.assert_not_called()
        self.vault.request.assert_not_called()
        self.assertEqual(self.state.document["issuance"]["phase"], "create-requested")

    def test_changed_csr_is_rejected_before_signing(self):
        requests = self.setup_request(slot="a")
        self.mock_issuance("b", changed_csr=True)
        with patch.object(worker, "_signing_key") as sign, patch.object(worker, "_crypto") as crypto:
            with self.assertRaisesRegex(SharedStateError, "pending CSR changed"):
                self.issue(requests)
        sign.assert_not_called()
        crypto.assert_not_called()
        self.assertEqual(self.state.document["issuance"]["phase"], "pending-confirmed")

    def test_completed_merge_with_stale_latest_observation_is_not_repeated(self):
        requests = self.setup_request(slot="a", previous=True)
        b = self.mock_issuance("b", stale_latest=True)
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
            with self.assertRaisesRegex(SharedStateError, "Latest certificate differs"):
                self.issue(requests)
            self.vault.request.reset_mock()
            self.vaults["b"] = b
            self.assertTrue(self.issue(requests))
        self.vault.request.assert_called_once_with(
            "GET", f"certificates/{SLOT_NAMES['b']}/pending", missing=True, pending_id="3" * 32,
        )
        self.assertEqual(self.state.document["candidate"], worker._entry("b", b))

    def test_bootstrap_retries_only_read_only_permission_propagation(self):
        self.root.request.side_effect = [worker._VaultResponseError("vault-key-read", status=403), None]
        absent = Mock()
        absent.read.side_effect = [
            AzureRequestError("blob-read", status=403), None, None,
        ]
        sleep = Mock()
        self.assertIsNone(worker._bootstrap_ready(absent, self.root, self.vault, clock_sleep=sleep))
        self.assertEqual([call.args[0] for call in self.root.request.call_args_list], ["GET", "GET"])
        self.vault.certificate.assert_called_once_with("a", missing=True)
        self.assertEqual(sleep.call_count, 2)

    def test_pending_client_scopes_the_request_identifier_to_read_only(self):
        vault = worker.Vault(VAULT, lambda _: "synthetic-token")
        with patch.object(vault.http, "request", return_value=(404, {}, b"")) as read:
            self.assertIsNone(vault.request("GET", f"certificates/{SLOT_NAMES['a']}/pending",
                                            missing=True, pending_id="3" * 32))
            self.assertTrue(read.call_args.args[1].endswith("request_id=" + "3" * 32))
            with self.assertRaisesRegex(SharedStateError, "exact Key Vault"):
                vault.request("POST", f"certificates/{SLOT_NAMES['a']}/pending", pending_id="3" * 32)
        read.assert_called_once()

    def test_certificate_client_distinguishes_a_pending_alias_from_a_published_version(self):
        vault = worker.Vault(VAULT, lambda _: "synthetic-token")
        certificate = signed_cert("b", "3", b"synthetic-published-certificate")
        incomplete = {"id": certificate["id"]}
        with patch.object(vault, "request", return_value=incomplete):
            with self.assertRaises(worker._IncompleteCertificateAlias):
                vault.certificate("b", missing=True)
            with self.assertRaisesRegex(SharedStateError, "unexpected versioned CA identifier") as caught:
                vault.certificate("b", version="3" * 32)
            self.assertNotIsInstance(caught.exception, worker._IncompleteCertificateAlias)
        malformed = ({"cer": certificate["cer"]}, {**incomplete, "cer": certificate["cer"]},
                     {**certificate, "cer": ""}, {**certificate, "attributes": {"enabled": False}},
                     {**certificate, "sid": signed_cert("b", "4", b"other")["sid"]})
        for response in malformed:
            with (self.subTest(fields=sorted(response)), patch.object(vault, "request", return_value=response),
                  self.assertRaises(SharedStateError) as caught):
                vault.certificate("b")
            self.assertNotIsInstance(caught.exception, worker._IncompleteCertificateAlias)

    def test_scheduler_and_signer_keep_exact_rehearsal_marker(self):
        rehearsal = self.dev_rehearsal()
        requests = Mock()
        self.assertEqual(worker.schedule(self.state, requests, self.trust, self.vault,
                                         now=NOW, rehearsal=rehearsal), "renewal-requested")
        request = requests.initialize.call_args.args[0]
        self.assertEqual(request["rehearsal"], rehearsal)
        b = self.mock_issuance("b")
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
            self.assertTrue(self.issue(Memory(request), rehearsal=rehearsal))
        self.assertEqual(self.state.document["candidateRehearsal"], rehearsal)

    def test_disabled_queued_rehearsal_starts_no_csr(self):
        rehearsal = self.dev_rehearsal()
        request = worker._request_for(self.state.document["active"], rehearsal=rehearsal)
        self.state.document["request"] = request
        self.assertFalse(self.issue(Memory(request)))
        self.assertIsNone(self.state.document["request"])
        self.vault.request.assert_not_called()

    def test_non_integer_request_interval_cannot_start_a_csr(self):
        rehearsal = self.dev_rehearsal()
        request = worker._request_for(self.state.document["active"], rehearsal={"intervalDays": 3.0})
        self.assertFalse(self.issue(Memory(request), rehearsal=rehearsal))
        self.vault.request.assert_not_called()

    def test_scheduler_replaces_disabled_rehearsal_with_normal_expiry_request(self):
        rehearsal = self.dev_rehearsal()
        self.vaults["a"]["attributes"]["exp"] = EXPIRY
        active = self.state.document["active"]
        request = worker._request_for(active, rehearsal=rehearsal)
        requests = Memory(request)
        requests.initialize = Mock(side_effect=SharedStateConflict())
        self.assertEqual(worker.schedule(self.state, requests, self.trust, self.vault, now=NOW),
                         "renewal-requested")
        self.assertNotIn("rehearsal", requests.document)
        self.assertNotEqual(requests.document["id"], request["id"])

    def test_scheduler_distinguishes_completed_check_from_pending_work(self):
        with self.assertRaisesRegex(SharedStateError, "active Firewall CA"):
            worker.schedule(self.state, Mock(), self.trust, self.vault, now=NOW)
        self.setup_request(slot="a")
        self.vaults["a"]["attributes"]["exp"] = int((NOW + timedelta(days=600)).timestamp())
        active = self.state.document["active"]
        request = worker._request_for(active)
        requests = Memory(request)
        requests.initialize = Mock(side_effect=SharedStateConflict())
        self.assertEqual(worker.schedule(self.state, requests, self.trust, self.vault, now=NOW), "not-due")
        requests.initialize.assert_not_called()
        self.vaults["a"]["attributes"]["exp"] = EXPIRY
        self.assertEqual(worker.schedule(self.state, requests, self.trust, self.vault, now=NOW), "renewal-queued")
        self.state.document["request"] = request
        self.assertEqual(worker.schedule(self.state, requests, self.trust, self.vault, now=NOW), "renewal-in-progress")

    def test_scheduler_tracks_active_expiry_while_issuing_a_different_certificate(self):
        requests = self.setup_request(slot="b", previous=True)
        active = self.state.document["active"]
        self.state.document["request"] = requests.document
        self.vaults["a"]["attributes"]["exp"] = EXPIRY + 60
        with redirect_stdout(StringIO()) as logs:
            outcome = worker.schedule(self.state, requests, self.trust, self.vault, now=NOW)
        self.assertEqual(outcome, "renewal-in-progress")
        self.vault.pinned_certificate.assert_called_once_with(active)
        self.assertEqual(json.loads(logs.getvalue().splitlines()[1]), {
            "firewallCa": "intermediate", "expiryStatus": "near-expiry", "expiresUnix": EXPIRY,
        })

    def test_scheduler_cannot_report_last_committed_slot_as_live_if_policy_moved(self):
        requests = self.setup_request(slot="a", previous=True)
        self.state.document.update(candidate=self.state.document["slots"]["b"], pending={"phase": "apply-requested"})
        with (patch.object(worker, "require_live_active_policy", side_effect=SharedStateError("unconfirmed")) as check,
              redirect_stdout(StringIO()) as logs, self.assertRaises(SharedStateError)):
            worker.schedule(self.state, requests, self.trust, self.vault, now=NOW)
        check.assert_called_once_with(self.trust, self.state.document["active"], token=worker.managed_identity_token)
        self.vault.pinned_certificate.assert_not_called()
        self.assertEqual(json.loads(logs.getvalue().splitlines()[1]), {
            "firewallCa": "intermediate", "expiryStatus": "unknown", "expiresUnix": None,
        })

    def test_scheduler_missing_active_expiry_reports_unknown_without_queuing_or_exposing_values(self):
        self.setup_request(slot="a")
        for value in (None, True, -2, 2**64, "private-test-value"):
            self.vaults["a"]["attributes"]["exp"] = value
            requests = Mock()
            with self.subTest(value=value), redirect_stdout(StringIO()) as logs, self.assertRaises(SharedStateError):
                worker.schedule(self.state, requests, self.trust, self.vault, now=NOW)
            requests.initialize.assert_not_called()
            self.assertEqual(json.loads(logs.getvalue().splitlines()[1]), {
                "firewallCa": "intermediate", "expiryStatus": "unknown", "expiresUnix": None,
            })

    def test_scheduler_reports_active_expiry_independently_of_unreadable_root(self):
        self.expiries.clear()
        requests = self.setup_request(slot="a")
        self.state.document["request"] = requests.document
        env = {"EGAKUMI_CA_TRUST_JSON": json.dumps(self.trust),
               "EGAKUMI_CA_STATE_URL": "state", "EGAKUMI_CA_REQUEST_URL": "request"}
        with (patch.object(worker.sys, "argv", ["worker", "scheduler"]),
              patch.dict(worker.os.environ, env, clear=True),
              patch.object(worker, "BlobState", side_effect=[self.state, requests]),
              patch.object(worker, "Vault", return_value=self.vault),
              redirect_stdout(StringIO()) as logs, redirect_stderr(StringIO()) as warnings):
            worker.main()
        self.assertEqual([json.loads(line) for line in logs.getvalue().splitlines()], [
            {"firewallCa": "root", "rootRotationEnabled": False, "expiryStatus": "unknown", "expiresUnix": None},
            {"firewallCa": "intermediate", "expiryStatus": "near-expiry", "expiresUnix": EXPIRY},
            {"renewalCheck": "renewal-in-progress", "rootRotationEnabled": False},
        ])
        self.assertEqual(warnings.getvalue().strip(),
                         'Firewall CA execution failed. {"mode":"scheduler","operation":"root-expiry-unavailable"}')

    def test_accepted_key_vault_merge_can_reconcile_after_mode_removal(self):
        rehearsal = self.dev_rehearsal()
        requests = Memory(worker._request_for(self.state.document["active"], rehearsal=rehearsal))
        b = self.mock_issuance("b", lose_merge_reply=True)
        with (patch.object(worker, "_signing_key", return_value={}),
              patch.object(worker, "_crypto", return_value={"certificate": b["cer"]})):
            with self.assertRaisesRegex(SharedStateError, "lost response"):
                self.issue(requests, rehearsal=rehearsal)
            self.vault.request.reset_mock()
            self.assertTrue(self.issue(requests))
        self.vault.request.assert_called_once_with(
            "GET", f"certificates/{SLOT_NAMES['b']}/pending", missing=True, pending_id="3" * 32,
        )
        self.assertEqual(self.state.document["candidateRehearsal"], rehearsal)

    def prepare_root_rotation(self, *, lose_merge_reply=False):
        self.setup_request(slot="a")
        self.vaults["a"]["attributes"]["exp"] = int((NOW + timedelta(days=500)).timestamp())
        origin = VAULT.replace("example-vault", "example-root")
        key_base = f"{origin}/keys/{worker.ROOT_KEY}/"
        self.trust.update(rootVaultUrl=origin, rootKeyId=key_base + "1" * 32,
                          rootSha256=worker.certificate_digest(self.trust["rootCaData"]))
        self.old_root = {name: self.trust[name] for name in ("rootCaData", "rootKeyId", "rootSha256")}
        self.root = worker.Vault(origin, Mock(return_value="synthetic"))
        self.bundle = {
            "key": {"kid": key_base + "2" * 32, "kty": "RSA", "key_ops": ["sign"],
                    "n": base64.b64encode(b"x" * 512).decode(), "e": "AQAB"},
            "attributes": {"enabled": True, "exportable": False},
        }
        self.root.request = Mock(return_value=self.bundle)
        public_root = base64.b64encode(b"synthetic-new-root").decode()
        self.next_root = {"rootCaData": public_root, "rootKeyId": self.bundle["key"]["kid"],
                          "rootSha256": worker.certificate_digest(public_root)}
        self.expiries[self.trust["rootCaData"]] = NOW + timedelta(days=910)
        self.expiries[public_root] = NOW + timedelta(days=1825)
        self.new_cert = self.mock_issuance("b", lose_merge_reply=lose_merge_reply)
        self.new_cert["attributes"]["exp"] = int((NOW + timedelta(days=730)).timestamp())

        def crypto(mode, payload, token=None):
            if mode == "verify":
                return {"valid": True}
            self.assertEqual(payload["keyId"], self.next_root["rootKeyId"])
            if mode == "root":
                self.assertEqual(self.state.document["rootRotation"]["phase"], "key-created")
                return {"certificate": public_root}
            self.assertEqual(mode, "intermediate")
            self.assertEqual(payload["validityDays"], 730)
            self.assertEqual(self.state.document["rootRotation"]["phase"], "issued")
            self.assertEqual(payload["rootCertificate"], public_root)
            return {"certificate": self.new_cert["cer"]}

        self.crypto = self.enterContext(patch.object(worker, "_crypto", side_effect=crypto))
        self.queue = Mock()
        self.queue.read.return_value = None

    def test_root_rotation_stages_new_chain_only_when_enabled_and_due(self):
        self.prepare_root_rotation()
        self.assertFalse(self.issue(self.queue))
        self.assertFalse(self.issue(self.queue, now=NOW - timedelta(seconds=1), root_enabled=True))
        self.root.request.assert_not_called()
        self.policy.assert_not_called()
        with redirect_stdout(StringIO()) as logs:
            self.assertTrue(self.issue(self.queue, root_enabled=True))
            self.assertFalse(self.issue(self.queue, root_enabled=True))
        self.assertEqual([json.loads(line) for line in logs.getvalue().splitlines()], [
            {"rootRotation": "key-created"}, {"rootRotation": "issued"}, {"rootRotation": "staged"},
        ])
        document = self.state.document
        self.assertEqual(document["rootRotation"], {
            "phase": "staged", "keyId": self.next_root["rootKeyId"], "startedAt": NOW.isoformat(),
            "nextRoot": self.next_root,
        })
        self.assertEqual(document["active"]["slot"], "a")
        self.assertEqual(document["candidate"], worker._entry("b", self.new_cert))
        self.assertIsNone(document["candidateRehearsal"])
        self.assertEqual(document["trust"]["rootKeyId"], self.old_root["rootKeyId"])
        self.assertIsNone(document.get("activeRoot"))
        self.assertTrue(all(call.args[0]["rootKeyId"] == self.old_root["rootKeyId"]
                            for call in self.policy.call_args_list))
        create, pinned_root, pinned_child = self.root.request.call_args_list
        self.assertEqual(create.args, ("POST", f"keys/{worker.ROOT_KEY}/create", {
            "kty": "RSA", "key_size": 4096, "key_ops": ["sign"],
            "attributes": {"enabled": True, "exportable": False},
        }))
        for read in (pinned_root, pinned_child):
            self.assertEqual(read.args, ("GET", f"keys/{worker.ROOT_KEY}/" + "2" * 32))
        self.assertEqual([call.args[1]["rootCertificate"] for call in self.crypto.call_args_list
                          if call.args[0] == "verify"], [self.old_root["rootCaData"],
                                                        self.next_root["rootCaData"], self.next_root["rootCaData"]])

    def test_applier_reads_pinned_public_key_and_verifies_the_selected_chain(self):
        self.prepare_root_rotation()
        trust = {**self.trust, **self.next_root}
        with patch.object(worker, "Vault", return_value=self.root) as vault:
            worker._verify_root_key(trust, b"new-der")
        vault.assert_called_once_with(trust["rootVaultUrl"], worker.managed_identity_token)
        self.root.request.assert_called_once_with("GET", f"keys/{worker.ROOT_KEY}/" + "2" * 32, missing=False)
        self.crypto.assert_called_once_with("verify", {
            "rootCertificate": trust["rootCaData"], "certificate": base64.b64encode(b"new-der").decode(),
            "minimumRemainingDays": 0, "rootKey": {"modulus": self.bundle["key"]["n"], "exponent": "AQAB"},
        })

    def test_root_rotation_stops_on_policy_mismatch_before_creating_a_key(self):
        self.prepare_root_rotation()
        self.policy.side_effect = SharedStateError("policy mismatch")
        with self.assertRaisesRegex(SharedStateError, "policy mismatch"):
            self.issue(self.queue, root_enabled=True)
        self.assertIsNone(self.state.document.get("rootRotation"))
        self.root.request.assert_not_called()

    def test_root_rotation_replaces_queued_rehearsal_with_a_single_new_chain(self):
        self.prepare_root_rotation()
        self.trust.update(capacityProfile="dev", environmentName="dev")
        self.vaults["a"]["attributes"]["created"] = int((NOW - timedelta(days=4)).timestamp())
        rehearsal = {"intervalDays": 3}
        request = worker._request_for(self.state.document["active"], rehearsal=rehearsal)
        self.queue.read.return_value = Snapshot(request, '"sample"')
        self.assertTrue(self.issue(self.queue, root_enabled=True, rehearsal=rehearsal))
        self.assertFalse(self.issue(self.queue, root_enabled=True, rehearsal=rehearsal))
        self.assertEqual(self.state.document["rootRotation"]["phase"], "staged")
        self.assertIsNone(self.state.document["candidateRehearsal"])
        self.assertNotEqual(self.state.document["lastRequestId"], request["id"])
        self.assertEqual([call.args[0] for call in self.crypto.call_args_list if call.args[0] != "verify"],
                         ["root", "intermediate"])

    def test_root_covers_reserved_but_unstarted_expiry_request_after_a_known_rejection(self):
        self.prepare_root_rotation()
        self.vaults["a"]["attributes"]["exp"] = EXPIRY
        request = worker._request_for(self.state.document["active"])
        self.state.document["request"] = request
        self.root.request.side_effect = worker._VaultResponseError("vault-key-create", status=429)
        with self.assertRaises(AzureRequestError):
            self.issue(self.queue, root_enabled=True)
        self.assertEqual(self.state.document["request"], request)
        self.assertIsNone(self.state.document.get("rootRotation"))
        self.root.request.side_effect = None
        self.assertTrue(self.issue(self.queue, root_enabled=True))
        self.assertIsNone(self.state.document["request"])
        self.assertEqual(self.state.document["rootRotation"]["phase"], "staged")
        self.assertNotEqual(self.state.document["lastRequestId"], request["id"])

    def test_short_old_root_cannot_start_csr_but_enabled_renewal_can_issue_new_chain(self):
        self.prepare_root_rotation()
        self.vaults["a"]["attributes"]["exp"] = EXPIRY
        request = worker._request_for(self.state.document["active"])
        self.queue.read.return_value = Snapshot(request, '"sample"')
        for days in (730, 729, 500):
            self.expiries[self.trust["rootCaData"]] = NOW + timedelta(days=days)
            with self.subTest(days=days), self.assertRaisesRegex(SharedStateError, "730-day"):
                self.issue(self.queue)
            self.assertIsNone(self.state.document["issuance"])
            self.vault.request.assert_not_called()
            self.crypto.assert_not_called()
        self.assertTrue(self.issue(self.queue, root_enabled=True))
        self.assertEqual(self.state.document["rootRotation"]["phase"], "staged")

    def test_exact_full_lifetime_plus_one_second_allows_issuance(self):
        public = self.trust["rootCaData"]
        self.expiries[public] = NOW.replace(microsecond=0) + timedelta(days=730, seconds=1)
        worker._require_issuer_lifetime(public, NOW)
        self.expiries[public] -= timedelta(seconds=1)
        with self.assertRaisesRegex(SharedStateError, "730-day"):
            worker._require_issuer_lifetime(public, NOW)

    def test_inflight_merge_resumes_even_if_the_old_root_can_no_longer_issue(self):
        self.prepare_root_rotation(lose_merge_reply=True)
        self.vaults["a"]["attributes"]["exp"] = EXPIRY
        request = worker._request_for(self.state.document["active"])
        self.queue.read.return_value = Snapshot(request, '"sample"')
        with (patch.object(worker, "_signing_key", return_value={}) as sign,
              patch.object(worker, "_crypto", return_value={"certificate": self.new_cert["cer"]})):
            with self.assertRaisesRegex(SharedStateError, "lost response"):
                self.issue(self.queue, now=NOW - timedelta(seconds=1), root_enabled=True)
            sign.assert_called_once_with(self.root, self.trust)
            self.assertEqual(self.state.document["issuance"]["phase"], "merge-requested")
            self.expiries[self.trust["rootCaData"]] = NOW + timedelta(days=500)
            self.vault.request.reset_mock()
            self.assertTrue(self.issue(self.queue, root_enabled=True))
            self.assertTrue(all(call.args[0] == "GET" for call in self.vault.request.call_args_list))
        self.assertIsNone(self.state.document.get("rootRotation"))
        self.assertEqual(self.state.document["lastRequestId"], request["id"])
        self.root.request.assert_not_called()

    def test_retired_rehearsal_marker_cannot_block_a_new_root_forever(self):
        self.prepare_root_rotation()
        obsolete = worker._request_for(self.state.document["active"], rehearsal={"intervalDays": 3})
        self.queue.read.return_value = Snapshot(obsolete, '"sample"')
        self.assertTrue(self.issue(self.queue, root_enabled=True))
        self.assertEqual(self.state.document["rootRotation"]["phase"], "staged")
        self.assertIsNone(self.state.document["candidateRehearsal"])

    def test_root_unknown_key_create_is_never_replayed_or_recovered_from_latest(self):
        self.prepare_root_rotation()
        self.root.request.side_effect = SharedStateError("lost response")
        with self.assertRaisesRegex(SharedStateError, "lost response"):
            self.issue(self.queue, root_enabled=True)
        self.assertEqual(self.state.document["rootRotation"], {"phase": "creating", "startedAt": NOW.isoformat()})
        with self.assertRaisesRegex(SharedStateError, "unknown"):
            self.issue(self.queue, root_enabled=True)
        self.root.request.assert_called_once()
        self.vault.request.assert_not_called()

    def test_rejected_root_create_can_retry_but_returning_active_key_cannot(self):
        self.prepare_root_rotation()
        self.root.request.side_effect = worker._VaultResponseError("vault-key-create", status=429)
        with self.assertRaises(AzureRequestError):
            self.issue(self.queue, root_enabled=True)
        self.assertIsNone(self.state.document.get("rootRotation"))
        self.root.request.side_effect = None
        self.bundle["key"]["kid"] = self.trust["rootKeyId"]
        with self.assertRaisesRegex(SharedStateError, "fresh root"):
            self.issue(self.queue, root_enabled=True)
        self.assertEqual(self.state.document["rootRotation"]["phase"], "creating")
        self.vault.request.assert_not_called()

    def test_root_resume_after_signing_interruption_reuses_only_the_pinned_key(self):
        self.prepare_root_rotation()
        with (patch.object(worker, "_issue_root", side_effect=SharedStateError("interruption")),
              self.assertRaisesRegex(SharedStateError, "interruption")):
            self.issue(self.queue, root_enabled=True)
        self.assertEqual(self.state.document["rootRotation"]["phase"], "key-created")
        self.root.request.reset_mock()
        with self.assertRaisesRegex(SharedStateError, "disabled"):
            self.issue(self.queue)
        self.root.request.assert_not_called()
        self.assertTrue(self.issue(self.queue, root_enabled=True))
        self.assertEqual([call.args[0] for call in self.root.request.call_args_list], ["GET", "GET"])

    def test_root_resume_after_intermediate_merge_stages_without_recreating_either_key(self):
        self.prepare_root_rotation(lose_merge_reply=True)
        with self.assertRaisesRegex(SharedStateError, "lost response"):
            self.issue(self.queue, root_enabled=True)
        self.assertEqual(self.state.document["rootRotation"]["phase"], "issued")
        self.root.request.reset_mock()
        self.vault.request.reset_mock()
        self.assertTrue(self.issue(self.queue, root_enabled=True))
        self.root.request.assert_not_called()
        self.assertTrue(all(call.args[0] == "GET" for call in self.vault.request.call_args_list))
        self.assertEqual(self.state.document["rootRotation"]["phase"], "staged")

    def observing_root(self):
        self.prepare_root_rotation()
        self.issue(self.queue, root_enabled=True)
        doc = self.state.document
        doc.update(activeRoot=self.next_root, previous=doc["active"], active=doc["candidate"], candidate=None)
        doc["rootRotation"].update(phase="observing", oldRoot=self.old_root,
                                   switchedAt=(NOW + timedelta(minutes=5)).isoformat())
        self.daily = NOW + timedelta(days=1)

    def test_root_daily_check_binds_current_policy_certificate_and_root(self):
        self.observing_root()
        self.assertFalse(self.issue(self.queue, root_enabled=True))
        with (patch.object(worker, "require_live_active_policy") as policy,
              redirect_stdout(StringIO()) as logs):
            self.assertEqual(worker.schedule(self.state, self.queue, self.trust, self.vault,
                                             now=self.daily, root_enabled=True), "root-observing")
        self.assertEqual(policy.call_args.args, ({**self.trust, **self.next_root}, self.state.document["active"]))
        receipt = {"activeSecretId": self.new_cert["sid"], "checkedAt": self.daily.isoformat(),
                   "rootCheck": self.next_root["rootSha256"]}
        self.queue.initialize.assert_called_once_with(receipt)
        lines = [json.loads(line) for line in logs.getvalue().splitlines()]
        self.assertEqual(lines[0]["expiresUnix"], int(self.expiries[self.next_root["rootCaData"]].timestamp()))
        self.assertIs(lines[0]["rootRotationEnabled"], True)
        self.assertEqual(lines[1]["expiresUnix"], self.new_cert["attributes"]["exp"])
        self.assertEqual(lines[2], {"rootRotation": "daily-checked"})
        self.state.document["rootRotation"] = None
        records = Memory(receipt)
        records.initialize = Mock(side_effect=SharedStateConflict())
        self.assertFalse(self.issue(records, root_enabled=True))
        self.new_cert["attributes"]["exp"] = EXPIRY
        with patch.object(worker, "require_live_active_policy"):
            self.assertEqual(worker.schedule(self.state, records, self.trust, self.vault,
                                             now=self.daily, root_enabled=True), "renewal-requested")
        self.assertEqual(records.document["slot"], "a")
        self.assertNotIn("rootCheck", records.document)

    def test_root_daily_check_fails_closed_on_policy_mismatch_unhealthy_chain_or_queued_renewal(self):
        self.observing_root()
        with patch.object(worker, "require_live_active_policy") as policy:
            policy.side_effect = SharedStateError("wrong policy")
            with self.assertRaisesRegex(SharedStateError, "wrong policy"):
                worker.schedule(self.state, self.queue, self.trust, self.vault, now=self.daily, root_enabled=True)
            policy.side_effect = None
            before = self.new_cert["attributes"]["exp"]
            self.new_cert["attributes"]["exp"] = EXPIRY
            with self.assertRaisesRegex(SharedStateError, "not healthy"):
                worker.schedule(self.state, self.queue, self.trust, self.vault, now=self.daily, root_enabled=True)
            self.queue.initialize.assert_not_called()
            self.new_cert["attributes"]["exp"] = before
            queued = worker._request_for(self.state.document["active"])
            requests = Memory(queued)
            requests.initialize = Mock(side_effect=SharedStateConflict())
            with self.assertRaisesRegex(SharedStateError, "queued renewal"):
                worker.schedule(self.state, requests, self.trust, self.vault, now=self.daily, root_enabled=True)
            self.assertEqual(requests.document, queued)


class ErrorDiagnosticsTests(unittest.TestCase):
    def test_worker_logs_known_operation_status_and_error_code_and_keeps_alert_prefix(self):
        detail = AzureRequestError("blob-read", status=403, headers={
            "x-ms-error-code": "AuthorizationFailure", "x-ms-request-id": "private request identifier",
        })
        output = StringIO()
        with (patch.object(worker.sys, "argv", ["worker", "bootstrap"]),
              patch.object(worker, "main", side_effect=detail), redirect_stderr(output)):
            self.assertEqual(worker.run_worker(), 1)
        line = output.getvalue().strip()
        prefix = "Firewall CA execution failed. "
        self.assertTrue(line.startswith(prefix))
        self.assertEqual(json.loads(line.removeprefix(prefix)), {
            "mode": "bootstrap", "operation": "blob-read", "httpStatus": 403,
            "azureErrorCode": "AuthorizationFailure",
        })

    def test_worker_never_logs_arbitrary_exception_messages_or_job_arguments(self):
        output = StringIO()
        with (patch.object(worker.sys, "argv", ["worker", "private argument"]),
              patch.object(worker, "main", side_effect=ValueError("private exception value")), redirect_stderr(output)):
            self.assertEqual(worker.run_worker(), 1)
        self.assertEqual(output.getvalue().strip(),
                         'Firewall CA execution failed. {"mode": "invalid", "operation": "job"}')


class InitialReceiptTests(unittest.TestCase):
    def setUp(self):
        self.trust = {"subscriptionId": "00000000-0000-0000-0000-000000000000",
                      "environmentName": "dev", "productName": "example"}
        self.receipt = (f"/subscriptions/{self.trust['subscriptionId']}/resourceGroups/rg-dev-example-svc"
                        "/providers/Microsoft.Resources/deployments/firewall-ca-initial-reference")
        self.nonce = "a" * 32
        self.token = Mock(return_value="synthetic-bearer")
        self.result = {"trust": {"rootCaData": "synthetic-public-only"}, "active": {"slot": "a"}}

    def test_bootstrap_receipt_is_published_to_exact_arm_resource_without_resource_changes(self):
        response = {"properties": {
            "outputs": {"reference": {"value": {"bootstrapNonce": self.nonce}}},
            "provisioningState": "Succeeded",
        }}
        http = Mock()
        http.request.side_effect = [(200, {}, json.dumps(response).encode("utf-8")), (202, {}, b"")]
        with patch.dict(worker.os.environ, {"EGAKUMI_CA_RECEIPT_ID": self.receipt}):
            worker.publish_bootstrap_receipt(self.trust, self.nonce, self.result, http=http, token=self.token)
        read, write = http.request.call_args_list
        self.assertEqual((read.args[0], write.args[0]), ("GET", "PUT"))
        self.assertEqual(read.args[1], write.args[1])
        template = json.loads(write.kwargs["body"])["properties"]["template"]
        self.assertEqual(template["resources"], [])
        self.assertEqual(template["outputs"]["reference"]["value"], {"bootstrapNonce": self.nonce, **self.result})

    def test_bootstrap_receipt_rejects_different_resource_group_before_http(self):
        http = Mock()
        with patch.dict(worker.os.environ, {"EGAKUMI_CA_RECEIPT_ID": self.receipt.replace("-svc", "-other")}):
            with self.assertRaisesRegex(SharedStateError, "receipt scope"):
                worker.publish_bootstrap_receipt(self.trust, self.nonce, self.result, http=http, token=self.token)
        http.request.assert_not_called()


class CertificateProfileTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7.4+ is required")
    def test_issuer_refuses_to_shorten_a_730_day_intermediate(self):
        script = Path(__file__).with_name("firewall_ca_lifetime.ps1")
        result = subprocess.run(["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script),
                                 "-SyntheticVault", VAULT],
                                capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, "The offline intermediate lifetime check failed")

    def test_root_expiry_utc_and_warning_boundaries(self):
        end = datetime(2032, 1, 1, 1, 2, 3, tzinfo=timezone.utc)
        public = base64.b64encode(b"synthetic-public-root").decode()
        for remaining, status in ((851, "valid"), (850, "near-expiry"), (1, "near-expiry"), (0, "expired")):
            with (self.subTest(remaining=remaining), patch.object(worker.ssl, "SSLContext") as context,
                  redirect_stdout(StringIO()) as logs):
                context.return_value.get_ca_certs.side_effect = [
                    [b"synthetic-public-root"], [{"notAfter": "Jan  1 01:02:03 2032 GMT"}],
                ]
                healthy = worker.check_root_expiry(public, now=end - timedelta(days=remaining))
                self.assertEqual(healthy, status == "valid")
                first, *rest = logs.getvalue().splitlines()
                self.assertEqual(json.loads(first), {
                    "firewallCa": "root", "rootRotationEnabled": False,
                    "expiryStatus": status, "expiresUnix": int(end.timestamp()),
                })
                self.assertEqual(rest, [] if healthy else ["Firewall CA root expires within 850 days."])

    def test_azure_accepted_path_length_profile_and_zero_rejection(self):
        openssl = shutil.which("openssl")
        if not openssl or not shutil.which("pwsh"):
            self.skipTest("OpenSSL and PowerShell 7.4+ are required")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def run(*args):
                subprocess.run([openssl, *args], cwd=root, check=True, capture_output=True)

            run("req", "-x509", "-newkey", "rsa:4096", "-nodes", "-days", "7",
                "-subj", "/CN=Firewall Inspection Root CA", "-keyout", "root.key", "-out", "root.pem",
                "-pkeyopt", "rsa_keygen_pubexp:65537",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:2",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
            modulus = subprocess.check_output([openssl, "x509", "-in", "root.pem", "-noout", "-modulus"],
                                              cwd=root, text=True).strip().split("=", 1)[1]
            root_key = {"modulus": base64.urlsafe_b64encode(bytes.fromhex(modulus)).decode().rstrip("="),
                        "exponent": "AQAB"}
            run("req", "-new", "-newkey", "rsa:4096", "-nodes", "-subj", "/CN=Firewall Inspection CA A",
                "-keyout", "ca.key", "-out", "ca.csr")
            csr_der = subprocess.check_output(
                [openssl, "req", "-in", "ca.csr", "-outform", "DER"], cwd=root,
            )
            encoded_csr = base64.b64encode(csr_der).decode()
            run("x509", "-in", "root.pem", "-outform", "DER", "-out", "root.der")
            pin = base64.b64encode((root / "root.der").read_bytes()).decode()
            with redirect_stdout(StringIO()) as logs:
                self.assertFalse(worker.check_root_expiry(pin))
            details = json.loads(logs.getvalue().splitlines()[0])
            self.assertEqual(details["expiryStatus"], "near-expiry")
            self.assertGreater(details["expiresUnix"], int(NOW.timestamp()))
            for length in (1, 0):
                (root / "extensions.cnf").write_text(
                    f"basicConstraints=critical,CA:TRUE,pathlen:{length}\n"
                    "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n",
                    encoding="ascii",
                )
                run("x509", "-req", "-in", "ca.csr", "-CA", "root.pem", "-CAkey", "root.key",
                    "-set_serial", str(length + 1), "-days", "2", "-extfile", "extensions.cnf",
                    "-outform", "DER", "-out", "ca.der")
                data = {"rootCertificate": pin, "certificate": base64.b64encode((root / "ca.der").read_bytes()).decode(),
                        "minimumRemainingDays": 0, "commonName": "Firewall Inspection CA A",
                        "csr": encoded_csr, "rootKey": root_key}
                if length:
                    worker._crypto("verify", data)
                    with self.assertRaisesRegex(SharedStateError, "profile verification failed"):
                        worker._crypto("verify", {**data, "rootKey": {**root_key, "exponent": "Aw"}})
                    run("req", "-new", "-newkey", "rsa:4096", "-nodes", "-subj", "/CN=Firewall Inspection CA A",
                        "-keyout", "unrelated.key", "-outform", "DER", "-out", "unrelated.der")
                    with self.assertRaisesRegex(SharedStateError, "profile verification failed"):
                        worker._crypto("verify", {**data, "csr": base64.b64encode((root / "unrelated.der").read_bytes()).decode()})
                else:
                    with self.assertRaisesRegex(SharedStateError, "profile verification failed"):
                        worker._crypto("verify", data)
