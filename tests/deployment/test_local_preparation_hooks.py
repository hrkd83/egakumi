"""azdの各段階を正しい順で実行し、失敗時に止まることを検証する。

偽のCLIとARM transportで事前確認・監視準備・構築後設定・撤去の境界を再現する。秘密の一時入力や保持設定を扱うため、成功系だけでなく中断時の挙動も調べる。
"""
from __future__ import annotations

import copy
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import sys
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from deployment import lifecycle
from deployment.helpers import cleanup, configuration
from deployment.helpers.configuration import normalize_configuration
from tests.support.configuration_fixtures import public_parameters


from tests.support.lifecycle_fixtures import LifecycleFixture, ScriptedTransport, response_policy


class LocalPreparationHookTests(LifecycleFixture, unittest.TestCase):
    """鍵生成を模擬し、基盤hookの順序とAzure前の停止を検査する。"""

    def dependency_command(self, arguments, **kwargs):
        """local PowerShellの依存照合以外を、偽CLIの入口でも許さない。"""
        self.assertEqual(arguments, ["/fixture/pwsh", "-NoLogo", "-NoProfile", "-File",
            str(self.root / "scripts/deployment/helpers/set-app-insights-cap.ps1"), "-CheckDependencies"])
        self.assertEqual(kwargs, {"environment": {"FIXTURE_ONLY": "1"}})
        return {}

    def test_azd_preparation_hook_calls_the_core_entry_point(self):
        """YAMLのhooks直下にある配備前のPython入口を照合する。"""
        path = Path(__file__).resolve().parents[2] / "azure.yaml"
        lines = path.read_text(encoding="utf-8").splitlines()
        headers = [index for index, line in enumerate(lines) if line == "hooks:"]
        self.assertEqual(len(headers), 1, "The azd project must have one root hooks mapping")
        hook_blocks = {}
        active = None
        for line in lines[headers[0] + 1:]:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):
                break
            header = re.fullmatch(r"  ([A-Za-z][A-Za-z0-9_-]*):", line)
            if header:
                active = header.group(1)
                self.assertNotIn(active, hook_blocks, "Duplicate azd hook definitions are ambiguous")
                hook_blocks[active] = []
            elif active is not None:
                hook_blocks[active].append(line)
        self.assertIn("preprovision", hook_blocks)
        fields = {}
        for line in hook_blocks["preprovision"]:
            field = re.fullmatch(r"    (shell|run): (.+)", line)
            if field:
                self.assertNotIn(field.group(1), fields, "A hook setting must not be repeated")
                fields[field.group(1)] = field.group(2)
        self.assertEqual(fields.get("shell"), "sh")
        self.assertEqual(fields.get("run"), "python3 scripts/deployment/lifecycle.py preprovision")

    def test_normal_local_preflight_prepares_isolated_key_after_dependencies(self):
        events = []

        def dependencies(arguments, **kwargs):
            result = self.dependency_command(arguments, **kwargs)
            events.append("dependencies")
            return result

        def prepare(config, root):
            self.assertIs(config, self.config)
            self.assertEqual(root, self.paths.root)
            self.assertEqual(Path(config["management"]["sshPublicKeyFile"]), self.root / ".local/test/secrets/management-ssh.pub")
            self.assertTrue(Path(config["management"]["sshPublicKeyFile"]).is_relative_to(root))
            events.append("ssh")
            return {"created": False}

        with mock.patch.object(lifecycle.shutil, "which", return_value="/fixture/tool"), \
             mock.patch.object(lifecycle, "locate_powershell", return_value="/fixture/pwsh"), \
             mock.patch.object(lifecycle, "powershell_environment", return_value={"FIXTURE_ONLY": "1"}), \
             mock.patch.object(lifecycle, "run", side_effect=dependencies), \
             mock.patch.object(lifecycle, "ensure_management_ssh_key", side_effect=prepare) as key:
            lifecycle.local_preflight(self.config)
        key.assert_called_once_with(self.config, self.paths.root)
        self.assertEqual(events, ["dependencies", "ssh"])
        self.assertEqual(list((self.root / ".local/test/secrets").glob("*")), [])

    def test_environment_or_dependency_failure_never_attempts_key_preparation(self):
        cases = [
            ("environment", {"AZURE_ENV_NAME": "wrong-environment"}, None, None, None),
            ("subscription", {"AZURE_SUBSCRIPTION_ID": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}, None, None, None),
            ("tenant", {"AZURE_TENANT_ID": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}, None, None, None),
            ("az", {}, "az", None, None),
            ("azd", {}, "azd", None, None),
            ("powershell", {}, None, RuntimeError("fixture PowerShell missing"), None),
            ("module", {}, None, None, lifecycle.DeploymentError("fixture module missing")),
        ]
        for label, environment, missing_cli, powershell_error, dependency_error in cases:
            with self.subTest(failure=label), \
                 mock.patch.dict(os.environ, environment, clear=True), \
                 mock.patch.object(lifecycle.shutil, "which", side_effect=lambda command: None if command == missing_cli else "/fixture/tool"), \
                 mock.patch.object(lifecycle, "locate_powershell", return_value="/fixture/pwsh", side_effect=powershell_error), \
                 mock.patch.object(lifecycle, "powershell_environment", return_value={"FIXTURE_ONLY": "1"}), \
                 mock.patch.object(lifecycle, "run", side_effect=dependency_error or self.dependency_command), \
                 mock.patch.object(lifecycle, "ensure_management_ssh_key", return_value={"created": False}) as key:
                with self.assertRaises(lifecycle.DeploymentError):
                    lifecycle.local_preflight(self.config)
                key.assert_not_called()
        self.assertEqual(list((self.root / ".local/test/secrets").glob("*")), [])

    def test_preprovision_prepares_key_with_foundation_params_before_app_registrations(self):
        """SQL管理者グループを指定し、アプリ登録前の基盤準備を行う。"""
        source = self.clone_public_inputs()
        expected_config = configuration.load_configuration(source, foundation_only=True)
        self.assertEqual(expected_config["sqlAdministration"], self.config["sqlAdministration"])
        self.assertEqual(expected_config["credentialProviders"], [])
        events = []

        def prepare(config, root):
            self.assertEqual(config, expected_config)
            self.assertEqual(root, self.paths.root)
            events.append("ssh")
            return {"created": False}

        def azure_boundary(config):
            events.append("azure-boundary")
            raise lifecycle.DeploymentError("fixture stop before Azure")

        def dependencies(arguments, **kwargs):
            result = self.dependency_command(arguments, **kwargs)
            events.append("dependencies")
            return result

        with mock.patch.object(lifecycle.shutil, "which", return_value="/fixture/tool"), \
             mock.patch.object(lifecycle, "locate_powershell", return_value="/fixture/pwsh"), \
             mock.patch.object(lifecycle, "powershell_environment", return_value={"FIXTURE_ONLY": "1"}), \
             mock.patch.object(lifecycle, "run", side_effect=dependencies), \
             mock.patch.object(lifecycle, "ensure_management_ssh_key", side_effect=prepare) as key, \
             mock.patch.object(lifecycle, "load_secret_inputs", side_effect=lambda _: events.append("secret-inputs") or {}), \
             mock.patch.object(lifecycle, "prepare_ingress_secrets", return_value={}), \
             mock.patch.object(lifecycle, "azure_preflight", side_effect=azure_boundary), \
             mock.patch.object(lifecycle, "register_providers") as providers, \
             mock.patch.object(lifecycle, "ArmTransport") as arm, \
             mock.patch.object(lifecycle, "deploy_monitoring") as deploy, \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(lifecycle.main(["preprovision", "--config", str(source)]), 1)
            key.assert_called_once_with(expected_config, self.paths.root)
            providers.assert_not_called()
            arm.assert_not_called()
            deploy.assert_not_called()
        self.assertEqual(events, ["dependencies", "ssh", "azure-boundary"])
        self.assertFalse(self.paths.parameters.exists())
        self.assertEqual(list(self.paths.secrets.glob("*")), [])

    def test_key_preparation_failure_stops_preprovision_before_secret_or_azure_access(self):
        error_output = io.StringIO()
        with mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
             mock.patch.object(lifecycle.shutil, "which", return_value="/fixture/tool"), \
             mock.patch.object(lifecycle, "locate_powershell", return_value="/fixture/pwsh"), \
             mock.patch.object(lifecycle, "powershell_environment", return_value={"FIXTURE_ONLY": "1"}), \
             mock.patch.object(lifecycle, "run", side_effect=self.dependency_command), \
             mock.patch.object(lifecycle, "ensure_management_ssh_key", side_effect=ValueError("fixture SSH preparation failed")) as key, \
             mock.patch.object(lifecycle, "load_secret_inputs") as secrets, \
             mock.patch.object(lifecycle, "prepare_ingress_secrets") as ingress, \
             mock.patch.object(lifecycle, "azure_preflight") as azure, \
             mock.patch.object(lifecycle, "register_providers") as providers, \
             mock.patch.object(lifecycle, "ArmTransport") as arm, \
             mock.patch.object(lifecycle, "deploy_monitoring") as deploy, \
             contextlib.redirect_stderr(error_output):
            self.assertEqual(lifecycle.main(["preprovision"]), 1)
            key.assert_called_once_with(self.config, self.paths.root)
            for downstream in (secrets, ingress, azure, providers, arm, deploy):
                downstream.assert_not_called()
        self.assertIn("fixture SSH preparation failed", error_output.getvalue())
        self.assertFalse(self.paths.parameters.exists())
        self.assertEqual(list((self.root / ".local/test/secrets").glob("*")), [])

    def test_validation_and_input_cleanup_do_not_prepare_resources(self):
        """設定の確認と生成入力の掃除では鍵生成やAzure操作へ進まない。"""
        for command in ("validate", "clear-inputs"):
            with self.subTest(command=command), \
                 mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
                 mock.patch.object(lifecycle, "ensure_management_ssh_key") as key, \
                 mock.patch.object(lifecycle, "azure_preflight") as azure, \
                 mock.patch.object(lifecycle, "ArmTransport") as arm, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(lifecycle.main([command]), 0)
                for preparation in (key, azure, arm):
                    preparation.assert_not_called()
            self.assertEqual(list((self.root / ".local/test/secrets").glob("*")), [])

    def test_empty_bastion_allowlist_stops_validation_and_preprovision(self):
        source = self.clone_public_inputs(bastion=True)
        for module, command, failure in ((configuration, "validate", 2),
                                         (lifecycle, "validate", 1),
                                         (lifecycle, "preprovision", 1)):
            errors = io.StringIO()
            with self.subTest(module=module.__name__, command=command), \
                 mock.patch.object(lifecycle, "preprovision") as provision, \
                 contextlib.redirect_stderr(errors):
                self.assertEqual(module.main([command, "--config", str(source)]), failure)
                provision.assert_not_called()
            self.assertIn("management.bastionAllowedSourceCidrs", errors.getvalue())

    def clone_public_inputs(self, *, app_registrations=False, bastion=False):
        """公開例のコピーへ架空のAzure DNS参照を設定し、利用者の入力から隔離する。"""
        core = Path(__file__).resolve().parents[2]
        source = (self.root / ".local/test/params.local.json").resolve()
        lifecycle.private_parent(source, self.root)
        (self.root / "infra/config").mkdir(parents=True)
        raw = (public_parameters() if app_registrations else
               json.loads((core / "params/dev.example.json").read_text(encoding="utf-8")))
        if not bastion:
            raw["management"]["accessMode"] = "private"
            raw["network"]["subnetPrefixes"].pop("bastion", None)
        raw["environmentName"] = "test"
        for field in ("subscriptionId", "tenantId"):
            raw[field] = self.config[field]
        for field in ("azureDnsSubscriptionId", "azureDnsManagedIdentityResourceId", "azureDnsValidationZoneResourceId", "azureDnsChallengeAliases"):
            raw["certificate"][field] = self.config["certificate"][field]
        raw["services"]["apimInstanceId"] = self.config["services"]["apimInstanceId"]
        raw["sqlAdministration"] = copy.deepcopy(self.config["sqlAdministration"])
        raw["configFile"] = "../../infra/config/dev.json"
        source.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
        (self.root / "infra/config/dev.json").write_bytes((core / "infra/config/dev.json").read_bytes())
        shutil.copytree(core / "infra/config/capacity", self.root / "infra/config/capacity")
        return source

    def test_validate_rejects_reused_ids_and_incomplete_app_registrations(self):
        source = self.clone_public_inputs(app_registrations=True)
        params = json.loads(source.read_text())
        auth = params["gateway"]["authentication"]
        self.assertNotIn("authentication", params["portal"])
        self.assertNotIn("codex", params)
        source.write_text(json.dumps(params))
        with contextlib.redirect_stdout(io.StringIO()) as valid:
            self.assertEqual(lifecycle.main(["validate", "--config", str(source)]), 0)
        self.assertTrue(json.loads(valid.getvalue())["valid"])
        credential = auth["credentialLogin"]["identity"]
        distinct_id = credential["clientId"]
        credential["clientId"] = auth["entra"]["audience"]
        source.write_text(json.dumps(params))
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(lifecycle.main(["validate", "--config", str(source)]), 1)
            self.assertIn("requires a distinct client ID for each application", error.getvalue())
        credential["clientId"] = distinct_id
        auth.pop("credentialLogin")
        params["portal"]["apiAuthentication"] = {"enabled": True}
        source.write_text(json.dumps(params))
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(lifecycle.main(["validate", "--config", str(source)]), 1)
            self.assertIn("gateway.authentication.credentialLogin", error.getvalue())

    def test_invalid_foundation_inputs_stop_before_local_or_azure_changes(self):
        source = self.clone_public_inputs()
        raw = json.loads(source.read_text())
        config_file = self.root / "infra/config/dev.json"
        original_options = config_file.read_bytes()
        cases = ("cloudflare", "route53", "unsupported-mode", "dns-file",
                 "missing-subscription", "zero-subscription", "missing-identity", "invalid-identity",
                 "missing-validation-zone", "missing-portal-alias",
                 "missing-sql-administration", "invalid-dba-group")
        for case in cases:
            changed, options = copy.deepcopy(raw), json.loads(original_options)
            certificate = changed["certificate"]
            if case == "cloudflare": certificate["plugin"] = "Cloudflare"
            elif case == "route53": certificate["plugin"] = "Route53"
            elif case == "unsupported-mode": options["certificate"]["mode"] = "unsupported"
            elif case == "dns-file": certificate["pluginArgumentsFile"] = "./secrets/unsupported-input.json"
            elif case == "missing-subscription": certificate.pop("azureDnsSubscriptionId")
            elif case == "zero-subscription": certificate["azureDnsSubscriptionId"] = "00000000-0000-0000-0000-000000000000"
            elif case == "missing-identity": certificate.pop("azureDnsManagedIdentityResourceId")
            elif case == "invalid-identity": certificate["azureDnsManagedIdentityResourceId"] = "SYNTHETIC_INVALID_DNS_REFERENCE"
            elif case == "missing-validation-zone": certificate.pop("azureDnsValidationZoneResourceId")
            elif case == "missing-portal-alias": certificate["azureDnsChallengeAliases"].pop("portal")
            elif case == "missing-sql-administration": changed.pop("sqlAdministration")
            else: changed["sqlAdministration"]["entraDbaGroupId"] = "invalid-fixture-guid"
            source.write_text(json.dumps(changed))
            config_file.write_text(json.dumps(options))
            before = (source.read_bytes(), source.stat().st_mtime_ns, config_file.read_bytes())
            output = io.StringIO()
            with self.subTest(case=case), contextlib.ExitStack() as stack:
                boundaries = [stack.enter_context(mock.patch.object(lifecycle, name)) for name in (
                    "ensure_management_ssh_key", "load_secret_inputs", "prepare_ingress_secrets",
                    "azure_preflight", "register_providers", "ArmTransport", "deploy_monitoring")]
                input_call = stack.enter_context(mock.patch("builtins.input", side_effect=AssertionError("No input is allowed")))
                stack.enter_context(contextlib.redirect_stdout(output))
                stack.enter_context(contextlib.redirect_stderr(output))
                self.assertEqual(lifecycle.main(["preprovision", "--config", str(source)]), 1)
                for boundary in boundaries: boundary.assert_not_called()
                input_call.assert_not_called()
            if case in ("missing-sql-administration", "invalid-dba-group"):
                self.assertIn("sqlAdministration", output.getvalue())
            self.assertEqual((source.read_bytes(), source.stat().st_mtime_ns, config_file.read_bytes()), before)
            self.assertFalse(self.paths.parameters.exists())
            self.assertEqual(list(self.paths.secrets.glob("*")), [])
            self.assertNotIn("SYNTHETIC_INVALID_DNS_REFERENCE", output.getvalue())


if __name__ == "__main__":
    unittest.main()
