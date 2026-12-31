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

    def test_validation_and_input_cleanup_do_not_prepare_resources(self):
        """設定の確認と生成入力の掃除では初期資格情報の生成やAzure操作へ進まない。"""
        for command in ("validate", "clear-inputs"):
            with self.subTest(command=command), \
                 mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
                 mock.patch.object(lifecycle, "_prepare_windows_bootstrap") as key, \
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
        if not app_registrations:
            raw.pop("constructionAccess")
        if not bastion:
            raw["management"].update(accessMode="private", rdpSourceCidrs=["192.0.2.8/32"])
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
        catalog = self.root / "apps/foundry/models.json"
        catalog.parent.mkdir(parents=True)
        shutil.copyfile(core / "apps/foundry/models.json", catalog)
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
        result = json.loads(valid.getvalue())
        self.assertTrue(result["valid"])
        self.assertEqual(result["subnets"]["agw"], {
            "name": "AppGatewaySubnet",
            "addressPrefix": params["network"]["subnetPrefixes"]["agw"],
        })
        self.assertNotIn("bastion", result["subnets"])
        self.assertEqual(result["subnets"]["inspection"]["name"], "FirewallCaJobSubnet")
        self.assertEqual(result["subnets"]["relay"]["name"], "AuditRelaySubnet")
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
                    "_prepare_windows_bootstrap", "load_secret_inputs", "prepare_ingress_secrets",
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
