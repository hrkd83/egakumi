"""Windows管理VMの初期入力とゲスト確認を合成応答で検証する。"""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock

from deployment import lifecycle


class WindowsLifecycleTests(TestCase):
    def setUp(self):
        self.config = {
            "resourceGroupNames": {"maint": "rg-test-example-maint"},
            "tenantId": "11111111-1111-1111-1111-111111111111",
            "subscriptionId": "00000000-0000-0000-0000-000000000000",
            "environmentName": "test", "productName": "example", "resourceStem": "test-example",
            "location": "japaneast", "management": {"adminUsername": "vmrecovery"},
        }
        self.vm_id = lifecycle._management_vm_id(self.config)
        self.tags = {"azd-product": "example", "azd-env-name": "test", "deployment": "bicep", "module": "maint"}
        self.group = {"id": self.vm_id.split("/providers/")[0], "location": self.config["location"],
                      "tags": self.tags}
        self.vm = {"id": self.vm_id, "location": self.config["location"], "tags": self.tags,
                   "name": self.vm_id.rsplit("/", 1)[1], "type": "Microsoft.Compute/virtualMachines",
                   "identity": {"type": "SystemAssigned", "tenantId": self.config["tenantId"],
                                "principalId": "22222222-2222-2222-2222-222222222222"},
                   "properties": {"vmId": "33333333-3333-3333-3333-333333333333",
                                  "storageProfile": {"osDisk": {"osType": "Windows"}},
                                  "osProfile": {"adminUsername": "vmrecovery"}}}

        self.assigned_id = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/rg-example-external/"
                            "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-example-operations")
        self.entry = {"principalId": "44444444-4444-4444-4444-444444444444",
                      "clientId": "55555555-5555-5555-5555-555555555555"}
        self.record = {"id": self.vm_id, "vmId": self.vm["properties"]["vmId"],
                       "principalId": self.vm["identity"]["principalId"], "tenantId": self.config["tenantId"]}

    def bootstrap(self, vm, **options):
        transport = Mock()
        transport.request.side_effect = [{"statusCode": 200, "body": self.group},
                                         {"statusCode": 200 if vm else 404, "body": vm or {}}]
        try:
            return lifecycle._prepare_windows_bootstrap(self.config, transport, **options)
        finally:
            self.assertTrue(all(call.args[0] == "GET" for call in transport.request.call_args_list))

    def test_fresh_vm_uses_ephemeral_secret_and_reapply_does_not_include_password(self):
        existing = {}
        first = self.bootstrap(None, existing_vm_out=existing)
        self.assertEqual(existing, {})
        self.assertRegex(first, r"^aA7![A-Za-z0-9_-]{43}$")
        self.assertNotEqual(self.bootstrap(None), first)
        self.assertEqual(self.bootstrap(self.vm, existing_vm_out=existing), "")
        self.assertEqual(lifecycle._management_identity_ids(self.config, existing), {})

    def test_existing_management_vm_keeps_only_attached_identity_ids(self):
        second = self.assigned_id + "-reports"
        self.vm["identity"].update(type="UserAssigned, SystemAssigned",
                                   userAssignedIdentities={self.assigned_id: self.entry, second: {
                                       "principalId": "66666666-6666-6666-6666-666666666666",
                                       "clientId": "77777777-7777-7777-7777-777777777777"}})
        # 監視だけを再配備した直後は保存済みのVM出力が空でも、現物の割当を読み直す。
        for record in (self.record, {}, None):
            existing = {}
            with self.subTest(record=record):
                self.assertEqual(self.bootstrap(self.vm, existing_vm_out=existing, recorded_vm=record), "")
                self.assertEqual(lifecycle._management_identity_ids(self.config, existing),
                                 {self.assigned_id: {}, second: {}})

    def test_unverified_assignments_are_never_forwarded(self):
        path = self.assigned_id
        for invalid in (path.replace(self.config["subscriptionId"], "88888888-8888-8888-8888-888888888888"),
                        path.replace("ManagedIdentity", "Compute"), path + "/child", path + "?other",
                        path.replace("rg-example-external", ".."), path.replace("id-example-operations", "-bad")):
            with self.subTest(path=invalid), self.assertRaises(lifecycle.DeploymentError):
                vm = deepcopy(self.vm)
                vm["identity"].update(type="SystemAssigned, UserAssigned", userAssignedIdentities={invalid: self.entry})
                self.bootstrap(vm)
        for kind, entries in (("SystemAssigned", {path: self.entry}), ("UserAssigned", {path: self.entry}),
                              ("SystemAssigned, UserAssigned", {}), ("SystemAssigned", []),
                              ("SystemAssigned, UserAssigned", {path: self.entry, path.upper(): self.entry}),
                              ("SystemAssigned, UserAssigned", {path: {**self.entry, "tenantId": self.entry["clientId"]}}),
                              ("SystemAssigned, UserAssigned", {path: {**self.entry, "clientId": "<INVALID_CLIENT_ID>"}})):
            with self.subTest(kind=kind, entries=entries), self.assertRaises(lifecycle.DeploymentError):
                vm = deepcopy(self.vm)
                vm["identity"].update(type=kind, userAssignedIdentities=entries)
                self.bootstrap(vm)

    def test_foreign_or_replaced_management_vm_is_rejected_before_collecting_assignments(self):
        for field in ("id", "name", "type", "tags", "tenantId", "principalId", "vmId", "missing"):
            vm = deepcopy(self.vm)
            if field in ("id", "name", "type"):
                vm[field] += "-other"
            elif field == "tags":
                vm["tags"]["module"] = "other"
            elif field == "missing":
                vm = None
            else:
                vm["properties" if field == "vmId" else "identity"][field] = self.entry["principalId"]
            existing = {}
            with self.subTest(field=field), self.assertRaises(lifecycle.DeploymentError):
                self.bootstrap(vm, existing_vm_out=existing, recorded_vm=self.record)
            self.assertEqual(existing, {})
        with self.assertRaises(lifecycle.DeploymentError):
            self.bootstrap(None, existing_vm_out={"unverified": {}})

    def test_existing_linux_or_foreign_vm_is_rejected(self):
        for field, value in (("osType", "Linux"), ("adminUsername", "unknown-user")):
            with self.subTest(field=field), self.assertRaisesRegex(lifecycle.DeploymentError, "Windows management VM"):
                changed = {**self.vm, "properties": {
                    "storageProfile": {"osDisk": {"osType": value if field == "osType" else "Windows"}},
                    "osProfile": {"adminUsername": value if field == "adminUsername" else "vmrecovery"},
                }}
                self.bootstrap(changed)

    def test_guest_command_requires_exact_id_success_and_verification_line(self):
        command_id = self.vm_id + "/runCommands/configure-windows-management"
        outputs = {"managementVm": {"id": self.vm_id}}
        transport = Mock()
        view = {"executionState": "Succeeded", "exitCode": 0,
                "output": "Windows management configuration verified.\n"}
        body = {"id": command_id, "properties": {"instanceView": view}}
        transport.request.return_value = {"statusCode": 200, "body": body}
        lifecycle._require_windows_management_ready(self.config, outputs, transport)
        transport.request.assert_called_once_with("GET", command_id + "?api-version=2024-11-01&$expand=instanceView")
        for key, value in (("executionState", "Failed"), ("exitCode", 1), ("output", "")):
            with self.subTest(key=key), self.assertRaisesRegex(lifecycle.DeploymentError, "synchronization"):
                body["properties"]["instanceView"] = {**view, key: value}
                lifecycle._require_windows_management_ready(self.config, outputs, transport)
