"""合成の構築PCと管理VMを使い、Azureに接続せず維持管理資料を確認する。"""
from __future__ import annotations

import contextlib
import hashlib
import io
import socket
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from urllib.parse import urlsplit
from unittest import mock
from uuid import UUID

from tests import REPOSITORY
from tests.support.configuration_fixtures import public_parameters
from deployment.helpers.configuration import load_configuration
from deployment.helpers.construction_storage import require_sealed
from deployment.helpers.current_foundation import base_state
from deployment.helpers.credential_pools import physical_providers
from deployment.helpers.foundry_accounts import foundry_account_ids, foundry_account_locations
from deployment.helpers.paths import LocalPaths, private_parent
from deployment.helpers.private_permissions import check_private_permissions, protect_new_path
from operations import maintenance_records as records
from operations import firewall_ca_shared as shared
from operations.common import OperationError, lock_environment


class SyntheticBlobs:
    def __init__(self):
        self.contents = {}
        self.writes = []
        self.requests = []
        self.conflict = False

    def request(self, method, url, *, headers, body, limit):
        self.requests.append((method, url, headers))
        path = urlsplit(url)
        if path.query:
            names = "".join(f"<Blob><Name>{name}</Name></Blob>" for name in sorted(self.contents))
            xml = f"<EnumerationResults><Blobs>{names}</Blobs><NextMarker /></EnumerationResults>"
            return 200, {}, xml.encode()
        name = path.path.split("/")[-1]
        if method == "GET":
            return 200, {}, self.contents[name]
        self.writes.append(headers)
        if name in self.contents or self.conflict:
            return 412, {}, b""
        self.contents[name] = body
        return 201, {}, b""


class MaintenanceRecordsTests(unittest.TestCase):
    def checkout(self, name):
        repo = self.root / name
        shutil.copytree(REPOSITORY / "infra/config", repo / "infra/config")
        catalog = repo / "apps/foundry/models.json"
        catalog.parent.mkdir(parents=True)
        shutil.copyfile(REPOSITORY / "apps/foundry/models.json", catalog)
        return LocalPaths(repo, "alfa")

    def write(self, name, value, workspace=None):
        ws = workspace or self.pc
        path = private_parent(ws.root / name, ws.repository)
        if not path.exists():
            path.touch()
            protect_new_path(path)
        path.write_bytes((json.dumps(value, ensure_ascii=False) + "\r\n").encode())
        return path

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = SyntheticBlobs()
        self.pc = self.checkout("source")
        self.vm = self.checkout("target")
        params = public_parameters()
        params.update(environmentName=self.pc.environment, configFile="../../infra/config/dev.json")
        params["portal"]["authentication"] = {"clientId": str(UUID(int=55, version=4))}
        self.write(records.PARAMS, params)
        config = load_configuration(self.pc.params)
        self.config = config
        base = base_state(config)
        self.write("state/latest.json", base)
        self.write("state/construction-access.json", {"status": "active", "label": "SYNTHETIC_PRIVATE_DATA"})
        self.write("state/credential-provider-federation.json", {
            "tenantId": config["tenantId"], "apimId": base["serviceResourceIds"]["apim"],
            "providers": [{"providerName": row["name"], "clientId": row["clientId"],
                           "issuer": f"https://login.microsoftonline.com/{config['tenantId']}/v2.0",
                           "subject": "synthetic-subject", "audience": "api://AzureADTokenExchange"}
                          for row in physical_providers(config)],
            "entraFederationVerified": True,
        })
        self.write("state/foundry-deployment.json", {
            **{key: base[key] for key in ("tenantId", "subscriptionId", "resourceStem", "capacityProfile")},
            "status": "deployed", "foundryLocations": foundry_account_locations(config),
            "serviceResourceIds": foundry_account_ids(config), "foundryModels": [],
            "skippedFoundryModels": [{"name": item["name"], "reason": "model-not-listed"}
                                      for item in config["services"]["modelDeployments"]],
        })
        for stage in ("app", "rest"):
            self.write(f"state/pii-{stage}-deployment.json", {"stage": stage, "targetVerified": True})
        self.write("state/gateway-deployment.json", {"status": "deployed", "applicationReady": True})
        self.write("state/portal-deployment.json", {
            "status": "deployed", "applicationReady": True, "publicHealthVerified": True,
        })
        origin = records.application_vault_origin(config["resourceStem"])
        self.write("state/portal-api-auth-key.json", {
            **{key: base[key] for key in ("tenantId", "subscriptionId", "resourceStem")},
            "status": "ready", "generation": "a" * 32,
            "keyUrl": origin + "/secrets/" + records.SECRET + "/" + "b" * 32,
        })

        tenant, subscription = config["tenantId"], config["subscriptionId"]
        account = {"tenantId": tenant, "id": subscription, "environmentName": "AzureCloud", "user": {"type": "user"}}
        auth = {"tenant": tenant, "subscription": subscription, "accessToken": "placeholder"}
        self.azure = self.start(records, "azure_cli", side_effect=lambda cmd: account if cmd[2] == "show" else auth)
        self.transport = self.start(records, "ArmTransport").return_value
        self.transport.request.side_effect = lambda method, path: {
            "statusCode": 200, "body": {"id": path.partition("?")[0], "location": config["location"],
                                        "properties": {"publicNetworkAccess": "Disabled"}}}
        self.http = self.start(records, "AzureHttp", return_value=self.store)
        self.dns = self.start(socket, "getaddrinfo", return_value=[(None, None, None, None, ("192.0.2.1", 443))])
        self.sealed = self.start(records, "require_sealed")

    def start(self, target, name, **options):
        patcher = mock.patch.object(target, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def restore(self, workspace):
        return records.run("restore", workspace, product=self.config["productName"])

    def test_maintenance_requires_relay_receipts_even_for_http_only(self):
        self.assertFalse(self.config["gateway"]["responsesWebSocketEnabled"])
        records.validate_handoff(self.pc, self.config)
        for stage in ("app", "rest"):
            receipt = self.pc.state / f"pii-{stage}-deployment.json"
            original = receipt.read_bytes()
            receipt.write_bytes(records._encode({"stage": stage, "targetVerified": False}))
            with self.subTest(stage=stage), self.assertRaises(records.RecordError):
                records.validate_handoff(self.pc, self.config)
            receipt.write_bytes(original)
        self.transport.request.assert_not_called()

    def test_handoff_requires_both_pii_records_before_contacting_azure(self):
        for stage in ("app", "rest"):
            name = f"state/pii-{stage}-deployment.json"
            with self.subTest(stage=stage):
                self.assertIn(name, records.REQUIRED)
                path = self.pc.root / name
                original = path.read_bytes()
                path.unlink()
                with self.assertRaises(records.RecordError):
                    records.validate_handoff(self.pc, self.config)
                self.write(name, json.loads(original))
        self.transport.request.assert_not_called()

    def test_preflight_checks_actual_stage_shapes_before_any_azure_call(self):
        params = json.loads(self.pc.params.read_bytes())
        params["gateway"].update(responsesWebSocketEnabled=True)
        self.write(records.PARAMS, params)
        config = load_configuration(self.pc.params)
        digest = "sha256:" + "a" * 64
        application = {"status": "deployed", "sqlInitialized": True, "applicationReady": True,
                       "azdUpExecuted": False, "imageDigest": digest}
        self.write("state/gateway-deployment.json",
                   {**application, "credentialBroker": {}, "apiPublication": {}, "runtimeVerified": False})
        self.write("state/portal-deployment.json",
                   {**application, "authentication": "federatedIdentity", "apiAuthenticationHealthVerified": True,
                    "publicHealthVerified": True, "publicUrl": "https://portal.example.com"})
        for stage in ("app", "rest", "websocket"):
            self.write(f"state/pii-{stage}-deployment.json",
                       {"stage": stage, "imageDigest": digest if stage == "app" else None,
                        "targetVerified": True, "runtimeVerified": False})
        records.validate_handoff(self.pc, config)
        for name, change in (("pii-rest-deployment", {"targetVerified": False}),
                             ("credential-provider-federation", {"providers": []}),
                             ("credential-provider-federation", {"entraFederationVerified": False}),
                             ("gateway-deployment", {"status": "planned"}),
                             ("portal-deployment", {"publicHealthVerified": False}),
                             ("portal-api-auth-key", {"value": "synthetic-secret"}),
                             ("latest", {"nested": {"accessToken": "<SYNTHETIC_SECRET>"}})):
            path = self.pc.state / (name + ".json")
            previous = path.read_bytes()
            path.write_bytes(records._encode(json.loads(previous) | change))
            with self.subTest(name=name, change=change), self.assertRaises(records.RecordError):
                records.validate_handoff(self.pc, config)
            path.write_bytes(previous)
        params["configFile"] = "../other.json"
        self.write(records.PARAMS, params)
        with self.assertRaises(records.RecordError):
            records.validate_handoff(self.pc, config)
        self.azure.assert_not_called()
        self.transport.request.assert_not_called()
        self.assertFalse(self.store.requests)

    def test_private_marker_matches_apim_generation_on_restore(self):
        records.run("save", self.pc)
        self.sealed.side_effect = require_sealed

        def read(method, path):
            identifier = path.partition("?")[0]
            if identifier.endswith("/containers/construction-complete"):
                return {"statusCode": 200, "body": {"id": identifier, "properties": {
                    "publicAccess": "None", "metadata": {"stage": "finalized", "instance": "other1"}}}}
            return {"statusCode": 200, "body": {
                "id": identifier, "type": "Microsoft.Storage/storageAccounts", "kind": "StorageV2",
                "location": self.config["location"],
                "tags": {"azd-env-name": self.pc.environment, "azd-product": self.config["productName"],
                         "module": "maint"},
                "properties": {"publicNetworkAccess": "Disabled", "provisioningState": "Succeeded",
                               "privateEndpointConnections": [{"properties": {
                                   "privateLinkServiceConnectionState": {"status": "Approved"},
                                   "privateEndpoint": {"id": (
                                       f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/"
                                       f"rg-{self.config['resourceStem']}-nw/providers/Microsoft.Network/"
                                       f"privateEndpoints/pep-{self.config['resourceStem']}-ops")}}}],
                               "allowBlobPublicAccess": False, "allowSharedKeyAccess": False,
                               "supportsHttpsTrafficOnly": True, "minimumTlsVersion": "TLS1_2",
                               "networkAcls": {"defaultAction": "Deny", "bypass": "None", "ipRules": []}}}}
        self.transport.request.side_effect = read
        with self.assertRaisesRegex(ValueError, "completion marker"):
            self.restore(self.vm)
        self.assertFalse(self.vm.params.exists())

    def test_fresh_restore_and_idempotent_retry_do_not_transfer_unselected_files(self):
        for name in ("secrets/password.txt", "state/gateway-plan.json", "state/operations/action.json",
                     "generated/main.parameters.json", "evidence/17/dashboard.json", "evidence/18/test.json"):
            self.write(name, {"password": "<SYNTHETIC_PRIVATE_DATA>"})
        self.write("state/portal-build.json", {"status": "built", "label": "合成データ"})
        self.assertEqual(records.run("save", self.pc), 1)
        self.assertEqual(records.run("save", self.pc), 1)
        self.assertEqual(records.run("verify", self.pc), 1)
        version, = self.store.contents.values()
        self.assertNotIn(b"SYNTHETIC_PRIVATE_DATA", version)
        self.assertNotIn(b"placeholder", version)
        self.assertEqual(self.store.writes[0]["If-None-Match"], "*")
        self.assertEqual(self.store.writes[0]["x-ms-blob-type"], "BlockBlob")
        self.assertEqual(len(self.store.writes), 1)
        self.assertTrue(all(url.startswith("https://") and ".blob.core.windows.net/maintenance" in url
                            and headers["Authorization"] == "Bearer placeholder"
                            for _, url, headers in self.store.requests))
        for _ in range(2):
            self.assertEqual(self.restore(self.vm), 1)
            self.assertEqual(records.run("verify", self.vm), 1)
        for name in records.FILES:
            source = self.pc.root / name
            target = self.vm.root / name
            if source.exists():
                self.assertEqual(target.read_bytes(), source.read_bytes())
                check_private_permissions(target)
        self.assertFalse((self.vm.state / "gateway-plan.json").exists())
        self.assertFalse(self.vm.secrets.exists())
        self.assertFalse((self.vm.repository / ".azure").exists())

    def test_stale_writer_cannot_replace_the_latest_version(self):
        records.run("save", self.pc)
        previous, = self.store.contents
        original = self.store.contents[previous]
        self.restore(self.vm)
        self.write("state/portal-build.json", {"status": "built"}, self.vm)
        self.assertEqual(records.run("save", self.vm), 2)
        self.assertEqual(records.run("verify", self.vm), 2)
        self.assertEqual(self.store.contents[previous], original)
        for action in ("save", "restore", "verify"):
            with self.subTest(action=action), self.assertRaises(records.RecordError):
                if action == "restore":
                    self.restore(self.pc)
                else:
                    records.run(action, self.pc)
        self.assertEqual(len(list(self.store.contents)), 2)

    def test_different_local_record_rejects_restore_before_any_input_is_written(self):
        records.run("save", self.pc)
        conflict = self.write("state/portal-deployment.json", {"status": "old"}, self.vm)
        before = conflict.read_bytes()
        with self.assertRaises(records.RecordError):
            self.restore(self.vm)
        self.assertEqual(conflict.read_bytes(), before)
        self.assertFalse(self.vm.params.exists())
        self.assertEqual(list(self.vm.state.iterdir()), [conflict])

    def test_construction_handoff_uses_existing_lock_and_no_maintenance_only_check(self):
        with lock_environment(self.pc):
            self.assertEqual(records.prepare_handoff(self.pc, self.config, self.transport), 1)
        self.sealed.assert_not_called()
        self.dns.assert_not_called()
        self.http.assert_called_once_with(use_proxy=True)
        self.assertEqual(len(self.store.contents), 1)
        self.assertNotIn(b"construction-access", next(iter(self.store.contents.values())))
        self.restore(self.vm)
        self.http.assert_called_with(use_proxy=False)
        self.assertFalse((self.vm.state / "construction-access.json").exists())
        self.sealed.assert_called()
        self.dns.assert_called()

    def test_private_dns_and_sealed_storage_required_before_read(self):
        self.sealed.side_effect = ValueError("Storage still open")
        with self.assertRaises(ValueError):
            self.restore(self.vm)
        self.sealed.side_effect = None
        self.dns.return_value = [(None, None, None, None, ("192.0.2.1", 443))]
        with mock.patch.object(records.ipaddress, "ip_address", return_value=mock.Mock(is_private=False)):
            with self.assertRaises(records.RecordError):
                self.restore(self.vm)
        self.assertFalse(self.store.requests)

    def test_default_http_ignores_proxy_and_explicit_construction_proxy_keeps_no_redirects(self):
        with mock.patch.object(shared, "build_opener") as opener:
            shared.AzureHttp()
            handler, redirect = opener.call_args.args
            self.assertEqual(handler.proxies, {})
            self.assertIsInstance(redirect, shared._NoRedirect)
            shared.AzureHttp(use_proxy=True)
            redirect, = opener.call_args.args
            self.assertIsInstance(redirect, shared._NoRedirect)

    def test_latest_uses_all_pages_and_preserves_the_opaque_marker(self):
        client = records._Blobs(self.config, private=True)
        def page(number, marker):
            body = (f"<EnumerationResults><Blobs><Blob><Name>maintenance-{number:08}.json</Name></Blob>"
                    f"</Blobs><NextMarker>{marker}</NextMarker></EnumerationResults>")
            return 200, {}, body.encode()
        with mock.patch.object(self.store, "request", side_effect=[page(7, "opaque+/="), page(8, "")]) as request:
            self.assertEqual(client.latest(), 8)
            self.assertIn("marker=opaque%2B%2F%3D", request.call_args.args[1])

    def test_wrong_scope_and_identity_stop_before_blob_or_restore(self):
        with self.assertRaises(records.RecordError):
            records.prepare_handoff(self.pc, self.config | {"productName": "other"}, self.transport)
        self.assertFalse(self.store.requests)
        records.run("save", self.pc)
        with self.assertRaises(records.RecordError):
            records.run("restore", self.vm, product="other")
        self.assertFalse(self.vm.params.exists())
        self.azure.side_effect = None
        self.azure.return_value = {"environmentName": "AzureCloud", "user": {"type": "servicePrincipal"}}
        with self.assertRaises(records.RecordError):
            self.restore(self.vm)

    def test_simultaneous_writer_is_not_retried_or_marked_as_current(self):
        self.store.conflict = True
        with self.assertRaises(records.RecordError):
            records.run("save", self.pc)
        self.assertEqual(len(self.store.writes), 1)
        self.assertFalse((self.pc.state / "maintenance-generation.json").exists())

    def test_secret_or_duplicate_in_selected_record_is_rejected(self):
        path = self.write("state/portal-build.json", {"nested": [{"client_secret": "fixture"}]})
        with self.assertRaises(records.RecordError):
            records.run("save", self.pc)
        path.write_bytes(b'{"status":"old","status":"new"}')
        with self.assertRaises(records.RecordError):
            records.run("save", self.pc)
        self.assertEqual(list(self.store.contents), [])

    def test_tamper_or_unselected_path_rejected_before_restoring(self):
        records.run("save", self.pc)
        source, = self.store.contents
        data = json.loads(self.store.contents[source])
        data["files"][records.PARAMS] += " "
        self.store.contents[source] = records._encode(data)
        with self.assertRaises(records.RecordError):
            self.restore(self.vm)
        data.pop("sha256")
        data["files"]["../outside.json"] = "{}"
        data["sha256"] = hashlib.sha256(records._encode(data)).hexdigest()
        self.store.contents[source] = records._encode(data)
        with self.assertRaises(records.RecordError):
            self.restore(self.vm)
        self.assertFalse(self.vm.params.exists())
        self.assertFalse((self.vm.root.parent / "outside.json").exists())

    def test_operation_lock_and_store_boundary(self):
        with lock_environment(self.pc), self.assertRaises(OperationError):
            records.run("save", self.pc)
        for invalid in ("../", "example.invalid", "", "x" * 13):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                records.run("restore", self.vm, product=invalid)
        self.assertEqual(list(self.store.contents), [])

    def test_cli_failure_does_not_echo_private_values(self):
        self.write("state/portal-build.json", {"accessToken": "<SYNTHETIC_PRIVATE_DATA>"})
        stderr = io.StringIO()
        with mock.patch.object(records, "REPOSITORY", self.pc.repository), contextlib.redirect_stderr(stderr):
            result = records.main(["save", "--environment", self.pc.environment])
        self.assertEqual(result, 1)
        self.assertNotIn("SYNTHETIC_PRIVATE_DATA", stderr.getvalue())
        self.assertNotIn(str(self.root), stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
