"""合成の非公開レジストリで所有、固定した取り込み元、例外の回収を確認する。"""
import io
import json
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from operations import import_notification_image as cli


class NotificationImportTests(unittest.TestCase):
    def setUp(self):
        self.digest = cli.IMAGE_DIGEST
        self.assertRegex(self.digest, r"^sha256:[0-9a-f]{64}$")
        self.ctx = Mock()
        self.ctx.workspace.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ctx.output_path.side_effect = lambda path: path
        self.ctx.locked.return_value = nullcontext()
        self.ctx.config = {
            "resourceGroupNames": {"svc": "rg-test-egakumi-svc"},
            "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "resourceStem": "test-egakumi",
            "productName": "egakumi", "environmentName": "test",
            "monitoring": {"notificationSettings": {"phase": "link"}},
        }
        self.props = {"networkRuleBypassOptions": "None", "networkRuleBypassAllowedForTasks": False,
                      "publicNetworkAccess": "Disabled", "adminUserEnabled": False, "anonymousPullEnabled": False,
                      "provisioningState": "Succeeded", "loginServer": "crtestegakumiapp" + ".azurecr.io"}
        self.tags = {"azd-product": "egakumi", "azd-env-name": "test", "module": "svc"}
        self.props["creationDate"] = "2024-01-01T00:00:00Z"
        self.registry = ("/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-test-egakumi-svc"
                         "/providers/Microsoft.ContainerRegistry/registries/crtestegakumiapp")
        self.ctx.verify_resource.return_value = {"id": self.registry, "tags": self.tags, "properties": self.props}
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
        self.assertEqual(cli.ensure(self.ctx, execute=False), "import")
        self.run.assert_not_called()
        self.assertEqual(cli.ensure(self.ctx, execute=True), "imported")
        self.assertEqual(self.run.call_count, 3)
        command = self.run.call_args_list[1].args[0]
        self.assertEqual(command[-4:-1], ["--source", cli.SOURCE + "@" + self.digest, "--image"])
        self.assertRegex(command[-1], r"^notification-worker:sha-" + self.digest[7:] + r"-[0-9a-f]{32}$")
        self.assertNotIn("--force", command)
        self.assertEqual(self.props["networkRuleBypassOptions"], "None")
        self.ctx.record.assert_called_once()
        self.assertEqual(self.ctx.record.call_args.args[1]["tag"], command[-1])

    def test_recover_without_overwriting_an_unrecorded_or_legacy_import(self):
        folder = self.ctx.workspace.state / "operations"
        folder.mkdir()
        legacy = {"kind": "notification-image-import", "digest": self.digest, "status": "imported", "bypass": "None"}
        (folder / "legacy-notification-image-import.json").write_text(json.dumps(legacy), encoding="utf-8")
        self.ctx.record.side_effect = [OSError("interrupted"), None]
        with self.assertRaises(OSError):
            cli.ensure(self.ctx, execute=True)
        self.assertEqual(self.props["networkRuleBypassOptions"], "None")
        self.assertEqual(cli.ensure(self.ctx, execute=True), "imported")
        attempts = [c.args[0] for c in self.run.call_args_list if c.args[0][2] == "import"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len({c[-1] for c in attempts} | {"notification-worker:sha-" + self.digest[7:]}), 3)
        for cmd in attempts:
            self.assertNotIn("--force", cmd)
            self.assertEqual(cmd[-3], cli.SOURCE + "@" + self.digest)

    def test_reuse_needs_a_successful_import_into_this_registry_generation(self):
        cli.ensure(self.ctx, execute=True)
        kind, payload = self.ctx.record.call_args.args
        self.assertEqual(kind, "notification-image-import")
        self.assertEqual(payload["registryGeneration"]["resourceId"], self.registry.casefold())
        folder = self.ctx.workspace.state / "operations"
        folder.mkdir()
        path = folder / "synthetic-notification-image-import.json"
        path.write_text(json.dumps({"kind": kind, **payload}), encoding="utf-8")
        self.run.reset_mock()
        for execute in (False, True):
            self.assertEqual(cli.ensure(self.ctx, execute=execute), "reuse")
        with patch.dict(self.props, creationDate="2025-01-01T00:00:00Z"):
            self.assertEqual(cli.ensure(self.ctx, execute=False), "import")
        for difference in ({"registryGeneration": None}, {"repository": "other"}, {"digest": "sha256:" + "f" * 64},
                           {"bypass": "AzureServices"}, {"status": "failed"}):
            path.write_text(json.dumps({"kind": kind, **payload, **difference}), encoding="utf-8")
            self.assertEqual(cli.ensure(self.ctx, execute=False), "import")
        self.run.assert_not_called()

    def test_previous_deployment_cannot_prove_reuse_after_registry_recreation(self):
        self.assertEqual(cli.ensure(self.ctx, execute=True, deployed_at="2024-01-01T02:00:00+00:00"), "reuse")
        self.assertEqual(cli.ensure(self.ctx, execute=False, deployed_at="2024-01-01T01:00:00+09:00"), "import")
        self.run.assert_not_called()

    def test_restore_missing_image_uses_fixed_digest_without_overwrite(self):
        with patch.object(cli.OperationContext, "load", return_value=self.ctx), \
                patch.object(cli, "_recorded", return_value=True), redirect_stdout(io.StringIO()) as output:
            args = ["--config", "example.json", "--restore"]
            self.assertEqual(cli.main(args), 0)
            self.run.assert_not_called()
            self.assertEqual(cli.main([*args, "--execute"]), 0)
        results = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["status"] for row in results], ["import", "imported"])
        self.assertTrue(all(row["imageDigest"] == self.digest for row in results))
        self.assertNotIn("--force", self.run.call_args_list[1].args[0])

    def test_abort_while_importing(self):
        self.fail_import = True
        with self.assertRaises(TimeoutError):
            cli.ensure(self.ctx, execute=True)
        self.assertEqual(self.props["networkRuleBypassOptions"], "None")
        self.ctx.record.assert_not_called()

    def test_no_success_until_restored(self):
        self.stuck = True
        with self.assertRaises(cli.OperationError):
            cli.ensure(self.ctx, execute=True)
        self.ctx.record.assert_not_called()

    def test_unsafe_target_or_input(self):
        for obj, key, bad in [(self.tags, "module", "other"), (self.props, "adminUserEnabled", True),
                              (self.props, "networkRuleBypassOptions", "AzureServices"),
                              (self.props, "publicNetworkAccess", "Enabled")]:
            with self.subTest(key=key), patch.dict(obj, {key: bad}), self.assertRaises(cli.OperationError):
                cli.ensure(self.ctx, execute=True)
        with patch.object(cli, "IMAGE_DIGEST", "latest"), self.assertRaises(cli.OperationError):
            cli.ensure(self.ctx, execute=True)
        self.run.assert_not_called()
