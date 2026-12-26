"""環境別運用領域の分離、上書き防止、権限とbridge準備の失敗時回収を検証する。"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from deployment import lifecycle
from deployment.helpers.azd_parameters import complete_arm_parameters
from deployment.helpers.paths import LocalPaths, configuration_path, local_paths, private_output, private_parent
from deployment.helpers.powershell_runtime import locate_powershell
from deployment.helpers.private_permissions import check_private_permissions
from deployment.helpers.configuration import (
    load_configuration, load_configuration_source, normalize_configuration, require_bastion_client_sources,
)
from tests.support.configuration_fixtures import fixture, public_parameters
from setup import prepare_local_environment


def _isolated_environment():
    """Windowsでは実際のACL検査に必要なPowerShellだけを明示して環境を隔離する。"""
    values = {}
    if os.name == "nt":
        values.update(WORKFORCE_PWSH=locate_powershell(), SystemRoot=os.environ["SystemRoot"])
    return mock.patch.dict(os.environ, values, clear=True)


@contextmanager
def _directory_link(link, target):
    """Windowsでシンボリックリンクの特権がない場合も実際の再解析ポイントで検査する。"""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if os.name != "nt" or error.winerror != 1314:
            raise
        env = dict(os.environ, EGAKUMI_TEST_LINK=str(link), EGAKUMI_TEST_TARGET=str(target))
        result = subprocess.run(
            [locate_powershell(), "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:EGAKUMI_TEST_LINK "
             "-Value $env:EGAKUMI_TEST_TARGET -ErrorAction Stop | Out-Null"],
            env=env, capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode:
            raise AssertionError("Synthetic junction creation failed")
        remove = link.rmdir
    else:
        remove = link.unlink
    try:
        yield
    finally:
        remove()


class LocalPathsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.environment = _isolated_environment()
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_environments_have_independent_state_secrets_and_generated_inputs(self):
        for name in ("alfa", "beta"):
            paths = LocalPaths(self.root, name)
            paths.ensure()
            target = private_parent(paths.state / "latest.json", self.root)
            target.write_text(name)
            self.assertEqual(target.read_text(), name)
            for folder in (self.root / ".local", paths.root, paths.secrets, paths.state, paths.parameters.parent):
                if os.name == "nt":
                    check_private_permissions(folder, directory=True)
                else:
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertNotEqual(LocalPaths(self.root, "alfa").parameters, LocalPaths(self.root, "beta").parameters)
        with self.assertRaises(ValueError):
            LocalPaths(self.root, "alfa").checked(LocalPaths(self.root, "beta").state / "latest.json")

    def test_private_files_cannot_be_created_in_public_or_legacy_directories(self):
        for relative in ("params/test.local.json", "secrets/key", ".state/latest.json", "infra/main.parameters.json", "output/report.json"):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                private_parent(self.root / relative, self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_runtime_roots_and_nested_paths_cannot_be_symlinks(self):
        other = self.root / "other"
        other.mkdir()
        with _directory_link(self.root / ".local", other):
            with self.assertRaises(ValueError):
                LocalPaths(self.root, "test")
        paths = LocalPaths(self.root, "test")
        paths.ensure()
        with _directory_link(paths.state / "linked", other):
            with self.assertRaises(ValueError):
                paths.checked(paths.state / "linked" / "file.json")
        self.assertEqual(list(other.iterdir()), [])

    def test_explicit_external_outputs_are_allowed_but_external_links_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            external = Path(directory).resolve()
            target = external / "runtime-output.json"
            self.assertEqual(private_output(target, self.root), target)
            with _directory_link(external / "linked", self.root):
                with self.assertRaises(ValueError):
                    private_output(external / "linked/.local/alfa/runtime-output.json", self.root)

    @unittest.skipUnless(sys.platform == "darwin" and Path("/tmp").is_symlink()
                         and Path("/tmp").resolve() == Path("/private/tmp"),
                         "Requires the macOS system temporary-directory alias")
    def test_system_alias_is_resolved_before_classifying_the_checkout_boundary(self):
        with tempfile.TemporaryDirectory(dir="/private/tmp") as directory:
            root = Path(directory).resolve() / "checkout"
            root.mkdir()
            alias = Path("/tmp") / root.relative_to("/private/tmp")
            for relative in ("config/runtime-output.json", "infra/main.parameters.json"):
                with self.subTest(relative=relative), self.assertRaises(ValueError):
                    private_output(alias / relative, root)
            target = root / ".local/alfa/runtime-output.json"
            self.assertEqual(private_output(alias / ".local/alfa/runtime-output.json", root), target)
            self.assertEqual(list(root.iterdir()), [])

    def test_environment_names_cannot_escape_the_private_root(self):
        for value in ("", "../test", "test/other", "Test", "-test", "a" * 5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                LocalPaths(self.root, value)

    def test_selection_mismatch_fails_without_writing_any_state(self):
        config = {"environmentName": "test", "subscriptionId": "11111111-1111-1111-1111-111111111111", "tenantId": "22222222-2222-2222-2222-222222222222"}
        paths = local_paths(config, self.root)
        for variable, value in (("AZURE_ENV_NAME", "other"), ("AZURE_SUBSCRIPTION_ID", "other"),
                                ("AZURE_TENANT_ID", "other"),
                                ("EGAKUMI_ARM_PARAMETERS_FILE", ".local/other/generated/main.parameters.json")):
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: value}, clear=True), self.assertRaises(ValueError):
                paths.check_selection(config)
        self.assertFalse((self.root / ".local").exists())

    def test_configuration_selection_has_no_implicit_test_environment(self):
        with self.assertRaises(ValueError):
            configuration_path(self.root)
        with mock.patch.dict(os.environ, {"AZURE_ENV_NAME": "alfa"}):
            self.assertEqual(configuration_path(self.root), LocalPaths(self.root, "alfa").params)
        path = private_parent(self.root / ".azure/config.json", self.root)
        path.write_text(json.dumps({"defaultEnvironment": "beta"}))
        self.assertEqual(configuration_path(self.root), LocalPaths(self.root, "beta").params)


def _copy_preparation_inputs(root):
    source = Path(__file__).resolve().parents[3]
    shutil.copytree(source / "params", root / "params")
    shutil.copytree(source / "infra/config", root / "infra/config")
    catalog = root / "apps/foundry/models.json"
    catalog.parent.mkdir(parents=True)
    shutil.copyfile(source / "apps/foundry/models.json", catalog)


class NotificationPreparationTests(unittest.TestCase):
    """WindowsのACL検査に必要なPowerShellの実行環境を保って公開ひな型を検査する。"""

    def test_notification_and_root_rotation_defaults_and_repeated_preparation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            _copy_preparation_inputs(root)
            for profile, domain in (("dev", "alerts.dev.example.com"), ("stg", "alerts.stg.example.com"),
                                    ("prod", "alerts.example.com")):
                with self.subTest(profile=profile):
                    self.check_profile(root, profile, domain)

    def check_profile(self, root, profile, domain):
        with mock.patch.object(prepare_local_environment, "generate_apim_instance_id", return_value="m8q3r2"):
            created = prepare_local_environment.prepare(profile, profile, root)
        self.assertEqual(created["status"], "created")
        source = LocalPaths(root, profile).params
        raw = json.loads(source.read_text(encoding="utf-8"))
        self.assertEqual(raw["services"]["apimInstanceId"], "m8q3r2")
        self.assertIs(raw["network"]["firewallRootRotationEnabled"], False)
        settings = raw["monitoring"]["notificationSettings"]
        self.assertEqual(settings, {
            "phase": "prepare",
            "dataLocation": "Japan",
            "domainName": domain,
        })

        # 初回の基盤検査に必要なID、公開名、送信ドメインを合成値に置換する。
        synthetic = public_parameters(profile)
        for key in ("subscriptionId", "tenantId", "sqlAdministration", "certificate"):
            raw[key] = synthetic[key]
        raw["management"].update(accessMode="private", rdpSourceCidrs=["192.0.2.1/32"])
        raw["network"]["subnetPrefixes"].pop("bastion", None)
        parent = f"{profile}.synthetic.example.com"
        for role in ("gateway", "portal"):
            raw[role]["publicHostName"] = f"{role}.{parent}"
        settings["domainName"] = f"alerts.{parent}"
        for phase in ("prepare", "link", "live"):
            with self.subTest(phase=phase):
                settings["phase"] = phase
                if phase == "live":
                    raw["network"]["firewallRootRotationEnabled"] = True
                source.write_text(json.dumps(raw), encoding="utf-8")
                self.check_arm_inputs(source, settings, rotation=phase == "live")
        self.check_preserved(root, profile, source)

        # 旧入力のイメージ指定はファイルに残し、基盤配備の実行用設定からは除く。
        raw["monitoring"]["notificationSettings"] = {**settings, "imageDigest": "sha256:" + "a" * 64}
        source.write_text(json.dumps(raw), encoding="utf-8")
        before = source.read_bytes()
        self.check_arm_inputs(source, settings, rotation=True)
        self.assertEqual(source.read_bytes(), before)

        # 通知設定を持たない既存入力も再生成で補完せず、通知資源の作成を要求しない。
        raw["monitoring"].pop("notificationSettings")
        raw["network"]["subnetPrefixes"].pop("mail")
        source.write_text(json.dumps(raw), encoding="utf-8")
        self.check_preserved(root, profile, source)
        self.check_arm_inputs(source, {}, rotation=True)

    def check_arm_inputs(self, source, settings, *, rotation):
        config = load_configuration(source)
        require_bastion_client_sources(config)
        arm = complete_arm_parameters(lifecycle.parameters(config, "core"))["parameters"]
        public = arm["configuration"]["value"]
        self.assertIs(public["network"]["firewallRootRotationEnabled"], rotation)
        self.assertNotIn("notificationSettings", public["monitoring"])
        self.assertNotIn("operatorEmailAddresses", public["monitoring"])
        self.assertEqual(arm["notificationSettings"]["value"], settings)
        self.assertEqual("mail" in public["network"]["subnetPrefixes"], bool(settings))

    def check_preserved(self, root, profile, source):
        before = source.read_bytes()
        with mock.patch.object(prepare_local_environment, "generate_apim_instance_id") as generate:
            repeated = prepare_local_environment.prepare(profile, profile, root)
        self.assertEqual(repeated["status"], "existing-input-preserved")
        generate.assert_not_called()
        self.assertEqual(source.read_bytes(), before)


class LocalPreparationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        environment = _isolated_environment()
        environment.start()
        self.addCleanup(environment.stop)
        _copy_preparation_inputs(self.root)

    def test_prepare_rebases_references_and_preserves_subsequent_user_edits(self):
        before = {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(prepare_local_environment, "generate_apim_instance_id", return_value="m8q3r2") as generate:
            result = prepare_local_environment.prepare("alfa", "dev", self.root)
        generate.assert_called_once_with()
        self.assertEqual(result["status"], "created")
        paths = LocalPaths(self.root, "alfa")
        raw = json.loads(paths.params.read_text())
        self.assertEqual(raw["configFile"], "../../infra/config/dev.json")
        self.assertEqual((paths.params.parent / raw["$schema"]).resolve(),
                         self.root / "params/params.schema.json")
        self.assertEqual(raw["environmentName"], "alfa")
        self.assertEqual(raw["services"]["apimInstanceId"], "m8q3r2")
        public = json.loads((self.root / "params/dev.example.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["capacity"], public["capacity"])
        normalized = load_configuration_source(paths.params)
        if os.name == "nt":
            check_private_permissions(paths.params)
        else:
            self.assertEqual(stat.S_IMODE(paths.params.stat().st_mode), 0o600)
        raw["productName"] = "synth-prod"
        raw["capacity"]["applicationGateway"]["maxInstances"] = 3
        paths.params.write_text(json.dumps(raw))
        expected = load_configuration_source(paths.params)
        self.assertEqual(expected["gateway"]["autoscaleMaxCapacity"], 3)
        with mock.patch.object(prepare_local_environment, "generate_apim_instance_id") as generate, \
             mock.patch.object(prepare_local_environment, "protect_new_path",
                               side_effect=AssertionError("Existing file must remain untouched")):
            content = paths.params.read_bytes()
            repeated = prepare_local_environment.prepare("alfa", "dev", self.root)
            self.assertEqual(repeated["status"], "existing-input-preserved")
            generate.assert_not_called()
            self.assertEqual(paths.params.read_bytes(), content)
            self.assertEqual(load_configuration_source(paths.params), expected)
        for relative, value in before.items():
            self.assertEqual((self.root / relative).read_bytes(), value)
        self.assertEqual(list(paths.secrets.iterdir()), [])

    def test_existing_missing_or_invalid_apim_identifier_is_never_repaired_implicitly(self):
        prepare_local_environment.prepare("alfa", "dev", self.root)
        paths = LocalPaths(self.root, "alfa")
        original = json.loads(paths.params.read_text())
        for identifier in (None, "", "ABC123", "short", "toolong"):
            current = json.loads(json.dumps(original))
            if identifier is None:
                current["services"].pop("apimInstanceId")
            else:
                current["services"]["apimInstanceId"] = identifier
            paths.params.write_text(json.dumps(current))
            before = paths.params.read_bytes()
            with self.subTest(identifier=identifier), mock.patch.object(prepare_local_environment, "generate_apim_instance_id") as generate:
                with self.assertRaises(ValueError):
                    prepare_local_environment.prepare("alfa", "dev", self.root)
            generate.assert_not_called()
            self.assertEqual(paths.params.read_bytes(), before)

    def test_repeated_preparation_cannot_switch_capacity_profile(self):
        prepare_local_environment.prepare("alfa", "prod", self.root)
        paths = LocalPaths(self.root, "alfa")
        before = paths.params.read_bytes()
        with self.assertRaisesRegex(ValueError, "different environment/profile"):
            prepare_local_environment.prepare("alfa", "stg", self.root)
        self.assertEqual(paths.params.read_bytes(), before)

    def test_new_environments_generate_their_own_identifier(self):
        with mock.patch.object(prepare_local_environment, "generate_apim_instance_id", side_effect=["m8q3r2", "v4n7p1"]):
            prepare_local_environment.prepare("alfa", "dev", self.root)
            prepare_local_environment.prepare("beta", "dev", self.root)
        self.assertEqual(json.loads(LocalPaths(self.root, "alfa").params.read_text())["services"]["apimInstanceId"], "m8q3r2")
        self.assertEqual(json.loads(LocalPaths(self.root, "beta").params.read_text())["services"]["apimInstanceId"], "v4n7p1")

    def test_existing_environment_profile_is_never_overwritten(self):
        prepare_local_environment.prepare("alfa", "prod", self.root)
        paths = LocalPaths(self.root, "alfa")
        before = paths.params.read_bytes()
        with self.assertRaises(ValueError):
            prepare_local_environment.prepare("alfa", "dev", self.root)
        self.assertEqual(paths.params.read_bytes(), before)

    def test_parameter_bridge_check_cleans_generated_input_on_success_and_failure(self):
        config = normalize_configuration(fixture(), base_directory=self.root / "infra/config")
        target = local_paths(config, self.root).parameters
        expected = complete_arm_parameters(lifecycle.parameters(config, "core"))
        with mock.patch.object(lifecycle, "ROOT", self.root), mock.patch.dict(os.environ, {"BICEP_CLI": sys.executable}):
            with mock.patch.object(lifecycle, "run", return_value={"parametersJson": json.dumps(expected)}) as run:
                lifecycle.check_parameter_bridge(config)
                self.assertIn("build-params", run.call_args.args[0])
                self.assertFalse(target.exists())
            with mock.patch.object(lifecycle, "run", side_effect=lifecycle.DeploymentError("compile failed")):
                with self.assertRaises(lifecycle.DeploymentError):
                    lifecycle.check_parameter_bridge(config)
                self.assertFalse(target.exists())
        self.assertFalse((self.root / "infra/main.parameters.json").exists())


if __name__ == "__main__":
    unittest.main()
