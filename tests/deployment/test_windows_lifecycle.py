"""Windows管理VMの初期入力とゲスト確認を合成応答で検証する。"""

from unittest import TestCase
from unittest.mock import Mock

from deployment import lifecycle


class WindowsLifecycleTests(TestCase):
    def setUp(self):
        self.config = {
            "resourceGroupNames": {"maint": "rg-test-example-maint"},
            "subscriptionId": "00000000-0000-0000-0000-000000000000",
            "environmentName": "test", "productName": "example", "resourceStem": "test-example",
            "location": "japaneast", "management": {"adminUsername": "vmrecovery"},
        }
        self.vm_id = lifecycle._management_vm_id(self.config)
        self.tags = {"azd-product": "example", "azd-env-name": "test", "deployment": "bicep", "module": "maint"}
        self.group = {"id": self.vm_id.split("/providers/")[0], "location": self.config["location"],
                      "tags": self.tags}
        self.vm = {"id": self.vm_id, "location": self.config["location"], "tags": self.tags,
                   "properties": {"storageProfile": {"osDisk": {"osType": "Windows"}},
                                  "osProfile": {"adminUsername": "vmrecovery"}}}

    def bootstrap(self, vm):
        transport = Mock()
        transport.request.side_effect = [{"statusCode": 200, "body": self.group},
                                         {"statusCode": 200 if vm else 404, "body": vm or {}}]
        return lifecycle._prepare_windows_bootstrap(self.config, transport)

    def test_fresh_vm_uses_ephemeral_secret_and_reapply_does_not_include_password(self):
        first = self.bootstrap(None)
        self.assertRegex(first, r"^aA7![A-Za-z0-9_-]{43}$")
        self.assertNotEqual(self.bootstrap(None), first)
        self.assertEqual(self.bootstrap(self.vm), "")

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
