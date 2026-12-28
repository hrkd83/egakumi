"""Synthetic tests for coordinated state and exact Firewall Policy activation."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from operations import firewall_ca_apply as apply
from operations import firewall_ca_shared as shared


VAULT = "https://" + "kv-fixture-firewall" + ".vault.azure.net"
BLOB_ORIGIN = "https://" + "syntheticfwall" + ".blob.core.windows.net"
BLOB_URL = BLOB_ORIGIN + "/firewall-control/current.json"
OLD = {"slot": "a", "secretId": f"{VAULT}/secrets/{shared.SLOT_NAMES['a']}/{'a' * 32}",
       "certificateSha256": "1" * 64}
NEW = {"slot": "b", "secretId": f"{VAULT}/secrets/{shared.SLOT_NAMES['b']}/{'b' * 32}",
       "certificateSha256": "2" * 64}
TRUST = {"certificateVaultUrl": VAULT, "slotNames": shared.SLOT_NAMES, "auditEnabled": False}
DEV_TRUST = {**TRUST, "capacityProfile": "dev", "environmentName": "dev"}
STG_TRUST = {**TRUST, "capacityProfile": "stg", "environmentName": "stg"}
CLOCK = datetime(2026, 1, 10, tzinfo=timezone.utc)
DEV_REHEARSAL = {"intervalDays": 3}
STG_REHEARSAL = {"intervalDays": 7}


def staged():
    return {**shared.new_state(TRUST), "active": OLD, "candidate": NEW, "request": {"slot": "b"}}


def timestamps(now, days_old, remaining):
    return {"created": int((now - timedelta(days=days_old)).timestamp()),
            "exp": int((now + timedelta(days=remaining)).timestamp())}


class RehearsalTests(unittest.TestCase):
    def test_only_exact_dev_and_stg_ages_are_eligible(self):
        for trust, config, interval in ((DEV_TRUST, DEV_REHEARSAL, 3), (STG_TRUST, STG_REHEARSAL, 7)):
            with self.subTest(interval=interval):
                for age, expected in ((interval - 1, None), (interval, "rehearsal")):
                    self.assertEqual(shared.renewal_reason(
                        staged(), timestamps(CLOCK, age, 600), trust, rehearsal=config, now=CLOCK,
                    ), expected)

    def test_mismatched_prod_and_invalid_policy_fail_before_rehearsal(self):
        for trust, config in (
            ({**DEV_TRUST, "environmentName": "prod"}, DEV_REHEARSAL),
            ({**DEV_TRUST, "capacityProfile": "prod"}, DEV_REHEARSAL),
            (DEV_TRUST, STG_REHEARSAL),
            (DEV_TRUST, {"intervalDays": True}),
            (DEV_TRUST, {**DEV_REHEARSAL, "extra": True}),
        ):
            with self.subTest(trust=trust, config=config):
                with self.assertRaises(shared.SharedStateError):
                    shared.rehearsal_interval(trust, config)

    def test_normal_renewal_remains_available_with_rehearsal_disabled(self):
        self.assertIsNone(shared.renewal_reason(staged(), timestamps(CLOCK, 10, 600), DEV_TRUST,
                                                rehearsal={}, now=CLOCK))
        self.assertEqual(shared.renewal_reason(staged(), {"exp": int((CLOCK + timedelta(days=90)).timestamp())},
                                               DEV_TRUST, rehearsal={}, now=CLOCK), "expiry")

    def test_restore_restarts_cooldown_for_exact_active_slot(self):
        doc = {**staged(), "lastRotation": {"status": "restored", "activeSecretId": OLD["secretId"],
                                          "utc": (CLOCK - timedelta(days=2)).isoformat()}}
        ages = timestamps(CLOCK, 20, 600)
        self.assertIsNone(shared.renewal_reason(doc, ages, DEV_TRUST, rehearsal=DEV_REHEARSAL, now=CLOCK))
        self.assertEqual(shared.renewal_reason(doc, ages, DEV_TRUST, rehearsal=DEV_REHEARSAL,
                                               now=CLOCK + timedelta(days=1)), "rehearsal")
        doc["lastRotation"]["activeSecretId"] = NEW["secretId"]
        with self.assertRaisesRegex(shared.SharedStateError, "exact committed activation"):
            shared.renewal_reason(doc, ages, DEV_TRUST, rehearsal=DEV_REHEARSAL, now=CLOCK)


class BlobStateTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.state = shared.BlobState(BLOB_URL, token=lambda: "synthetic-bearer", transport=self.http)

    def test_only_the_exact_observation_blob_has_the_larger_read_and_write_limit(self):
        @contextmanager
        def response(status, payload=b""):
            yield SimpleNamespace(status=status, headers={"etag": '"fixture"'}, read=BytesIO(payload).read)

        self.assertEqual(shared.MAX_SHARED_BYTES, 128 * 1024)
        self.assertEqual(shared.MAX_OBSERVATION_BYTES, 4 * 1024 * 1024)
        self.assertTrue(issubclass(shared.SharedStateSizeError, shared.SharedStateError))
        paths = {
            "notifications/state.json": shared.MAX_OBSERVATION_BYTES,
            "notifications/State.json": shared.MAX_SHARED_BYTES,
            "notifications/nested/state.json": shared.MAX_SHARED_BYTES,
            "notifications/queue.json": shared.MAX_SHARED_BYTES,
            "notification-outbox/queue.json": shared.MAX_SHARED_BYTES,
            "notification-outbox/state.json": shared.MAX_SHARED_BYTES,
            "firewall-control/current.json": shared.MAX_SHARED_BYTES,
        }
        http = shared.AzureHttp()
        for path, limit in paths.items():
            with self.subTest(path=path), patch.object(http._opener, "open") as send:
                store = shared.BlobState(BLOB_ORIGIN + "/" + path, token=lambda: "synthetic-bearer", transport=http)
                value = "x" * (limit - len(b'{"data":""}'))
                send.return_value = response(201)
                store.initialize({"data": value})
                payload = send.call_args.args[0].data
                self.assertEqual(len(payload), limit)
                with self.assertRaises(shared.SharedStateSizeError):
                    store.initialize({"data": value + "x"})
                send.assert_called_once()

                send.return_value = response(200, payload)
                self.assertEqual(store.read().document["data"], value)
                # A trailing space keeps the JSON valid while exceeding the wire limit by one byte.
                send.return_value = response(200, payload + b" ")
                with self.assertRaises(shared.SharedStateSizeError):
                    store.read()

    def test_blob_read_exposes_only_recognized_azure_error_metadata(self):
        for code, expected in (("AuthorizationPermissionMismatch", "AuthorizationPermissionMismatch"),
                               ("arbitrary-private-data", None)):
            with self.subTest(code=code):
                self.http.request.return_value = 403, {"x-ms-error-code": code}, b"private response"
                with self.assertRaises(shared.AzureRequestError) as result:
                    self.state.read(missing_ok=True)
                self.assertEqual(result.exception.diagnostics(), {
                    "operation": "blob-read", "httpStatus": 403,
                    **({"azureErrorCode": expected} if expected else {}),
                })

    def test_azure_transport_reports_dns_without_raw_exception_details(self):
        http = shared.AzureHttp()
        with patch.object(http._opener, "open", side_effect=URLError(socket.gaierror("private host"))):
            state = shared.BlobState(BLOB_URL, token=lambda: "synthetic-bearer", transport=http)
            with self.assertRaises(shared.AzureRequestError) as result:
                state.read()
        self.assertEqual(result.exception.diagnostics(), {"operation": "blob-read", "transport": "dns"})

    def test_azure_transport_extracts_a_safe_json_error_code_without_returning_the_body(self):
        http = shared.AzureHttp()
        payload = b'{"error":{"code":"Forbidden","message":"private response","innererror":{"code":"ForbiddenByFirewall"}}}'
        response = HTTPError(BLOB_URL, 403, "Forbidden", {"Content-Type": "application/json"}, BytesIO(payload))
        with patch.object(http._opener, "open", side_effect=response):
            code, headers, body = http.request("GET", BLOB_URL, headers={})
        self.assertEqual(code, 403)
        self.assertEqual(headers.get("x-ms-error-code"), "ForbiddenByFirewall")
        self.assertEqual(body, b"")

    def test_bootstrap_uses_create_if_absent_and_conflicts_are_terminal(self):
        self.http.request.side_effect = [(201, {"etag": '"0x1"'}, b""), (412, {}, b"")]
        initial = self.state.initialize(shared.new_state(TRUST))
        self.assertEqual(initial.etag, '"0x1"')
        self.assertIsNone(initial.document["active"])
        self.assertEqual(self.http.request.call_args.kwargs["headers"]["If-None-Match"], "*")
        with self.assertRaises(shared.SharedStateConflict):
            self.state.initialize(shared.new_state(TRUST))
        self.assertEqual(self.http.request.call_count, 2)

    def test_lease_renew_and_replace_require_storage_concurrency_conditions(self):
        def rest(method, url, *, headers, body, limit=shared.MAX_SHARED_BYTES):
            self.assertEqual(limit, shared.MAX_SHARED_BYTES)
            action = headers.get("x-ms-lease-action")
            if action == "acquire":
                self.assertEqual(url, BLOB_URL + "?comp=lease")
                self.assertEqual(headers["x-ms-lease-duration"], "60")
                return 201, {"x-ms-lease-id": headers["x-ms-proposed-lease-id"]}, b""
            if action == "renew":
                return 200, {"x-ms-lease-id": headers["x-ms-lease-id"]}, b""
            if action == "release":
                return 200, {}, b""
            if method == "GET":
                self.assertIn("x-ms-lease-id", headers)
                return 200, {"etag": '"0x1"'}, json.dumps(staged()).encode()
            self.assertEqual(headers["If-Match"], '"0x1"')
            self.assertIn("x-ms-lease-id", headers)
            return 201, {"etag": '"0x2"'}, b""

        self.http.request.side_effect = rest
        with self.state.lease() as lease:
            snapshot = lease.read()
            lease.verify_held()
            self.assertEqual(lease.replace(snapshot, snapshot.document).etag, '"0x2"')
        calls = self.http.request.call_args_list
        self.assertEqual([call.kwargs["headers"].get("x-ms-lease-action") for call in calls],
                         ["acquire", None, "renew", None, "release"])
        self.assertEqual({call.kwargs["headers"]["Authorization"] for call in calls},
                         {"Bearer synthetic-bearer"})

    def test_expired_local_lease_is_never_renewed(self):
        self.http.request.side_effect = lambda method, url, **kw: (
            201, {"x-ms-lease-id": kw["headers"]["x-ms-proposed-lease-id"]}, b"")
        with self.state.lease() as lease:
            lease._deadline = 0
            with self.assertRaisesRegex(shared.SharedStateError, "continuous"):
                lease.verify_held()
        self.http.request.assert_called_once()

    def test_mutable_state_cannot_replace_bootstrap_trust_or_the_active_slot(self):
        with self.assertRaisesRegex(shared.SharedStateError, "bootstrap trust"):
            shared.validate_state({**staged(), "trust": {**TRUST, "auditEnabled": True}}, TRUST)
        with self.assertRaisesRegex(shared.SharedStateError, "separate inactive"):
            shared.validate_state({**staged(), "candidate": {
                **OLD, "secretId": OLD["secretId"][:-1] + "b",
            }}, TRUST)

    def test_read_rejects_duplicate_record_fields(self):
        self.http.request.return_value = 200, {"etag": '"0x1"'}, b'{"active":null,"active":{}}'
        with self.assertRaisesRegex(shared.SharedStateError, "duplicate"):
            self.state.read()


class MemoryState:
    def __init__(self, doc):
        self._doc = copy.deepcopy(doc)
        self.history = []

    def read(self):
        return shared.Snapshot(copy.deepcopy(self._doc), str(len(self.history)))

    @contextmanager
    def lease(self):
        yield self

    def verify_held(self):
        pass

    def replace(self, snapshot, document):
        if snapshot.etag != self.read().etag:
            raise shared.SharedStateConflict("synthetic stale snapshot")
        self._doc = copy.deepcopy(document)
        self.history.append(copy.deepcopy(document))
        return self.read()


class RootTransitionTests(unittest.TestCase):
    def setUp(self):
        import base64
        import hashlib

        def root(label):
            return {"rootCaData": base64.b64encode(label.encode()).decode(),
                    "rootKeyId": VAULT + "/keys/firewall-inspection-root-ca/" + label * 32,
                    "rootSha256": hashlib.sha256(label.encode()).hexdigest()}

        self.previous, self.next = root("a"), root("b")
        self.trust = {**TRUST, "rootVaultUrl": VAULT, **self.previous}
        self.rotation = {"phase": "staged", "startedAt": CLOCK.isoformat(), "nextRoot": self.next,
                         "keyId": self.next["rootKeyId"]}
        self.doc = {**staged(), "trust": self.trust, "rootRotation": self.rotation, "request": None}
        self.state = MemoryState(self.doc)
        self.requests = Mock()
        self.requests.read.return_value = None
        self.old, self.new = Mock(trust=self.trust), Mock(trust={**self.trust, **self.next})
        self.old.ssl_context.return_value.get_ca_certs.return_value = [
            {"notAfter": (CLOCK + timedelta(days=910)).strftime("%b %d %H:%M:%S %Y GMT")}]
        self.clock = CLOCK
        self.gateway = {
            "etag": "fixture", "identity": {"type": "UserAssigned", "userAssignedIdentities": {"test": {}}},
            "properties": {"provisioningState": "Succeeded", "sslCertificates": [
                {"properties": {"keyVaultSecretId": "fixture", "publicCertData": "public"}}],
                "firewallPolicy": {"id": "waf"}, "rewriteRuleSets": [{"name": "retain"}],
                "trustedRootCertificates": [{"name": apply.CERTIFICATE_NAME,
                                              "properties": {"data": self.previous["rootCaData"]}}],
                "backendHttpSettingsCollection": [{"properties": {}} for _ in range(2)]}}
        self.policy = {"properties": {"provisioningState": "Succeeded",
                                      "transportSecurity": {"certificateAuthority": {
                                          "name": shared.SLOT_NAMES["a"], "keyVaultSecretId": OLD["secretId"]}}},
                       "identity": self.gateway["identity"], "etag": "before"}
        self.old.appgw = self.new.appgw = "/synthetic/gateway"
        self.old.ids = self.new.ids = ("/synthetic/policy", "/synthetic/firewall")
        self.old._arm.side_effect = self.new._arm.side_effect = self.write_gateway
        self.check = Mock()
        self.targets = {("pool", "setting"): {"backend.example.com"}}
        for symbol, fn in {
            "_utc_now": lambda: self.clock,
            "_ApplyContext": lambda trust, *_: self.new if trust["rootKeyId"] == self.next["rootKeyId"] else self.old,
            "_owned_gateway": lambda *_: copy.deepcopy(self.gateway),
            "_backend_targets": lambda *_: self.targets,
            "_policy": lambda *_: copy.deepcopy(self.policy),
            "_write": self.write_policy,
            "_wait_live": self.check,
            "_healthy_backends": lambda *_: True,
            "_read_slot": self.read_slot,
        }.items():
            replacement = patch.object(apply, symbol, side_effect=fn)
            replacement.start()
            self.addCleanup(replacement.stop)

    def write_gateway(self, method, url, data, *, if_match):
        self.assertEqual(if_match, self.gateway["etag"])
        self.assertEqual(method, "PUT")
        self.assertEqual(data["properties"]["firewallPolicy"], {"id": "waf"})
        self.assertEqual(data["properties"]["rewriteRuleSets"], [{"name": "retain"}])
        roots = data["properties"]["trustedRootCertificates"]
        for setting in data["properties"]["backendHttpSettingsCollection"]:
            self.assertEqual(len(setting["properties"]["trustedRootCertificates"]), len(roots))
        self.gateway = copy.deepcopy(data)
        for root in self.gateway["properties"]["trustedRootCertificates"]:
            root["properties"]["backendHttpSettings"] = [{"id": "fixture"}]
            root["properties"]["provisioningState"] = "Succeeded"
        self.gateway.update(etag="updated")
        self.gateway["properties"]["provisioningState"] = "Succeeded"
        return {"statusCode": 202}

    def write_policy(self, ctx, identifier, data):
        self.policy = {**copy.deepcopy(data), "etag": "changed"}
        self.policy["properties"]["provisioningState"] = "Succeeded"

    def read_slot(self, ctx, entry, **kwargs):
        self.assertIs(ctx, self.old if entry == OLD else self.new)
        return entry["slot"].encode(), {}

    def step(self, enabled=True):
        outcome = apply.apply_candidate(self.state, self.trust, token=Mock(), verify_peer=Mock(),
                                        root_enabled=enabled, requests=self.requests, verify_root=Mock())
        shared.validate_state(self.state.read().document, self.trust)
        return outcome["status"]

    def switch(self):
        self.assertEqual(self.step(), "root-installing")
        self.assertEqual(self.step(), "root-trusted")
        self.assertEqual(self.step(), "root-observing")
        self.assertEqual(len(self.gateway["properties"]["trustedRootCertificates"]), 2)
        self.assertEqual(self.state.read().document["activeRoot"], self.next)
        self.assertIs(self.check.call_args.args[0], self.new)

    def test_requires_overlap_daily_proof_matching_both_versions_and_final_live_probe(self):
        self.switch()
        receipt = {"rootCheck": self.next["rootSha256"], "activeSecretId": NEW["secretId"],
                   "checkedAt": (CLOCK + timedelta(hours=20)).isoformat()}
        self.requests.read.return_value = shared.Snapshot(receipt, "fixture")
        self.clock += timedelta(hours=23)
        self.assertEqual(self.step(), "root-observing")
        self.clock += timedelta(hours=1)
        for field, invalid in (("rootCheck", "x"), ("activeSecretId", OLD["secretId"]),
                               ("checkedAt", CLOCK.isoformat()), ("checkedAt", (self.clock + timedelta(1)).isoformat())):
            self.requests.read.return_value = shared.Snapshot({**receipt, field: invalid}, "other")
            self.assertEqual(self.step(), "root-observing")
        self.requests.read.return_value = shared.Snapshot(receipt, "fixture")
        self.check.side_effect = apply.ApplyError("Portal unavailable")
        with self.assertRaises(apply.ApplyError):
            self.step()
        self.new._arm.assert_not_called()
        self.check.side_effect = None
        self.assertEqual(self.step(), "root-retiring")
        self.assertEqual(self.step(), "root-completed")
        self.assertEqual(self.step(), "idle")
        doc = self.state.read().document
        self.assertEqual(doc["trust"], self.trust)
        self.assertEqual(shared.effective_trust(doc, self.trust)["rootKeyId"], self.next["rootKeyId"])
        self.assertEqual(doc["previous"], OLD)
        self.assertEqual(doc["lastRotation"]["status"], "rotated")
        self.assertEqual(apply._gateway_body(self.gateway)["properties"]["trustedRootCertificates"],
                         [{"name": apply.CERTIFICATE_NAME, "properties": {"data": self.next["rootCaData"]}}])

    def test_no_replay_after_unknown_gateway_result_or_unrelated_change(self):
        self.old._arm.side_effect = OSError()
        with self.assertRaises(apply.ApplyError):
            self.step()
        with self.assertRaisesRegex(apply.ApplyError, "uncertain"):
            self.step()
        self.old._arm.assert_called_once()
        self.write_gateway(*self.old._arm.call_args.args, **self.old._arm.call_args.kwargs)
        self.gateway["properties"]["firewallPolicy"]["id"] = "different"
        with self.assertRaisesRegex(apply.ApplyError, "uncertain"):
            self.step()
        self.old._arm.assert_called_once()

    def test_failed_switch_restores_old_pin_and_only_removes_new_trust(self):
        self.step()
        self.step()
        def verify(ctx, *args, **kwargs):
            if ctx is self.new:
                raise apply.ApplyError("new chain not visible")
        self.check.side_effect = verify
        self.assertEqual(self.step(), "restored")
        self.assertEqual(self.step(), "root-rollback")
        self.assertEqual(self.step(), "root-restored")
        self.assertEqual(self.state.read().document["active"], OLD)
        self.assertEqual(apply._pin(self.policy), OLD["secretId"])
        self.assertEqual(self.gateway["properties"]["trustedRootCertificates"][0]["properties"]["data"],
                         self.previous["rootCaData"])

    def test_reject_early_rotation_disabled_flag_and_changed_key(self):
        with self.assertRaises(apply.ApplyError):
            self.step(enabled=False)
        self.clock -= timedelta(1)
        with self.assertRaises(apply.ApplyError):
            self.step()
        for updates in ({"phase": "unknown"}, {"keyId": self.previous["rootKeyId"]}, {"startedAt": "bad"}):
            with self.assertRaises(shared.SharedStateError):
                shared.validate_state({**self.doc, "rootRotation": {**self.rotation, **updates}}, self.trust)
        self.old._arm.assert_not_called()


class BackendHealthTests(unittest.TestCase):
    def setUp(self):
        self.subscription = "00000000-0000-0000-0000-000000000000"
        self.ctx = apply._ApplyContext.__new__(apply._ApplyContext)
        self.ctx.trust = {"subscriptionId": self.subscription, "location": "fixture-region"}
        self.ctx.appgw = "/synthetic/appgw"
        self.ctx.http = Mock()
        self.ctx.token = Mock(return_value="fixture-token")
        self.location = (
            f"{apply.ARM_ORIGIN}/subscriptions/{self.subscription}/providers/Microsoft.Network"
            "/locations/fixture-region/operationResults/sample"
        )

    def test_polls_original_location_after_pending_bodies(self):
        url = f"{self.location}?statusToken=first%2bsecond&api-version=2025-01-01&additional="
        report = {"backendAddressPools": []}
        self.ctx.http.request.side_effect = [
            (202, {"location": url}, b'"Accepted"'),
            (202, {}, b"false"),
            (200, {}, json.dumps(report).encode()),
        ]
        with patch.object(apply.time, "sleep"):
            self.assertEqual(self.ctx.backend_health(), report)
        self.assertEqual([record.args for record in self.ctx.http.request.call_args_list], [
            ("POST", f"{apply.ARM_ORIGIN}{self.ctx.appgw}/backendhealth?api-version={apply.NETWORK_API}"),
            ("GET", url),
            ("GET", url),
        ])

    def test_refuses_locations_outside_the_operation_scope(self):
        url = f"{self.location}?api-version=2025-01-01"
        invalid = (
            url.replace(apply.ARM_ORIGIN, "https://example.com"),
            url.replace("://", "://@", 1),
            url.replace(self.subscription, "11111111-1111-1111-1111-111111111111"),
            url.replace("fixture-region", "different-region"),
            url.replace("operationResults", "operations"),
            url + "#fragment",
            url + "&API-version=2025-01-01",
            self.location + "?statusToken=fixture",
            self.location + "?api-version=fixture",
        )
        for location in invalid:
            with self.subTest(location=location):
                with self.assertRaisesRegex(apply.ApplyError, "unsupported polling location"):
                    self.ctx._poll_url(location)

    def test_final_response_requires_a_health_object(self):
        self.ctx.http.request.return_value = (200, {}, b'"Accepted"')
        with self.assertRaisesRegex(apply.ApplyError, "expected metadata"):
            self.ctx.backend_health()


class FirewallCaApplyTests(unittest.TestCase):
    def setUp(self):
        self.state = MemoryState(staged())
        self.ctx = Mock(ids=("/synthetic/policy", "/synthetic/firewall"), appgw="/synthetic/appgw", trust=TRUST)
        self.targets = {("synthetic-pool", "synthetic-http-setting"): {"backend.example.com"}}
        self.live = {
            "etag": "etag-a", "location": "japaneast", "tags": {"keep": "value"},
            "identity": {"type": "UserAssigned", "userAssignedIdentities": {"/synthetic/identity": {}}},
            "properties": {"provisioningState": "Succeeded", "dnsSettings": {"enableProxy": True},
                           "transportSecurity": {"certificateAuthority": {
                               "name": shared.SLOT_NAMES["a"], "keyVaultSecretId": OLD["secretId"],
                           }},
                           "ruleCollectionGroups": [{"id": "/synthetic/rules"}]},
        }
        self.writes = []
        self.expiry = datetime.now(timezone.utc)
        self.verified = []

    def _write_policy(self, ctx, identifier, wanted):
        self.assertIs(ctx, self.ctx)
        self.assertEqual(identifier, self.ctx.ids[0])
        self.assertIn(self.state.read().document["pending"]["phase"], {"apply-requested", "restore-requested"})
        self.writes.append(wanted)
        self.assertEqual(wanted["properties"]["dnsSettings"], {"enableProxy": True})
        self.assertEqual(wanted["properties"]["transportSecurity"]["certificateAuthority"]["name"],
                         apply._pin(wanted).split("/")[-2])
        self.live["properties"]["transportSecurity"] = wanted["properties"]["transportSecurity"]
        self.live["etag"] = f"etag-{len(self.writes)}"

    def _verify(self, ctx, lease, targets, selected, excluded, peer, *, propagation=False):
        self.assertEqual(targets, self.targets)
        self.verified.append((selected, excluded, propagation))

    def _run(self, *, write=None, verify=None, appgw=True, healthy=True, old_days=90,
             age=15, rehearsal=None, trust=TRUST, backend_read=None):
        with (patch.object(apply, "_ApplyContext", return_value=self.ctx),
              patch.object(apply, "_backend_targets", return_value=self.targets if appgw else None,
                           side_effect=backend_read),
              patch.object(apply, "_policy", side_effect=lambda *_: copy.deepcopy(self.live)),
              patch.object(apply, "_write", side_effect=write or self._write_policy),
              patch.object(apply, "_healthy_backends", return_value=healthy),
              patch.object(apply, "_read_slot", side_effect=lambda _, entry, **kw: (
                  (b"old", timestamps(self.expiry, age, old_days)) if entry == OLD else
                  (b"new", timestamps(self.expiry, 1, 500)))),
              patch.object(apply, "_wait_live", side_effect=verify or self._verify)):
            return apply.apply_candidate(self.state, trust, token=Mock(), verify_peer=Mock(), rehearsal=rehearsal)

    def _dev_candidate(self):
        self.expiry = CLOCK
        self.ctx.trust = DEV_TRUST
        self.state = MemoryState({**staged(), "trust": DEV_TRUST, "candidateRehearsal": DEV_REHEARSAL,
                                  "slots": {"a": OLD, "b": NEW}})

    def test_switch_requires_live_old_then_exact_new_and_preserves_audit_history(self):
        self.assertEqual(self._run(), {"status": "rotated"})
        self.assertEqual(self.verified, [(b"old", b"new", False), (b"new", b"old", True)])
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"]])
        doc = self.state.read().document
        self.assertEqual(doc["active"], NEW)
        self.assertEqual(doc["previous"], OLD)
        self.assertIsNone(doc["candidate"])
        self.assertIsNone(doc["pending"])

    def test_apply_final_read_failure_keeps_candidate_available_for_retry(self):
        with self.assertRaisesRegex(shared.SharedStateError, "backend read failed"):
            self._run(backend_read=[self.targets, shared.SharedStateError("synthetic backend read failed")])
        self.assertIsNone(self.state.read().document["pending"])
        self.assertEqual(self.writes, [])
        self.assertEqual(self._run(), {"status": "rotated"})
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"]])

    def test_explicit_apply_rejection_can_retry(self):
        write = apply._write
        self.ctx.request.return_value = {"statusCode": 429}
        with self.assertRaisesRegex(apply.ApplyError, "rejected"):
            self._run(write=write)
        self.ctx.request.assert_called_once()
        self.assertIsNone(self.state.read().document["pending"])
        self.assertEqual(self._run(), {"status": "rotated"})
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"]])

    def test_arm_authorization_failure_occurs_before_http_send(self):
        context = SimpleNamespace(
            token=Mock(side_effect=shared.SharedStateError("synthetic credential failure")), http=Mock(),
        )
        with self.assertRaisesRegex(apply._PolicyWriteNotAccepted, "could not acquire authorization"):
            apply._ApplyContext._arm(context, "PUT", "https://management.azure.com/example", {})
        context.http.request.assert_not_called()

    def test_accepted_request_with_lost_response_resumes_without_another_put(self):
        def lost_response(*args):
            self._write_policy(*args)
            raise shared.SharedStateError("synthetic response lost")

        with self.assertRaisesRegex(shared.SharedStateError, "response lost"):
            self._run(write=lost_response)
        self.assertEqual(self.state.read().document["pending"]["phase"], "apply-requested")
        self.assertEqual(self._run(), {"status": "rotated"})
        self.assertEqual(len(self.writes), 1)

    def test_accepted_rehearsal_continues_after_mode_removal_without_another_put(self):
        self._dev_candidate()

        def lost_response(*args):
            self._write_policy(*args)
            raise shared.SharedStateError("synthetic rehearsal response lost")

        with patch.object(apply, "_utc_now", return_value=CLOCK):
            with self.assertRaises(shared.SharedStateError):
                self._run(write=lost_response, old_days=600, trust=DEV_TRUST, rehearsal=DEV_REHEARSAL)
        self.assertEqual(self.state.read().document["pending"]["phase"], "apply-requested")
        with patch.object(apply, "_utc_now", return_value=CLOCK):
            self.assertEqual(self._run(old_days=600, trust=DEV_TRUST), {"status": "rotated"})
        self.assertEqual(len(self.writes), 1)

    def test_disabled_rehearsal_retires_only_unapplied_candidate_and_preserves_slot(self):
        self._dev_candidate()
        with patch.object(apply, "_utc_now", return_value=CLOCK):
            self.assertEqual(self._run(old_days=600, trust=DEV_TRUST), {"status": "rehearsal-inactive"})
        doc = self.state.read().document
        self.assertEqual(doc["slots"], {"a": OLD, "b": NEW})
        self.assertEqual(doc["active"], OLD)
        self.assertIsNone(doc["candidate"])
        self.assertIsNone(doc["candidateRehearsal"])
        self.assertEqual(self.writes, [])

    def test_ordinary_unmarked_candidate_cannot_apply_early_in_dev(self):
        self._dev_candidate()
        current = self.state.read()
        self.state.replace(current, {**current.document, "candidateRehearsal": None})
        with patch.object(apply, "_utc_now", return_value=CLOCK):
            self.assertEqual(self._run(old_days=600, trust=DEV_TRUST, rehearsal=DEV_REHEARSAL),
                             {"status": "renewal-not-due"})
        self.assertEqual(self.writes, [])

    def test_unproven_new_chain_restores_and_requires_live_old_again(self):
        def verify(*args, **kw):
            self._verify(*args, **kw)
            if args[3] == b"new":
                raise apply.ApplyError("synthetic missing candidate issuer proof")

        self.assertEqual(self._run(verify=verify), {"status": "restored"})
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"], OLD["secretId"]])
        self.assertEqual(self.verified, [(b"old", b"new", False), (b"new", b"old", True), (b"old", b"new", True)])
        self.assertEqual(self.state.read().document["active"], OLD)
        self.assertEqual(self.state.read().document["lastRotation"]["activeSecretId"], OLD["secretId"])

    def test_restore_lease_verification_failure_leaves_observed_candidate_for_retry(self):
        def verify(*args, **kw):
            if args[3] == b"new":
                raise apply.ApplyError("synthetic missing candidate issuer proof")

        def renew():
            pending = self.state.read().document["pending"]
            if pending and pending["phase"] in {"candidate-observed", "restore-requested"}:
                raise shared.SharedStateError("synthetic lease renewal failed")

        with patch.object(self.state, "verify_held", side_effect=renew):
            with self.assertRaisesRegex(shared.SharedStateError, "lease renewal failed"):
                self._run(verify=verify)
        self.assertEqual(self.state.read().document["pending"]["phase"], "candidate-observed")
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"]])
        self.assertEqual(self._run(verify=verify), {"status": "restored"})
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"], OLD["secretId"]])

    def test_explicit_restore_rejection_can_retry(self):
        def verify(*args, **kw):
            if args[3] == b"new":
                raise apply.ApplyError("synthetic missing candidate issuer proof")

        write = apply._write
        self.ctx.request.return_value = {"statusCode": 429}

        def apply_then_reject_restore(ctx, identifier, wanted):
            writer = write if apply._pin(wanted) == OLD["secretId"] else self._write_policy
            writer(ctx, identifier, wanted)

        with self.assertRaisesRegex(apply.ApplyError, "rejected"):
            self._run(write=apply_then_reject_restore, verify=verify)
        self.ctx.request.assert_called_once()
        self.assertEqual(self.state.read().document["pending"]["phase"], "candidate-observed")
        self.assertEqual(self._run(verify=verify), {"status": "restored"})
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"], OLD["secretId"]])

    def test_accepted_restore_with_lost_response_resumes_without_another_put(self):
        def verify(*args, **kw):
            if args[3] == b"new":
                raise apply.ApplyError("synthetic missing candidate issuer proof")

        def lost_restore_response(ctx, identifier, wanted):
            self._write_policy(ctx, identifier, wanted)
            if apply._pin(wanted) == OLD["secretId"]:
                raise shared.SharedStateError("synthetic restore response lost")

        with self.assertRaisesRegex(shared.SharedStateError, "restore response lost"):
            self._run(write=lost_restore_response, verify=verify)
        self.assertEqual(self.state.read().document["pending"]["phase"], "restore-requested")
        self.assertEqual(self._run(verify=verify), {"status": "restored"})
        self.assertEqual([apply._pin(body) for body in self.writes], [NEW["secretId"], OLD["secretId"]])

    def test_rollback_stops_if_someone_else_changed_candidate_policy(self):
        def drift(*args, **kw):
            if args[3] == b"new":
                self.live["etag"] = "changed"
                raise apply.ApplyError("synthetic missing candidate issuer proof")

        with self.assertRaisesRegex(apply.ApplyError, "unexpected deployment"):
            self._run(verify=drift)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.state.read().document["pending"]["phase"], "candidate-observed")

    def test_unready_or_not_due_is_read_only(self):
        self.assertEqual(self._run(appgw=False), {"status": "waiting-for-provision"})
        self.assertEqual(self._run(healthy=False), {"status": "waiting-for-provision"})
        self.assertEqual(self._run(old_days=300), {"status": "renewal-not-due"})
        self.assertEqual(self.writes, [])
        self.assertEqual(self.state.history, [])

    def test_no_proof_route_cannot_activate(self):
        with patch.object(apply, "_ApplyContext", return_value=self.ctx):
            self.assertEqual(apply.apply_candidate(self.state, TRUST, token=Mock()),
                             {"status": "waiting-for-inspected-probe"})
        self.assertEqual(self.state.history, [])

    def test_probe_requires_known_health_path_and_ip_within_selected_subnet(self):
        target = {
            "url": "https://backend.example.com/__egakumi_audit_health",
            "ip": "192.0.2.42",
            "subnetPrefix": "192.0.2.0/26",
            "expectedBody": "",
        }
        self.assertEqual(apply._probe_address(target, True),
                         ("backend.example.com", "192.0.2.42", "/__egakumi_audit_health", b""))
        for changes in (
            {"ip": "192.0.2.66"},
            {"subnetPrefix": None},
            {"subnetPrefix": "192.0.2.42/26"},
            {"url": "https://backend.example.com/other"},
            {"ip": "127.0.0.1", "subnetPrefix": "127.0.0.0/24"},
        ):
            with self.subTest(changes=changes), self.assertRaises(apply.ApplyError):
                apply._probe_address({**target, **changes}, True)

    def test_exact_version_does_not_accept_a_different_latest_alias(self):
        ctx = SimpleNamespace(trust=TRUST, read_certificate=Mock(side_effect=[
            {"id": NEW["secretId"].replace("/secrets/", "/certificates/"), "sid": NEW["secretId"], "cer": "YQ"},
            {"sid": NEW["secretId"][:-1] + "c"},
        ]))
        with self.assertRaisesRegex(apply.ApplyError, "alias differs"):
            apply._read_slot(ctx, NEW)
