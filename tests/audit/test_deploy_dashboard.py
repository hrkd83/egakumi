"""合成した ARM 応答だけで、監視ダッシュボードの計画、更新、再実行を検証する。"""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from deployment import deploy_dashboard as release
from deployment.helpers.paths import private_parent
from deployment.helpers.private_permissions import protect_new_path


CONFIG = {
    "environmentName": "test", "resourceStem": "test-demo",
    "subscriptionId": str(UUID(int=1)), "tenantId": str(UUID(int=2)),
    "resourceGroupNames": {"monitor": "rg-test-demo-monitor"},
}
CHILD = release.board_id(CONFIG) + "/dashboardDefinitions/default"
PATH = CHILD + "?api-version=2025-09-01-preview"
ABSENT = {"statusCode": 404, "body": {"error": {"code": "ResourceNotFound"}}}


def dashboard():
    return {
        "title": "dash-test-demo-health",
        "layout": {"spec": {"tabs": [{"title": "全体概要"}]}},
        "elements": {
            "diagram": {"spec": {
                "id": 1, "title": "稼働状況",
                "data": {"spec": {"queries": [{"refId": "A"}, {"refId": "B"}]}},
                "vizConfig": {"kind": "VizConfig", "group": "canvas", "spec": {"options": {
                    "root": {"elements": [{"connections": [{"target": "gateway"}]}]}
                }}},
            }},
            "guide": {"spec": {"id": 2, "title": "説明"}},
        },
    }


def existing(model, etag=None):
    return {
        "statusCode": 200, "headers": {"ETag": etag} if etag else {},
        "body": {
            "name": "default", "type": "Microsoft.Dashboard/dashboards/dashboardDefinitions",
            "id": CHILD, "properties": {"serializedData": json.dumps(model)},
        },
    }


class DashboardDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.model = dashboard()
        self.discover = self.enterContext(patch.object(release, "discover"))
        self.build = self.enterContext(patch.object(release, "build_dashboard", return_value=self.model))
        self.arm = Mock()

    def deploy(self, responses, *, execute=False):
        self.arm.reset_mock()
        self.arm.request.side_effect = responses
        return release.deploy(CONFIG, self.arm, execute=execute)

    def methods(self):
        return [call.args[0] for call in self.arm.request.call_args_list]

    def test_plans_create_update_or_no_change_using_only_reads(self):
        for before, action in ((ABSENT, "create"), (existing({"title": "前回"}), "update"),
                               (existing(self.model), "unchanged")):
            with self.subTest(action=action):
                self.assertEqual(self.deploy([before]), {
                    "status": "planned", "action": action, "tabs": 1, "panels": 2, "queries": 2,
                })
                self.arm.request.assert_called_once_with("GET", PATH)
                self.discover.assert_called_with(CONFIG, self.arm)
                self.build.assert_called_with(CONFIG, self.discover.return_value)

    def test_write_only_default_child_then_read_back_and_skip_repeat(self):
        for before, result, action, headers in (
            (ABSENT, 201, "create", {"If-None-Match": "*"}),
            (existing({"title": "前回"}, '"v1"'), 200, "update", {"If-Match": '"v1"'}),
            (existing({"title": "前回"}), 200, "update", None),
        ):
            with self.subTest(action=action, headers=headers):
                after = existing(self.model)
                report = self.deploy([before, before, {"statusCode": result}, after], execute=True)
                self.assertEqual((report["status"], report["action"]), ("verified", action))
                self.assertEqual(self.methods(), ["GET", "GET", "PUT", "GET"])
                for call in self.arm.request.call_args_list:
                    self.assertEqual(call.args[1], PATH)
                put = self.arm.request.call_args_list[2]
                self.assertEqual(put.kwargs["headers"], headers)
                self.assertEqual(set(put.args[2]), {"properties"})
                props = put.args[2]["properties"]
                self.assertEqual(set(props), {"serializedData"})
                self.assertEqual(json.loads(props["serializedData"]), self.model)
                report = self.deploy([after], execute=True)
                self.assertEqual((report["status"], report["action"]), ("verified", "unchanged"))
                self.assertEqual(self.methods(), ["GET"])

    def test_ignore_only_generated_metadata_and_original_canvas_coordinates(self):
        remote = dict(reversed(list(deepcopy(self.model).items())))
        remote.update(id=3, uid="fixture", version=8)
        spec = remote["elements"]["diagram"]["spec"]
        root = spec["vizConfig"]["spec"]["options"]["root"]
        edge = root["elements"][0]["connections"][0]
        edge.update(sourceOriginal={"x": 10}, targetOriginal={"x": 20})
        self.assertEqual(self.deploy([existing(remote)])["action"], "unchanged")
        for node, key, value in (
            (remote, "title", "別の題名"), (spec, "id", 4), (spec, "title", "別の項目"),
            (spec, "uid", "changed"), (spec, "version", 8), (edge, "target", "other"),
            (spec["data"]["spec"], "queries", [{"refId": "A"}]),
            (spec, "connections", [{"sourceOriginal": {"x": 10}}]),
        ):
            with self.subTest(key=key), patch.dict(node, {key: value}):
                self.assertEqual(self.deploy([existing(remote)])["action"], "update")

    def test_concurrent_creation_deletion_or_edit_prevents_put(self):
        old = existing({"title": "既存"}, '"v1"')
        for before, changed in ((ABSENT, old), (old, ABSENT), (old, existing({"title": "新規"})),
                                (old, existing({"title": "既存"}, '"v2"'))):
            with self.subTest(before=before, changed=changed), self.assertRaises(release.DashboardError):
                self.deploy([before, changed], execute=True)
            self.assertEqual(self.methods(), ["GET", "GET"])

    def test_wrong_scope_failed_or_unreadable_get_is_never_an_empty_dashboard(self):
        cases = [{"statusCode": 403}, {"statusCode": 404},
                 {"statusCode": 404, "body": {"error": {"code": "ParentResourceNotFound"}}}]
        for key, value in (("id", CHILD + "-other"), ("type", "other"), ("name", "other"),
                           ("properties", {"serializedData": "[]"}),
                           ("properties", {"serializedData": "{"}),
                           ("properties", {"provisioningState": "Failed"})):
            response = existing(self.model)
            response["body"][key] = value
            cases.append(response)
        for case in cases:
            with self.subTest(case=case), self.assertRaises(release.DashboardError):
                self.deploy([case], execute=True)
            self.assertEqual(self.methods(), ["GET"])

    def test_failed_put_or_mismatched_readback_is_not_retried(self):
        for outcomes in ([{"statusCode": 412}], [TimeoutError()], [{"statusCode": 201}, ABSENT],
                         [{"statusCode": 200}, existing({"title": "別の画面"})]):
            with self.subTest(outcomes=outcomes), self.assertRaises((release.DashboardError, TimeoutError)):
                self.deploy([ABSENT, ABSENT, *outcomes], execute=True)
            self.assertEqual(self.methods().count("PUT"), 1)

    def test_discovery_failure_or_empty_definition_never_writes(self):
        self.discover.side_effect = release.DashboardResourceError("監視対象を照合できません。")
        with self.assertRaises(release.DashboardResourceError):
            self.deploy([], execute=True)
        self.arm.request.assert_not_called()
        self.discover.side_effect = None
        with patch.dict(self.model, title="other"), self.assertRaises(release.DashboardError):
            self.deploy([ABSENT], execute=True)
        self.assertEqual(self.methods(), ["GET"])
        self.model["elements"].clear()
        with self.assertRaises(release.DashboardError):
            self.deploy([ABSENT], execute=True)
        self.assertEqual(self.methods(), ["GET"])


class DashboardCliTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(release, "REPOSITORY", root))
        self.enterContext(patch.dict(os.environ, {}, clear=False))
        for name in ("AZURE_ENV_NAME", "AZURE_SUBSCRIPTION_ID", "AZURE_TENANT_ID", "EGAKUMI_ARM_PARAMETERS_FILE"):
            os.environ.pop(name, None)
        self.workspace = release.LocalPaths(root, "test")
        self.path = private_parent(self.workspace.params, root)
        self.path.touch()
        protect_new_path(self.path)
        self.source = self.enterContext(patch.object(release, "load_configuration", return_value=CONFIG))
        self.enterContext(patch.object(release, "assert_current_instance"))
        self.account = self.enterContext(patch.object(release, "azure_preflight"))
        self.transport = self.enterContext(patch.object(release, "ArmTransport"))
        self.deploy = self.enterContext(patch.object(release, "deploy", return_value={"action": "unchanged"}))

    def invoke(self, *flags, path=None):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = release.main(["--config", str(path or self.path), *flags])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_plan_and_execute_require_the_selected_environment_lock_and_account(self):
        for flags in ([], ["--execute"]):
            with self.subTest(flags=flags):
                with release.lock_environment(self.workspace):
                    self.assertEqual(self.invoke(*flags)[0], 1)
                self.account.assert_not_called()
                self.transport.assert_not_called()
                self.assertEqual(self.invoke(*flags), (0, '{"action": "unchanged"}\n', ""))
                self.account.assert_called_once_with(CONFIG)
                self.deploy.assert_called_with(CONFIG, self.transport.return_value, execute=bool(flags))
                self.account.reset_mock()
                self.transport.reset_mock()
        self.assertFalse(self.workspace.state.exists())

    def test_refuse_unselected_inputs_and_invalid_account_without_displaying_values(self):
        self.assertEqual(self.invoke(path=self.path.with_name("other.json"))[0], 1)
        self.source.assert_not_called()
        with patch.dict(os.environ, {"AZURE_ENV_NAME": "diff"}):
            self.assertEqual(self.invoke("--execute")[0], 1)
        self.source.return_value = {**CONFIG, "environmentName": "diff"}
        self.assertEqual(self.invoke("--execute")[0], 1)
        self.account.assert_not_called()
        self.source.return_value = CONFIG
        self.account.side_effect = RuntimeError("fixture-private")
        code, output, error = self.invoke("--execute")
        self.assertEqual((code, output), (1, ""))
        self.assertNotIn("fixture-private", error)
        self.transport.assert_not_called()
        self.deploy.assert_not_called()

    def test_suppress_external_exception_and_reject_abbreviated_execution_option(self):
        self.deploy.side_effect = RuntimeError("fixture-private")
        code, output, error = self.invoke("--execute")
        self.assertEqual((code, output), (1, ""))
        self.assertNotIn("fixture-private", error)
        stderr = StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(stderr):
            release.main(["--config", str(self.path), "--exec", "fixture-private"])
        self.assertNotIn("fixture-private", stderr.getvalue())
        self.deploy.assert_called_once()

    def test_fixed_message_identifies_the_failed_prerequisite(self):
        self.deploy.side_effect = release.DashboardResourceError("監視対象を照合できません。")
        self.assertEqual(self.invoke(), (1, "", "監視対象を照合できません。\n"))
