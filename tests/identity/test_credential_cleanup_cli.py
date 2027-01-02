"""Exercise postdown reporting with synthetic inputs in an isolated lifecycle root."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import stat
import unittest
from unittest import mock
from uuid import UUID

from deployment import lifecycle
from deployment.helpers import cleanup, ingress
from deployment.helpers.credential_provider_federation import PROVIDER_API
from tests.support.cleanup_fixtures import CredentialTransport, FakeTransport, ModelTransport
from tests.support.configuration_fixtures import connection_fixture, public_fixture
from tests.support.lifecycle_fixtures import LifecycleFixture, ScriptedTransport


class CredentialCleanupCliTests(LifecycleFixture, unittest.TestCase):
    """Run the real hook and cleanup against bounded, read-only fake ARM replies."""

    def partial_public_parameters(self):
        parameters, options = public_fixture()
        parameters["environmentName"] = self.config["environmentName"]
        parameters["gateway"]["authentication"].pop("entra")
        return parameters, options

    def write_public_parameters(self, parameters, options):
        lifecycle.protected_json(self.paths.params, parameters)
        lifecycle.protected_json(self.paths.params.parent / "options.json", options)

    def test_partial_credential_registration_allows_clear_and_teardown(self):
        parameters, options = self.partial_public_parameters()
        parameters.pop("credentialProviders")
        self.write_public_parameters(parameters, options)
        self.config = lifecycle.load_configuration(self.paths.params, foundation_only=True)
        state_path = self.paths.state / "latest.json"
        lifecycle.protected_json(state_path, lifecycle.state_from_outputs(self.config, self.outputs()))
        lifecycle.protected_json(self.paths.parameters, {"fixture": "SYNTHETIC_PRIVATE_INPUT"})
        transport = FakeTransport()

        with mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(lifecycle.main(["validate", "--config", str(self.paths.params)]), 1)
            self.assertEqual(lifecycle.main(["clear-inputs", "--config", str(self.paths.params)]), 0)
            self.assertFalse(self.paths.parameters.exists())
            self.assertEqual(lifecycle.main(["predown", "--config", str(self.paths.params)]), 0)
            self.assertTrue(self.paths.parameters.exists())
            self.assertEqual(lifecycle.main(["postdown", "--config", str(self.paths.params)]), 0)

        pre = json.loads((self.paths.state / "cleanup-predown.json").read_text())
        post = json.loads((self.paths.state / "cleanup-postdown.json").read_text())
        self.assertEqual(pre["result"]["status"], "ready-for-azd-down")
        self.assertEqual(post["result"]["status"], "complete")
        self.assertFalse(self.paths.parameters.exists())
        self.assertEqual(json.loads(self.paths.params.read_text()), parameters)
        self.assertTrue(state_path.exists())
        self.assertTrue(transport.calls)
        self.assertFalse(transport.mutations())

    def test_teardown_retains_only_registered_graph_and_additional_provider_targets(self):
        parameters, options = self.partial_public_parameters()
        options["credentialProviders"]["additional"] = [
            {"name": name, "displayName": name, "resourceUri": "https://service.example.com"}
            for name in ("registered-extra", "unregistered-extra")
        ]
        parameters["credentialProviders"]["additional"] = [
            {"name": "registered-extra", "clientId": str(UUID(int=218, version=4))},
        ]
        self.write_public_parameters(parameters, options)

        self.config = lifecycle.load_configuration(self.paths.params, teardown=True)
        state = lifecycle.state_from_outputs(self.config, self.outputs())
        apim_id = state["serviceResourceIds"]["apim"]
        prefix = apim_id + "/authorizationProviders/"
        targets = [prefix + "graph-delegated-" + suffix for suffix in "abcdefghijkl"] + [prefix + "registered-extra"]
        transport = CredentialTransport(ModelTransport({"id": "unused-synthetic-model-account"}, []))
        transport.resources[apim_id] = {"id": apim_id, "name": apim_id.rsplit("/", 1)[-1],
            "type": "Microsoft.ApiManagement/service", "location": self.config["location"],
            "tags": {"azd-product": self.config["productName"], "azd-env-name": self.config["environmentName"]}}
        deployed = [targets[0], targets[-1]]
        for provider_id in deployed:
            transport.resources[provider_id] = {"id": provider_id, "name": provider_id.rsplit("/", 1)[-1],
                "type": "Microsoft.ApiManagement/service/authorizationProviders"}
            transport.provider_headers[provider_id] = {"ETag": '"synthetic-version"'}

        result = cleanup.pre_down(self.paths.params, state, transport,
                                  max_checks=2, wait_seconds=0, apim_max_checks=2, apim_wait_seconds=0)
        self.assertCountEqual([row["resourceId"] for row in result["apiManagement"]["credentialProviders"]], targets)
        self.assertEqual([row["id"] for row in transport.mutations()], [*deployed, apim_id])
        self.assertTrue(all(row["path"].endswith("?api-version=" + PROVIDER_API)
                            for row in transport.mutations()[:-1]))

    def prepare_postdown(self, *, credential_manager):
        if credential_manager:
            providers = copy.deepcopy(connection_fixture()["credentialProviders"])
            self.config["credentialProviders"] = providers
        self.state = lifecycle.state_from_outputs(self.config, self.outputs())
        lifecycle.protected_json(self.paths.state / "latest.json", self.state)
        lifecycle.protected_json(self.paths.params, {"fixture": "synthetic-config"})
        lifecycle.protected_json(self.paths.parameters, {"fixture": "SYNTHETIC_PRIVATE_INPUT"})
        self.generated_credentials = [
            ingress.secret_path(self.config, self.root, purpose)
            for purpose in ("l7-ingress", "realtime-ticket")
        ]
        for path in self.generated_credentials:
            lifecycle.protected_json(path, {"value": "SYNTHETIC_PRIVATE_INPUT"})
        # Five owned RGs, all recorded service tombstones, and both inspection CA vaults are absent.
        expected_reads = 5 + len(self.state["serviceResourceIds"]) + 2
        return ScriptedTransport([{"statusCode": 404, "body": None, "headers": {}} for _ in range(expected_reads)])

    def run_successful_postdown(self, *, credential_manager):
        transport = self.prepare_postdown(credential_manager=credential_manager)
        expected_reads = len(transport.responses)
        receipt_path = self.paths.state / "cleanup-postdown.json"
        stdout = io.StringIO()
        warning_observed = []
        case = self

        class CheckedStderr(io.StringIO):
            def write(self, value):
                if "Credential Manager:" in value:
                    # The user must get both the durable receipt and local cleanup,
                    # even when the final result carries an unresolved CM warning.
                    case.assertTrue(receipt_path.is_file())
                    case.assertFalse(case.paths.parameters.exists())
                    case.assertTrue(all(not path.exists() for path in case.generated_credentials))
                    warning_observed.append(True)
                return super().write(value)

        stderr = CheckedStderr()
        with mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
             mock.patch.object(cleanup, "load_configuration", return_value=self.config), \
             mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(cleanup, "post_down", wraps=cleanup.post_down) as operation, \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = lifecycle.main(["postdown", "--config", str(self.paths.params)])

        self.assertEqual(exit_code, 0, stderr.getvalue())
        operation.assert_called_once_with(self.paths.params, self.state, transport)
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(json.loads(stdout.getvalue()), receipt)
        self.assertEqual(receipt["subscriptionId"], self.config["subscriptionId"])
        self.assertEqual(receipt["resourceStem"], self.config["resourceStem"])
        self.assertIn("observedAtUtc", receipt)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(receipt_path.stat().st_mode), 0o600)
        self.assertFalse(self.paths.parameters.exists())
        self.assertTrue(all(not path.exists() for path in self.generated_credentials))
        self.assertEqual(len(transport.calls), expected_reads)
        self.assertEqual(len(receipt["result"]["resourceGroups"]), 5)
        stem = self.config["resourceStem"]
        for name in (cleanup.root_ca_vault_name(stem), cleanup.intermediate_ca_vault_name(stem)):
            self.assertEqual(sum(f"/deletedVaults/{name}?" in call["path"] for call in transport.calls), 1)
        services = {item["kind"]: item for item in receipt["result"]["softDeletedServices"]}
        self.assertEqual(services.keys(), self.state["serviceResourceIds"].keys())
        for kind, name in (("certificateVault", f"kv-{stem}-tls"), ("apimVault", f"kv-{stem}-api")):
            with self.subTest(kind=kind):
                self.assertTrue(services[kind]["resourceId"].endswith(f"/deletedVaults/{name}"))
                self.assertEqual(services[kind]["status"], "absent")
        self.assertFalse(transport.responses)
        self.assertTrue(all(call["method"] == "GET" for call in transport.calls))
        self.assertFalse(transport.mutations())
        self.arm_environment.assert_not_called()
        self.assertNotIn("SYNTHETIC_PRIVATE_INPUT", stdout.getvalue() + stderr.getvalue())
        return receipt["result"], stderr.getvalue(), warning_observed

    def test_postdown_saves_qualified_cm_receipt_cleans_inputs_then_warns(self):
        result, stderr, warnings = self.run_successful_postdown(credential_manager=True)
        self.assertEqual(result["status"], "resources-absent-with-unverified-credential-manager-release")
        self.assertEqual(result["resourceCleanupStatus"], "complete")
        self.assertEqual(result["credentialManager"]["status"], "unverified")
        self.assertFalse(result["credentialManager"]["internalAccountReleaseVerified"])
        self.assertFalse(result["credentialManager"]["sameNameCredentialRecreationVerified"])
        self.assertTrue(result["credentialManager"]["apimSoftDeleteAbsenceVerified"])
        self.assertEqual(warnings, [True])
        self.assertIn("未確認", stderr)
        self.assertIn("Microsoft", stderr)

    def test_postdown_without_cm_keeps_normal_result_and_emits_no_warning(self):
        result, stderr, warnings = self.run_successful_postdown(credential_manager=False)
        self.assertEqual(result["status"], "complete")
        self.assertNotIn("credentialManager", result)
        self.assertNotIn("resourceCleanupStatus", result)
        self.assertEqual(stderr, "")
        self.assertEqual(warnings, [])

    def test_failed_postdown_keeps_inputs_and_does_not_emit_success_warning(self):
        transport = self.prepare_postdown(credential_manager=True)
        stdout, stderr = io.StringIO(), io.StringIO()
        failure = cleanup.CleanupError("cleanup-pending", "Synthetic cleanup is pending")
        with mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
             mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(cleanup, "post_down", side_effect=failure), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            exit_code = lifecycle.main(["postdown", "--config", str(self.paths.params)])
        self.assertEqual(exit_code, 1)
        self.assertFalse((self.paths.state / "cleanup-postdown.json").exists())
        self.assertTrue(self.paths.parameters.exists())
        self.assertTrue(all(path.exists() for path in self.generated_credentials))
        self.assertIn("cleanup-pending", stderr.getvalue())
        self.assertNotIn("Credential Manager:", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(transport.calls, [])
        self.arm_environment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
