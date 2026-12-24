"""合成の非公開レジストリで所有、固定した取り込み元、例外の回収を確認する。"""
import unittest
from unittest.mock import Mock, patch

from operations import import_notification_image as cli


class NotificationImportTests(unittest.TestCase):
    def setUp(self):
        self.digest = "sha256:" + "a" * 64
        self.ctx = Mock()
        self.ctx.config = {
            "resourceGroupNames": {"svc": "rg-test-egakumi-svc"},
            "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "resourceStem": "test-egakumi",
            "productName": "egakumi", "environmentName": "test",
            "monitoring": {"notificationSettings": {"phase": "link"}},
        }
        self.props = {"networkRuleBypassOptions": "None", "networkRuleBypassAllowedForTasks": False,
                      "publicNetworkAccess": "Disabled", "adminUserEnabled": False, "anonymousPullEnabled": False,
                      "provisioningState": "Succeeded", "loginServer": "acrtestegakumi" + ".azurecr.io"}
        self.tags = {"azd-product": "egakumi", "azd-env-name": "test", "module": "svc"}
        self.ctx.verify_resource.return_value = {"tags": self.tags, "properties": self.props}
        self.run = self.enterContext(patch.object(cli, "run", side_effect=self.azure))
        self.fail_import = False
        self.stuck = False

    def azure(self, command, timeout):
        self.assertIn(self.ctx.config["subscriptionId"], command)
        if command[2] == "update":
            enabled = command[-1] == "true"
            if enabled or not self.stuck:
                self.props["networkRuleBypassOptions"] = "AzureServices" if enabled else "None"
        elif command[2] == "import":
            self.assertEqual(self.props["networkRuleBypassOptions"], "AzureServices")
            if self.fail_import:
                raise TimeoutError()
        else:
            self.fail("Unexpected command")

    def test_dry_run_and_pin(self):
        self.assertEqual(cli._import(self.ctx, self.digest, False), "ready")
        self.run.assert_not_called()
        self.assertEqual(cli._import(self.ctx, self.digest, True), "imported")
        self.assertEqual(self.run.call_count, 3)
        command = self.run.call_args_list[1].args[0]
        self.assertEqual(command[-4:], ["--source", cli.SOURCE + "@" + self.digest,
                                       "--image", "notification-worker:sha-" + "a" * 64])
        self.assertNotIn("--force", command)
        self.assertEqual(self.props["networkRuleBypassOptions"], "None")
        self.ctx.record.assert_called_once()

    def test_abort_while_importing(self):
        self.fail_import = True
        with self.assertRaises(TimeoutError):
            cli._import(self.ctx, self.digest, True)
        self.assertEqual(self.props["networkRuleBypassOptions"], "None")
        self.ctx.record.assert_not_called()

    def test_no_success_until_restored(self):
        self.stuck = True
        with self.assertRaises(cli.OperationError):
            cli._import(self.ctx, self.digest, True)
        self.ctx.record.assert_not_called()

    def test_unsafe_target_or_input(self):
        for obj, key, bad in [(self.tags, "module", "other"), (self.props, "adminUserEnabled", True),
                              (self.props, "networkRuleBypassOptions", "AzureServices"),
                              (self.props, "publicNetworkAccess", "Enabled")]:
            with self.subTest(key=key), patch.dict(obj, {key: bad}), self.assertRaises(cli.OperationError):
                cli._import(self.ctx, self.digest, True)
        with self.assertRaises(cli.OperationError):
            cli._import(self.ctx, "latest", True)
        self.run.assert_not_called()
