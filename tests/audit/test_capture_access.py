"""Verify temporary Capture role ownership using only synthetic ARM responses."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
from contextlib import redirect_stdout
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from uuid import UUID

from scripts.deployment.helpers import capture_access
from scripts.deployment.helpers.log_privacy import resource_ids
from scripts.deployment.helpers.paths import LocalPaths
from scripts.deployment.lifecycle import protected_json
from tests.support.configuration_fixtures import fixture


PRINCIPAL = str(UUID(int=1, version=4))
OTHER_PRINCIPAL = str(UUID(int=2, version=4))


class RoleTransport:
    def __init__(self, scope, receipt_path):
        self.scope = scope
        self.receipt_path = receipt_path
        self.request = Mock(side_effect=self._request)
        self.role = None
        self.assignment = None
        self.put_response = None
        self.delete_response = None
        self.put_receipt = None

    def _request(self, method, path, body=None):
        if "/roleDefinitions/" in path:
            identifier = path.split("?")[0]
            if method == "GET":
                return {"statusCode": 200, "body": self.role} if self.role else {"statusCode": 404}
            if method == "PUT":
                self.role = {"id": identifier, **body}
                return {"statusCode": 201, "body": self.role}
        if method == "GET":
            return {"statusCode": 200, "body": deepcopy(self.assignment)} if self.assignment else {"statusCode": 404}
        if method == "PUT":
            self.put_receipt = self.receipt_path.read_bytes()
            assignment_id = path.split("?")[0]
            proposed = {"id": assignment_id, "name": assignment_id.rsplit("/", 1)[1],
                        "properties": {**body["properties"], "scope": self.scope}}
            if self.put_response:
                return self.put_response(proposed)
            self.assignment = proposed
            return {"statusCode": 201, "body": deepcopy(self.assignment)}
        if method == "DELETE":
            if self.delete_response:
                return self.delete_response()
            self.assignment = None
            return {"statusCode": 200}
        raise AssertionError(f"Unexpected mock ARM operation {method}")

    @property
    def methods(self):
        return [call.args[0] for call in self.assignment_calls]

    @property
    def assignment_calls(self):
        return [call for call in self.request.call_args_list if "/roleAssignments/" in call.args[1]]


class CaptureAccessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = fixture()
        self.config["resourceStem"] = "dev-fixture"
        self.config["resourceGroupNames"] = {"monitor": "rg-dev-fixture-monitor"}
        self.scope = resource_ids(self.config)["storage"]
        self.storage = {"collectPlatform": {"id": self.scope}}
        self.workspace = LocalPaths(Path(directory.name), self.config["environmentName"])
        self.receipt = self.workspace.state / capture_access.RECEIPT_FILE
        self.arm = RoleTransport(self.scope, self.receipt)
        self.sleep = Mock()
        self.access = Mock(side_effect=[False, True])
        self.enterContext(redirect_stdout(io.StringIO()))

    def grant(self):
        return capture_access.temporary_capture_access(
            self.config, self.storage, self.arm, principal_id=PRINCIPAL, principal_type="User",
            workspace=self.workspace, save_json=protected_json, check_access=self.access, sleep=self.sleep,
        )

    def recover(self):
        return capture_access.recover_capture_access(
            self.config, self.arm, workspace=self.workspace, save_json=protected_json, sleep=self.sleep,
        )

    def journal(self):
        return json.loads(self.receipt.read_text(encoding="utf-8"))

    def test_existing_permissions_do_not_create_or_remove_a_role(self):
        self.access.side_effect = [True]
        with self.grant() as result:
            self.assertEqual(result, {"grant": "preexisting", "cleanup": "not-required"})
        self.assertEqual(self.arm.methods, [])
        self.assertEqual(self.journal()["grant"], "preexisting")
        self.assertFalse(self.recover())
        self.assertEqual(self.arm.methods, [])

    def test_same_scope_temporary_grant_is_verified_then_removed(self):
        self.access.side_effect = [False, False, True]
        with self.grant() as result:
            self.assertEqual(result["grant"], "temporary")
            self.assertTrue(self.arm.put_receipt)
            self.assertTrue(self.receipt.exists())
        self.assertEqual(result["cleanup"], "removed")
        self.assertEqual(self.arm.methods, ["GET", "PUT", "GET", "GET", "DELETE", "GET"])
        calls = self.arm.assignment_calls
        self.assertEqual(calls[1].args[1], calls[4].args[1])
        self.assertTrue(calls[1].args[1].startswith(self.scope + "/providers/Microsoft.Authorization/roleAssignments/"))
        self.assertEqual(calls[1].kwargs["body"]["properties"]["principalId"], PRINCIPAL)
        self.assertEqual(calls[1].kwargs["body"]["properties"]["roleDefinitionId"], capture_access._role_definition(self.config))
        self.assertEqual(self.arm.role["properties"]["permissions"], [{
            "actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/write"],
            "dataActions": ["Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write"],
            "notActions": [], "notDataActions": [],
        }])
        self.sleep.assert_called_once_with(10)
        journal = self.journal()
        self.assertEqual(journal["phase"], "complete")
        self.assertEqual(journal["scope"], self.scope)
        self.assertEqual(journal["putStatus"], 201)
        self.assertEqual(journal["deleteStatus"], 200)
        self.assertEqual(journal["absenceStatus"], 404)
        self.assertEqual(json.loads(self.arm.put_receipt)["phase"], "pending")

    def test_primary_error_is_preserved_when_cleanup_succeeds(self):
        with self.assertRaises(KeyboardInterrupt):
            with self.grant():
                raise KeyboardInterrupt
        self.assertIsNone(self.arm.assignment)
        self.assertEqual(self.journal()["cleanup"], "removed")

    def test_put_200_with_the_observed_owned_assignment_is_removed(self):
        def accept(proposed):
            self.arm.assignment = proposed
            return {"statusCode": 200, "body": deepcopy(proposed)}

        self.arm.put_response = accept
        with self.grant() as result:
            self.assertEqual(result["grant"], "temporary")
        self.assertEqual(result["cleanup"], "removed")
        self.assertEqual(self.journal()["putStatus"], 200)
        self.assertEqual(self.journal()["absenceStatus"], 404)
        self.assertIsNone(self.arm.assignment)

    def test_put_200_for_a_different_marker_is_never_removed(self):
        def unexpected_assignment(proposed):
            proposed["properties"]["description"] = "Existing assignment"
            self.arm.assignment = proposed
            return {"statusCode": 200, "body": deepcopy(proposed)}

        self.arm.put_response = unexpected_assignment
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "differs"):
            with self.grant():
                self.fail("Capture request must not execute for an unexpected assignment")
        self.assertNotIn("DELETE", self.arm.methods)
        self.assertEqual(self.journal()["phase"], "pending")

    def test_unchanged_effective_permissions_abort_and_remove(self):
        self.access.side_effect = None
        self.access.return_value = False
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "propagated"):
            with self.grant():
                self.fail("Capture request must not execute before the permission becomes effective")
        self.assertEqual(self.sleep.call_count, 60)
        self.assertIsNone(self.arm.assignment)
        self.assertEqual(self.journal()["cleanup"], "removed")

    def test_another_assignment_at_higher_scope_is_not_deleted(self):
        def foreign_role():
            self.arm.assignment["properties"]["scope"] = f"/subscriptions/{self.config['subscriptionId']}"

        with self.assertRaisesRegex(capture_access.CaptureAccessError, "differs"):
            with self.grant():
                foreign_role()
        self.assertNotIn("DELETE", self.arm.methods)
        self.assertEqual(self.journal()["phase"], "pending")

    def test_recovery_verifies_prior_principal_before_removal(self):
        def foreign_role():
            self.arm.assignment["properties"]["principalId"] = OTHER_PRINCIPAL

        with self.assertRaisesRegex(capture_access.CaptureAccessError, "differs"):
            with self.grant():
                foreign_role()
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "differs"):
            self.recover()
        self.assertNotIn("DELETE", self.arm.methods)
        self.assertEqual(self.journal()["phase"], "pending")

    def test_lost_grant_response_is_reconciled_without_replaying_put(self):
        def accept_then_disconnect(proposed):
            self.arm.assignment = proposed
            raise TimeoutError("synthetic lost response")

        self.arm.put_response = accept_then_disconnect
        with self.assertRaises(TimeoutError):
            with self.grant():
                self.fail("Capture request must not run after the grant response was lost")
        self.assertEqual(self.arm.methods.count("PUT"), 1)
        self.assertEqual(self.arm.methods.count("DELETE"), 1)
        self.assertEqual(self.journal()["absenceStatus"], 404)

    def test_uncertain_grant_absence_preserves_receipt_for_later_discovery(self):
        def accept_then_disconnect(proposed):
            self.added_later = proposed
            raise TimeoutError("synthetic lost response")

        self.arm.put_response = accept_then_disconnect
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "protected receipt"):
            with self.grant():
                self.fail("Capture request must not run after the grant response was lost")
        self.assertEqual(self.journal()["phase"], "pending")
        self.assertNotIn("DELETE", self.arm.methods)
        self.arm.assignment = self.added_later
        self.assertTrue(self.recover())
        self.assertEqual(self.journal()["cleanup"], "removed")
        self.assertIsNone(self.arm.assignment)

    def test_lost_delete_response_is_confirmed_by_direct_readback(self):
        def remove_then_disconnect():
            self.arm.assignment = None
            raise TimeoutError("synthetic lost response")

        self.arm.delete_response = remove_then_disconnect
        with self.grant() as result:
            pass
        self.assertEqual(result["cleanup"], "removed")
        self.assertIsNone(self.journal()["deleteStatus"])
        self.assertEqual(self.journal()["absenceStatus"], 404)

    def test_cleanup_failure_leaves_receipt_and_next_run_retries_by_exact_id(self):
        self.arm.delete_response = lambda: {"statusCode": 403}
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "removal"):
            with self.grant():
                pass
        self.assertEqual(self.journal()["phase"], "pending")
        self.assertEqual(self.journal()["deleteStatus"], 403)
        self.assertIsNotNone(self.arm.assignment)
        self.arm.delete_response = None
        self.assertTrue(self.recover())
        self.assertEqual(self.journal()["cleanup"], "removed")
        self.assertIsNone(self.arm.assignment)
        self.assertEqual(self.arm.methods.count("PUT"), 1)
        self.assertEqual(self.arm.methods.count("DELETE"), 2)

    def test_role_conflict_waits_for_preexisting_access_without_deleting_it(self):
        self.arm.put_response = lambda _: {"statusCode": 409, "body": {"error": {"code": "RoleAssignmentExists"}}}
        with self.grant() as result:
            self.assertEqual(result, {"grant": "preexisting", "cleanup": "not-required"})
        self.assertNotIn("DELETE", self.arm.methods)
        self.assertEqual(self.journal()["putStatus"], 409)
        self.assertEqual(self.journal()["phase"], "complete")

    def test_mismatched_storage_is_rejected_before_role_operations(self):
        self.storage["collectPlatform"]["id"] += "other"
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "differs"):
            with self.grant():
                self.fail("Capture request must not execute for a different account")
        self.assertEqual(self.arm.methods, [])


    def test_cloud_recovery_does_not_require_a_local_receipt_or_delete_a_recent_grant(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        name = str(UUID(int=9, version=4))
        collection = self.scope + "/providers/Microsoft.Authorization/roleAssignments"
        assignment_id = collection + "/" + name
        assignment = {"id": assignment_id, "name": name, "properties": {
            "scope": self.scope, "principalId": PRINCIPAL, "principalType": "User",
            "roleDefinitionId": capture_access._role_definition(self.config),
            "description": capture_access.DESCRIPTION + name,
            "createdOn": (now - timedelta(minutes=10)).isoformat(),
        }}
        storage = {"id": self.scope, "tags": {"azd-product": self.config["productName"],
                   "azd-env-name": self.config["environmentName"], "deployment": "bicep", "module": "monitor"}}
        self.arm.assignment = assignment

        def request(method, path):
            endpoint = path.split("?")[0]
            if endpoint == self.scope:
                return {"statusCode": 200, "body": storage}
            if endpoint == collection:
                return {"statusCode": 200, "body": {"value": [assignment]}}
            return self.arm.request(method, path)

        transport = Mock(request=request)
        with self.assertRaisesRegex(capture_access.CaptureAccessError, "recent"):
            capture_access.recover_stale_assignments(self.config, transport, now=now, sleep=self.sleep)
        self.assertEqual(self.arm.methods, [])
        self.assertFalse(self.receipt.exists())

        self.assertEqual(capture_access.recover_stale_assignments(
            self.config, transport, now=now + timedelta(hours=1), sleep=self.sleep), 1)
        self.assertEqual(self.arm.methods, ["GET", "DELETE", "GET"])
        self.assertFalse(self.receipt.exists())
