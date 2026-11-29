"""本文監査の配備に必要な権限と構築順を合成のARM応答で確認する。"""
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock

from scripts.deployment.helpers import image_build, payload_audit
from scripts.deployment.helpers.log_privacy import resource_ids
from tests.support.bicep_helpers import compile_bicep
from tests.support.configuration_fixtures import fixture


class CaptureDeploymentAccessTests(unittest.TestCase):
    def setUp(self):
        self.config = fixture()
        stem = self.config["environmentName"] + "-" + self.config["productName"]
        self.config["resourceStem"] = stem
        self.config["resourceGroupNames"] = {"monitor": "rg-" + stem + "-monitor"}
        self.account = resource_ids(self.config)["storage"]
        self.storage = {"collectPlatform": {"id": self.account}}
        self.transport = Mock()
        self.data_action = "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write"

    def test_arm_owner_needs_a_separate_blob_data_grant(self):
        self.transport.request.return_value = {"statusCode": 200, "body": {"value": [{"actions": ["*"]}]}}
        with self.assertRaisesRegex(ValueError, "temporary Storage Blob Data Owner"):
            payload_audit.require_capture_deployment_access(self.config, self.storage, self.transport)
        self.transport.request.assert_called_once_with(
            "GET", self.account + "/providers/Microsoft.Authorization/permissions?api-version=2022-04-01", None)

    def test_match_effective_actions_and_data_actions_separately(self):
        self.transport.request.return_value = {"statusCode": 200, "body": {"value": [
            {"actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/*"]},
            {"dataActions": ["*"], "notDataActions": [self.data_action]},
            {"dataActions": [self.data_action]},
        ]}}
        payload_audit.require_capture_deployment_access(self.config, self.storage, self.transport)

    def test_other_storage_is_rejected_before_any_read(self):
        with self.assertRaisesRegex(ValueError, "differs"):
            payload_audit.require_capture_deployment_access(self.config, {"collectPlatform": {"id": ""}}, self.transport)
        self.transport.request.assert_not_called()


class PayloadDefinitionTests(unittest.TestCase):
    def test_compiled_capture_keeps_required_azure_identity_and_avro_format(self):
        template = compile_bicep("infra/modules/audit/event-hubs.bicep")
        hub = next(item for item in template["resources"] if item["type"] == "Microsoft.EventHub/namespaces/eventhubs")
        props = hub["properties"]["captureDescription"]
        self.assertTrue(props["enabled"])
        self.assertEqual(props["encoding"], "Avro")
        self.assertEqual(props["destination"]["identity"]["type"], "UserAssigned")
        self.assertEqual(props["destination"]["properties"]["archiveNameFormat"],
                         "{Namespace}/{EventHub}/{Year}/{Month}/{Day}/{Hour}/{Minute}/{Second}/{PartitionId}")

    def test_both_build_contexts_render_as_valid_shell_with_only_public_inputs(self):
        root = Path(__file__).resolve().parents[2]
        for app, name in payload_audit.IMAGE_NAMES.items():
            with self.subTest(app=app):
                sources = payload_audit._sources(root, app)
                data, digest = image_build.source_bundle(sources)
                script = image_build.render_private_build_script(
                    root, fixture(), {"registryServer": "acrfixture.azurecr.io"}, data, digest, "build-" + "a" * 32,
                    repository=name, marker=payload_audit.MARKER, names=[path.name for path in sources],
                    startup_check="true")
                self.assertIn("/" + name + ":build-", script)
                self.assertNotIn("inspection_mock.py", script)
                subprocess.run(["bash", "-n"], input=script, text=True, check=True, capture_output=True)
