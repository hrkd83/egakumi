"""本文監査の配備に必要な権限と構築順を合成のARM応答で確認する。"""
from pathlib import Path
from contextlib import contextmanager
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from scripts.deployment.helpers import image_build, payload_audit, payload_capture
from scripts.deployment.helpers.log_privacy import resource_ids
from tests.support.bicep_helpers import compile_bicep, template_resources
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
        self.assertFalse(payload_audit.has_capture_deployment_access(self.config, self.storage, self.transport))
        self.transport.request.assert_called_once_with(
            "GET", self.account + "/providers/Microsoft.Authorization/permissions?api-version=2022-04-01", None)

    def test_match_effective_actions_and_data_actions_separately(self):
        self.transport.request.return_value = {"statusCode": 200, "body": {"value": [
            {"actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/*"]},
            {"dataActions": ["*"], "notDataActions": [self.data_action]},
            {"dataActions": [self.data_action]},
        ]}}
        self.assertTrue(payload_audit.has_capture_deployment_access(self.config, self.storage, self.transport))

    def test_other_storage_is_rejected_before_any_read(self):
        with self.assertRaisesRegex(ValueError, "differs"):
            payload_audit.has_capture_deployment_access(self.config, {"collectPlatform": {"id": ""}}, self.transport)
        self.transport.request.assert_not_called()


class PayloadDefinitionTests(unittest.TestCase):
    def test_compiled_capture_keeps_required_azure_identity_and_avro_format(self):
        template = compile_bicep("infra/modules/audit/event-hub-capture.bicep")
        hub, = template["resources"]
        self.assertEqual(hub["type"], "Microsoft.EventHub/namespaces/eventhubs")
        props = hub["properties"]["captureDescription"]
        self.assertTrue(props["enabled"])
        self.assertEqual(props["encoding"], "Avro")
        self.assertEqual(props["destination"]["identity"], {
            "type": "UserAssigned", "userAssignedIdentity": "[parameters('captureIdentityId')]",
        })
        self.assertEqual(props["destination"]["properties"]["archiveNameFormat"],
                         "{Namespace}/{EventHub}/{Year}/{Month}/{Day}/{Hour}/{Minute}/{Second}/{PartitionId}")

    def test_capture_identity_is_created_in_the_id_group_and_used_by_the_monitor_namespace(self):
        modules = list(template_resources(compile_bicep("infra/main.bicep")))
        identities, = [item for item in modules if "-payload-identities'" in item.get("name", "")]
        events, = [item for item in modules if "-payload-events'" in item.get("name", "")]
        self.assertIn("rg-{0}-id", identities["resourceGroup"])
        self.assertIn("rg-{0}-monitor", events["resourceGroup"])
        self.assertEqual(identities["properties"]["parameters"]["tags"]["value"], "[variables('moduleTags').id]")
        source = identities["properties"]["template"]
        capture, = [item for item in template_resources(source) if "audit-capture" in item["name"]]
        self.assertEqual(capture["type"], "Microsoft.ManagedIdentity/userAssignedIdentities")
        self.assertEqual(capture["tags"], "[parameters('tags')]")
        for key in ("id", "principalId"):
            self.assertIn("id-{0}-audit-capture", source["outputs"]["captureIdentity"]["value"][key])
        binding = events["properties"]["parameters"]["captureIdentity"]["value"]
        self.assertIn("-payload-identities'", binding)
        self.assertIn(".outputs.captureIdentity.value", binding)

        template = events["properties"]["template"]
        resources = list(template_resources(template))
        namespace, = [item for item in resources if item["type"] == "Microsoft.EventHub/namespaces"]
        assigned, = namespace["identity"]["userAssignedIdentities"]
        self.assertIn("parameters('captureIdentity').id", assigned)
        self.assertEqual(template["outputs"]["captureIdentityId"]["value"], "[parameters('captureIdentity').id]")
        self.assertEqual(template["outputs"]["capturePrincipalId"]["value"], "[parameters('captureIdentity').principalId]")
        self.assertEqual([item["type"] for item in resources if item["type"].startswith("Microsoft.EventHub/")],
                         ["Microsoft.EventHub/namespaces"])
        grants = [item for item in resources if item["type"] == "Microsoft.Authorization/roleAssignments"]
        self.assertEqual(len(grants), 4)
        capture_grant, = [item for item in grants if "audit-capture-write" in item["name"]]
        self.assertIn("gateway-audit-payload", capture_grant["scope"])
        self.assertEqual(capture_grant["properties"]["principalId"], "[parameters('captureIdentity').principalId]")
        self.assertIn(payload_capture.BLOB_CONTRIBUTOR, capture_grant["properties"]["roleDefinitionId"])

    def test_relay_archive_contains_only_the_host_project_and_both_sets_of_runtime_sources(self):
        root = Path(__file__).resolve().parents[2]
        host = root / "apps/gateway-audit/relay"
        responses = root / "apps/responses-relay"
        expected = [host / "Dockerfile", host / "GatewayAuditRelay.csproj",
                    *host.glob("*.cs"), *responses.glob("*.cs")]
        data, _ = image_build.source_bundle(payload_audit._sources(root, "relay"))
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            self.assertCountEqual(archive.getnames(), [path.name for path in expected])
            for path in expected:
                self.assertEqual(archive.extractfile(path.name).read(), path.read_bytes().replace(b"\r\n", b"\n"))

    def test_relay_sources_require_both_directories_and_unique_flat_names(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            host = root / "apps/gateway-audit/relay"
            responses = root / "apps/responses-relay"
            host.mkdir(parents=True)
            (host / "Program.cs").write_text("class Host {}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "both required"):
                payload_audit._sources(root, "relay")
            responses.mkdir()
            (responses / "program.cs").write_text("class Synthetic {}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate relay source"):
                payload_audit._sources(root, "relay")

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
                # Windows のテキストモードで LF が CRLF に変換されるのを防ぐ。
                subprocess.run(["bash", "-n"], input=script.encode("utf-8"), check=True, capture_output=True)


class CaptureWorkflowTests(unittest.TestCase):
    def test_capture_retention_is_verified_after_access_recovery_and_before_sender_rights(self):
        config = fixture()
        config.update(resourceStem="dev-fixture", capacityProfile="dev",
                      resourceGroupNames={"monitor": "rg-dev-fixture-monitor", "id": "rg-dev-fixture-id"})
        subscription = "/subscriptions/" + config["subscriptionId"]
        provider = subscription + "/resourceGroups/rg-dev-fixture-monitor/providers/"
        roles = subscription + "/providers/Microsoft.Authorization/roleDefinitions/"
        storage = resource_ids(config)["storage"]
        archive = storage + "/blobServices/default/containers/gateway-audit-payload"
        namespace = provider + "Microsoft.EventHub/namespaces/evhns-dev-fixture-audit"
        hub = namespace + "/eventhubs/payload-audit"
        identity = (subscription + "/resourceGroups/rg-dev-fixture-id/providers/"
                    "Microsoft.ManagedIdentity/userAssignedIdentities/id-dev-fixture-audit-capture")
        principal = str(UUID(int=1, version=4))
        relay = str(UUID(int=2, version=4))
        capture = archive + "/providers/Microsoft.Authorization/roleAssignments/" + principal
        sender = hub + "/providers/Microsoft.Authorization/roleAssignments/" + relay
        repository = Path(__file__).resolve().parents[2]
        capacity = json.loads((repository / "infra/config/capacity/event-hubs.json").read_text(encoding="utf-8"))
        capacity = capacity["profiles"]["dev"]["auditEventHubs"]
        outputs = {
            "auditStorage": {"collectPlatform": {"id": storage}},
            "payloadAuditBootstrap": {
                "eventHubId": hub, "eventHubNamespaceId": namespace, "captureIdentityId": identity,
                "archiveContainerId": archive, "captureStorageAccountName": storage.rsplit("/", 1)[-1],
                "eventHubCapacity": capacity, "capturePrincipalId": principal,
                "captureWriteRoleAssignmentId": capture, "relaySenderRoleAssignmentId": sender,
                "plan": {"relay": {"principalId": relay}},
            },
        }
        resources = {
            namespace: {"tags": {"azd-product": config["productName"], "azd-env-name": config["environmentName"]},
                        "identity": {"userAssignedIdentities": {identity: {}}}},
            identity: {"tags": {"azd-product": config["productName"], "azd-env-name": config["environmentName"],
                                "module": "id", "deployment": "bicep"},
                       "properties": {"principalId": principal}},
            capture: {"properties": {"scope": archive, "principalId": principal,
                                     "roleDefinitionId": "/providers/Microsoft.Authorization/roleDefinitions/"
                                     + payload_capture.BLOB_CONTRIBUTOR}},
        }
        calls = []

        @contextmanager
        def temporary_access(*args, **kwargs):
            self.assertEqual(kwargs["principal_id"], principal)
            calls.append("grant")
            status = {"grant": "temporary"}
            try:
                yield status
            finally:
                calls.append("remove")
                status["cleanup"] = "removed"

        def deploy(transport, group, prefix, template, parameters, **kwargs):
            self.assertEqual(group, subscription + "/resourceGroups/rg-dev-fixture-monitor")
            self.assertEqual(parameters["captureIdentityId"], identity)
            calls.append("capture")
            resources[hub] = {"properties": {
                "status": "Active", "partitionCount": capacity["partitions"],
                "retentionDescription": {"cleanupPolicy": "Delete", "retentionTimeInHours": capacity["retentionDays"] * 24},
                "captureDescription": {
                    "enabled": True, "encoding": "Avro", "skipEmptyArchives": True,
                    "intervalInSeconds": 300, "sizeLimitInBytes": 104857600,
                    "destination": {
                        "name": "EventHubArchive.AzureBlockBlob",
                        "identity": {"type": "UserAssigned", "userAssignedIdentity": identity},
                        "properties": {"storageAccountResourceId": storage, "blobContainer": "gateway-audit-payload",
                                       "archiveNameFormat": payload_capture.ARCHIVE_FORMAT},
                    },
                },
            }}
            return {"eventHubId": hub}

        def add_sender(transport, verb, path, body, *, label):
            self.assertEqual((verb, path), ("PUT", sender + "?api-version=" + payload_capture.ROLE_API))
            calls.append("sender")
            resources[sender] = {"properties": {**body["properties"], "scope": hub}}

        save = Mock()
        workspace = Mock(state=Path("synthetic-state"))
        with patch.object(payload_capture, "recover_capture_access"), \
             patch.object(payload_capture, "_read", side_effect=lambda tr, rid, api, **opts: resources.get(rid, {})), \
             patch.object(payload_capture, "has_capture_deployment_access", return_value=False) as check, \
             patch.object(payload_capture, "_deployer", return_value=(principal, "User")), \
             patch.object(payload_capture, "temporary_capture_access", side_effect=temporary_access), \
             patch.object(payload_capture, "_deployment", side_effect=deploy), \
             patch.object(payload_capture, "protect_capture_archive", side_effect=lambda *args: calls.append("retention")) as protect, \
             patch.object(payload_capture.credential_image, "checked", side_effect=add_sender), \
             patch("scripts.deployment.lifecycle.run", return_value={}):
            foreign = identity.replace("rg-dev-fixture-id", "rg-other-id")
            for target, change, reason in (
                (outputs["payloadAuditBootstrap"], {"captureIdentityId": foreign}, "outputs differ"),
                (resources[namespace]["identity"], {"userAssignedIdentities": {foreign: {}}}, "ownership"),
                (resources[identity]["tags"], {"module": "unrelated"}, "ownership"),
                (resources[identity]["properties"], {"principalId": relay}, "principal differs"),
                (resources[capture]["properties"], {"principalId": relay}, "archive role"),
            ):
                with self.subTest(reason=reason), patch.dict(target, change), self.assertRaisesRegex(ValueError, reason):
                    payload_capture.ensure_capture(config, outputs, Mock(), save, workspace, repository=repository)
            self.assertEqual(calls, [])
            payload_capture.ensure_capture(config, outputs, Mock(), save, workspace, repository=repository)
            self.assertEqual(calls, ["grant", "capture", "remove", "retention", "sender"])
            self.assertEqual(save.call_args.args[1]["captureIdentityId"], identity)
            self.assertEqual(save.call_args.args[1]["cleanup"], "removed")
            payload_capture.ensure_capture(config, outputs, Mock(), save, workspace, repository=repository)
            self.assertEqual(calls, ["grant", "capture", "remove", "retention", "sender", "retention"])
            check.assert_called_once()
            resources.pop(sender)
            protect.side_effect = ValueError("Synthetic retention verification failure")
            with self.assertRaisesRegex(ValueError, "retention verification"):
                payload_capture.ensure_capture(config, outputs, Mock(), save, workspace, repository=repository)
            self.assertNotIn(sender, resources)

    def test_archive_retention_creates_only_the_missing_owned_policy(self):
        config = fixture()
        config.update(resourceStem="dev-fixture", resourceGroupNames={"monitor": "rg-dev-fixture-monitor"})
        archive = resource_ids(config)["storage"] + "/blobServices/default/containers/gateway-audit-payload"
        policy_id = archive + "/immutabilityPolicies/default"
        storage = {"immutabilityMode": "Unlocked", "retentionInDays": 21,
                   "captureImmutabilityPolicyId": policy_id, "immutabilityPolicyIds": [policy_id]}
        uri = policy_id + "?api-version=" + payload_capture.STORAGE_API
        policy = {"id": policy_id, "properties": {"state": "Unlocked", "allowProtectedAppendWrites": True,
                                                 "immutabilityPeriodSinceCreationInDays": 21}}
        for state in (None, "Deleted", "Unlocked"):
            with self.subTest(state=state):
                initial = {"statusCode": 404}
                if state is not None:
                    released = {"id": policy_id, "properties": {"state": state,
                                                                "immutabilityPeriodSinceCreationInDays": 0}}
                    initial = {"statusCode": 200, "body": released}
                transport = Mock()
                transport.request.side_effect = [initial, {"statusCode": 200, "body": policy},
                                                 {"statusCode": 200, "body": policy}]
                payload_capture.protect_capture_archive(storage, archive, transport)
                transport.request.assert_any_call("PUT", uri, {
                    "properties": {"immutabilityPeriodSinceCreationInDays": 21,
                                   "allowProtectedAppendWrites": True}})

        transport = Mock()
        transport.request.side_effect = [{"statusCode": 200, "body": policy}] * 2
        payload_capture.protect_capture_archive(storage, archive, transport)
        self.assertEqual([call.args[0] for call in transport.request.call_args_list], ["GET", "GET"])
        transport.reset_mock()
        with self.assertRaisesRegex(ValueError, "scope differs"):
            payload_capture.protect_capture_archive({**storage, "captureImmutabilityPolicyId": "foreign"}, archive, transport)
        transport.request.assert_not_called()
