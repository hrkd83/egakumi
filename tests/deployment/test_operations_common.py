"""保守の所有境界、秘密保存、排他、応答不明時の安全停止を確認する。"""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.support.cleanup_fixtures import CleanupFixture, FakeTransport
from tests.support.private_paths import file_link, isolated_environment, write_private
from deployment.helpers.paths import LocalPaths
from deployment.helpers.private_permissions import check_private_permissions
from operations.common import OperationContext, OperationError, poll_delay


class OperationsCommonTests(CleanupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.workspace = LocalPaths(Path(self.temp.name), "test")
        self.workspace.ensure()
        for path, content in ((self.workspace.params, self.raw),
                              (self.workspace.state / "latest.json", self.state)):
            write_private(path, json.dumps(content))
        self.ctx = OperationContext(self.workspace.params, self.configuration,
                                    self.state, self.workspace)

    def test_load_requires_matching_private_inputs_without_authentication(self):
        root = self.workspace.repository
        with isolated_environment():
            for load in (OperationContext.load, OperationContext.for_deployment):
                for source in (self.workspace.params, self.workspace.params.relative_to(root)):
                    with self.subTest(load=load.__name__, absolute=source.is_absolute()):
                        context = load(source, runtime_root=root)
                        self.assertEqual(context.workspace, self.workspace)
                        self.assertEqual(context.config_path, self.workspace.params)
                        self.assertEqual(context.state["apimInstanceId"], "abc123")
                        if load == OperationContext.load:
                            self.assertIsNone(context.transport)
                        else:
                            self.assertIsNone(context.transport.token)

    def test_deployment_allows_missing_state_without_creating_it(self):
        self.ctx.state_path.unlink()
        self.workspace.state.rmdir()
        with isolated_environment():
            context = OperationContext.for_deployment(self.workspace.params, runtime_root=self.workspace.repository)
            self.assertEqual(context.workspace, self.workspace)
            self.assertFalse(self.workspace.state.exists())
            with self.assertRaises(OperationError):
                OperationContext.load(self.workspace.params, runtime_root=self.workspace.repository)

    def test_unselected_inputs_are_refused_before_reading_configuration(self):
        root = self.workspace.repository
        with tempfile.TemporaryDirectory() as external, isolated_environment():
            outside = LocalPaths(Path(external), "test")
            outside.ensure()
            for target in (outside.params, root / ".azure/params.local.json", root / "public.json",
                           self.workspace.root / "other.json", self.workspace.state / "params.local.json"):
                write_private(target, json.dumps(self.raw))
                for load in (OperationContext.load, OperationContext.for_deployment):
                    with self.subTest(load=load.__name__, target=target.parent.name), \
                            mock.patch.object(Path, "read_text", side_effect=AssertionError("unexpected read")), \
                            self.assertRaises(OperationError):
                        load(target, runtime_root=root)

    def test_configuration_must_match_environment_directory_and_selection(self):
        root = self.workspace.repository
        other = LocalPaths(root, "beta")
        other.ensure()
        write_private(other.params, json.dumps(self.raw))
        with isolated_environment():
            with self.assertRaises(OperationError):
                OperationContext.for_deployment(other.params, runtime_root=root)
            os.environ["AZURE_ENV_NAME"] = "beta"
            with self.assertRaises(OperationError):
                OperationContext.load(self.workspace.params, runtime_root=root)

    def test_mismatched_state_stops_before_authentication(self):
        state = copy.deepcopy(self.state)
        state["apimInstanceId"] = "other1"
        self.ctx.save_private(self.ctx.state_path, state, overwrite=True)
        with isolated_environment(), mock.patch("operations.common.ArmTransport") as transport:
            with self.assertRaises(OperationError):
                OperationContext.load(self.workspace.params, runtime_root=self.workspace.repository)
            transport.assert_not_called()

    def test_unprotected_parent_blocks_both_entry_points(self):
        def configure(folder, *, protected):
            if os.name == "nt":
                # 匿名ユーザーへの拒否規則で、アクセス権を広げずに非標準のDACLを作る。
                executable = Path(os.environ["SystemRoot"]) / "System32/icacls.exe"
                action = ["/remove:d", "*S-1-5-7"] if protected else ["/deny", "*S-1-5-7:(R)"]
                result = subprocess.run([executable, str(folder), *action], capture_output=True,
                                        timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 0, "Synthetic directory ACL update failed")
            else:
                folder.chmod(0o700 if protected else 0o755)

        for folder in (self.workspace.state, self.workspace.root, self.workspace.root.parent):
            with self.subTest(folder=folder.name), isolated_environment():
                configure(folder, protected=False)
                try:
                    for load in (OperationContext.load, OperationContext.for_deployment):
                        with self.assertRaises(OperationError):
                            load(self.workspace.params, runtime_root=self.workspace.repository)
                finally:
                    configure(folder, protected=True)
                check_private_permissions(folder, directory=True)

    def test_unsafe_parameters_and_state_cannot_be_read_or_replaced(self):
        for target in (self.ctx.state_path, self.workspace.params):
            with self.subTest(target=target.name), isolated_environment():
                original = target.read_text(encoding="utf-8")
                target.unlink()
                # Windowsでは保護された個別DACLがない継承ファイルを使用する。
                target.write_text(original, encoding="utf-8")
                if os.name != "nt":
                    target.chmod(0o644)
                read_text = Path.read_text
                def guarded_read(path, *args, **kwargs):
                    self.assertNotEqual(path, target, "Unprotected input must not be read")
                    return read_text(path, *args, **kwargs)
                with mock.patch.object(Path, "read_text", guarded_read):
                    for load in (OperationContext.load, OperationContext.for_deployment):
                        with self.assertRaises(OperationError):
                            load(self.workspace.params, runtime_root=self.workspace.repository)
                with self.assertRaises(OperationError):
                    self.ctx.save_private(target, "replacement", overwrite=True)
                self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_retired_instance_stops_before_operations(self):
        with isolated_environment(), \
                mock.patch("operations.common.assert_current_instance", side_effect=ValueError("retired")), \
                mock.patch("operations.common.ArmTransport") as transport:
            with self.assertRaises(OperationError):
                OperationContext.load(self.workspace.params, runtime_root=self.workspace.repository)
            transport.assert_not_called()

    def test_text_and_json_are_private_and_never_overwrite_existing_by_default(self):
        text_path = self.workspace.secrets / "operation-value.txt"
        record = self.workspace.state / "operations/result.json"
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.ctx.save_private(text_path, "SYNTHETIC_PRIVATE_VALUE\n")
            self.ctx.save_private(record, {"status": "planned"})
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(text_path.read_text(), "SYNTHETIC_PRIVATE_VALUE\n")
        for path in (text_path, record):
            check_private_permissions(path)
            check_private_permissions(path.parent, directory=True)
        with self.assertRaises(OperationError):
            self.ctx.save_private(text_path, "replacement")
        self.assertEqual(text_path.read_text(), "SYNTHETIC_PRIVATE_VALUE\n")

    def test_outputs_cannot_escape_the_environment_or_follow_links(self):
        target = self.workspace.secrets / "linked.txt"
        public = self.workspace.repository / "public.txt"
        public.write_text("original")
        with file_link(target, public) as linked:
            for path in (public, linked, self.workspace.root.parent / "other/value.json"):
                with self.subTest(path=path), self.assertRaises(OperationError):
                    self.ctx.save_private(path, "replacement", overwrite=True)
        self.assertEqual(public.read_text(), "original")

    def test_failed_atomic_save_leaves_no_partial_value(self):
        target = self.workspace.secrets / "new.txt"
        with mock.patch("operations.common.os.link", side_effect=OSError("fixture")):
            with self.assertRaises(OperationError):
                self.ctx.save_private(target, "SYNTHETIC_PRIVATE_VALUE")
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.glob(".operation-*")), [])

    def test_record_rejects_secret_fields_and_keeps_multiple_operation_results(self):
        for field in ("secretText", "providerSecrets", "primaryKey", "accessToken"):
            with self.assertRaises(OperationError):
                self.ctx.record("sample", {"nested": [{field: "private"}]})
        first = self.ctx.record("sample", {"status": "planned"})
        second = self.ctx.record("sample", {"status": "complete"})
        self.assertNotEqual(first, second)
        self.assertTrue(first.exists() and second.exists())

    def test_other_subscription_group_url_or_query_is_rejected_before_transport(self):
        resource = self.state["serviceResourceIds"]["apim"]
        self.ctx.transport = mock.Mock()
        for invalid in (resource.replace(self.configuration["subscriptionId"], "other"),
                        resource.replace(self.configuration["resourceGroupNames"]["svc"], "other"),
                        "https://management.azure.com" + resource, resource + "?other=1",
                        resource + "/../other", resource + "/%2Fother"):
            with self.subTest(path=invalid), self.assertRaises(OperationError):
                self.ctx.request("DELETE", invalid, "2024-05-01")
        self.ctx.transport.request.assert_not_called()

    def test_resource_verification_requires_owned_group_and_exact_identity(self):
        resource = self.state["serviceResourceIds"]["apim"]
        group = self.svc_rg
        valid = {"id": resource, "type": "Microsoft.ApiManagement/service"}
        tags = {"azd-product": self.configuration["productName"], "azd-env-name": "test", "module": "svc"}
        for failure in (None, "group", "module", "resource", "type"):
            transport = FakeTransport({group: {"id": group, "tags": dict(tags)}, resource: dict(valid)})
            if failure == "group": transport.resources[group]["tags"]["azd-env-name"] = "other"
            if failure == "module": transport.resources[group]["tags"]["module"] = "nw"
            if failure == "resource": transport.resources[resource]["id"] += "-other"
            if failure == "type": transport.resources[resource]["type"] = "other"
            self.ctx.transport = transport
            if failure:
                with self.assertRaises(OperationError):
                    self.ctx.verify_resource(resource, "2024-05-01", valid["type"])
            else:
                self.assertEqual(self.ctx.verify_resource(resource, "2024-05-01", valid["type"]), valid)
            self.assertTrue(all(call["method"] == "GET" for call in transport.calls))

    def test_same_environment_operation_lock_is_exclusive_and_recovers(self):
        with self.ctx.locked():
            with self.assertRaises(OperationError):
                with self.ctx.locked():
                    self.fail("A second operation acquired the same lock")
        with self.ctx.locked():
            pass

    def test_polling_respects_numeric_hints_and_rejects_ambiguous_values(self):
        self.assertEqual(poll_delay({}), 5)
        self.assertEqual(poll_delay({"headers": {"retry-after": "120"}}), 120)
        self.assertEqual(poll_delay({"headers": {"Retry-After": "0003"}}), 5)
        self.assertEqual(poll_delay({"headers": {"Retry-After": "9" * 5000}}), float("inf"))
        for headers in ({"Retry-After": "-1"}, {"Retry-After": "invalid"},
                        {"Retry-After": "3", "retry-after": "3"}, {"Retry-After": None}):
            with self.subTest(headers=headers), self.assertRaises(OperationError):
                poll_delay({"headers": headers})

    def test_cli_never_prints_or_replays_failed_or_timed_out_secret_output(self):
        for result in (subprocess.CompletedProcess(["fixture"], 1, "PRIVATE_STDOUT", "PRIVATE_STDERR"),
                       subprocess.TimeoutExpired(["fixture"], 1, output="PRIVATE_STDOUT")):
            with self.subTest(result=type(result).__name__):
                output = io.StringIO()
                with mock.patch("operations.common.subprocess.run", side_effect=result if isinstance(result, Exception) else None,
                                return_value=result) as run, \
                        contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    with self.assertRaises(OperationError) as caught:
                        self.ctx.run_cli(["fixture"])
                self.assertNotIn("PRIVATE", str(caught.exception))
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(run.call_count, 1)

    def test_cli_disables_internal_response_file_logging_for_all_children(self):
        completed = subprocess.CompletedProcess(["fixture"], 0, "PRIVATE_RESPONSE", "")
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"AZURE_LOGGING_ENABLE_LOG_FILE": "true"}), \
                mock.patch("operations.common.subprocess.run", return_value=completed) as run, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(self.ctx.run_cli(["fixture"]), "PRIVATE_RESPONSE")
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(run.call_args.kwargs["env"]["AZURE_LOGGING_ENABLE_LOG_FILE"], "false")
        self.assertEqual(run.call_args.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")

    def test_arm_authentication_cli_inherits_file_log_suppression(self):
        transport = mock.Mock()
        resource = self.state["serviceResourceIds"]["apim"]
        with mock.patch.dict(os.environ, {"AZURE_LOGGING_ENABLE_LOG_FILE": "true"}), \
                mock.patch("operations.common.ArmTransport", return_value=transport) as factory:
            self.ctx.request("GET", resource, "2024-05-01")
            self.assertEqual(os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"], "false")
            factory.assert_called_once_with(self.ctx.config)


if __name__ == "__main__":
    unittest.main()
