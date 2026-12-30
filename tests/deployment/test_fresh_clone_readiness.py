"""公開資材だけの隔離コピーから、構築入力を組み立てられることを確認する。

既存端末のparams・秘密・状態・portable tool・Python packageを使わない。
別Pythonプロセスで本物の検査とARM引数生成を通すが、Azure構築や疎通の
合格を示す試験ではない。ネットワークと検査中の外部コマンドを監査hookで禁止する。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.support.configuration_fixtures import bind_dns_subscription
from unittest import mock

from tests.support.configuration_fixtures import bind_credential_fixture_id, profile_options
from tests import REPOSITORY
from deployment.helpers.paths import private_parent
from deployment.helpers.powershell_runtime import locate_powershell
from deployment.helpers.private_permissions import check_private_permissions, protect_new_path

CORE = REPOSITORY
SUBSCRIPTION = "11111111-1111-4111-8111-111111111111"
TENANT = "22222222-2222-4222-8222-222222222222"
GATEWAY = "33333333-3333-4333-8333-333333333333"
DNS_IDENTITY = ("/subscriptions/" + SUBSCRIPTION +
                "/resourceGroups/rg-dns-fixture/providers/Microsoft.ManagedIdentity/userAssignedIdentities/mi-dns-fixture")
PUBLIC_HOST = "gateway.fresh-clone.example"
PROTECTED_DIRECTORIES = ("secrets", ".state", ".tools", ".azure", "Archives")

# サイトパッケージも親のPYTHONPATHも使わず、このコピーのscriptsだけをimportする。
# 予期しないAzure要求・CLI起動が将来追加されても、実行前に試験を失敗させる。
ISOLATED_CHECK = r"""
import base64
import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
import sys

root, source, rendered, arguments = map(Path, sys.argv[1:5])
allowed_runtime_files = {source, rendered, arguments}
sys.path.insert(0, str(root / "scripts"))
acl_command = None

def local_only(event, arguments):
    if event == "subprocess.Popen" and acl_command is not None:
        executable, command, cwd, _ = arguments
        if executable in (None, os.environ["WORKFORCE_PWSH"]) and command == acl_command and cwd is None:
            return
    if event.startswith("socket.") or event in ("subprocess.Popen", "os.system"):
        raise AssertionError("Fresh-clone input validation must stay local")
    if event == "open" and arguments and isinstance(arguments[0], (str, bytes)):
        value = arguments[0].decode() if isinstance(arguments[0], bytes) else arguments[0]
        path = Path(os.path.abspath(value))
        if path.is_relative_to(root):
            relative = path.relative_to(root)
            if relative.parts and relative.parts[0] in ("secrets", ".state", ".tools", ".azure", "Archives"):
                raise AssertionError("Public input validation must not read protected local inputs")
            if relative.parts and relative.parts[0] == ".local" and path not in allowed_runtime_files:
                # Windows の render は同じ出力先に空ファイルを排他作成し、保護後に置換する。
                # 既存ファイルを開く操作や他のディレクトリーへの生成は許可しない。
                flags = os.O_CREAT | os.O_EXCL
                if os.name == "nt" and path.parent == rendered.parent and arguments[2] & flags == flags:
                    return
                raise AssertionError("Fresh validation must not read another runtime input")

sys.addaudithook(local_only)
if os.name == "nt":
    # Windows の準備時だけ、実際の ACL 検査ワーカーを引数まで限定して起動する。
    # validate と render では同じワーカーが毎回実 DACL を読み、プロセスの追加起動は拒否する。
    from deployment.helpers.private_permissions import _WINDOWS_ACL_WORKER_SCRIPT, check_private_permissions
    encoded = base64.b64encode(_WINDOWS_ACL_WORKER_SCRIPT.encode("utf-16-le")).decode("ascii")
    acl_command = subprocess.list2cmdline([
        os.environ["WORKFORCE_PWSH"], "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded,
    ])
    try:
        check_private_permissions(source)
    finally:
        acl_command = None

from deployment.helpers import configuration
from deployment import lifecycle

for module in (configuration, lifecycle):
    if not Path(module.__file__).resolve().is_relative_to(root):
        raise AssertionError("The isolated copy must provide its own implementation")
if lifecycle.ROOT != root:
    raise AssertionError("Moved deployment modules must keep using the repository root")
if len(sys.argv) > 5:
    # API配列は公開paramsでは選択せず、配備側が生成した内部JSONだけに設定します。
    internal = configuration.load_configuration_source(source)
    internal["apiDefinitions"] = json.load(sys.stdin)
    internal["publishApis"] = True
    source.write_text(json.dumps(internal), encoding="utf-8")
normalized = configuration.load_configuration(source)
workspace = lifecycle.local_paths(normalized, root)
if (workspace.params != source or workspace.parameters != root / ".local" / normalized["environmentName"] / "generated/main.parameters.json"
        or workspace.state != source.parent / "state"):
    raise AssertionError("Deployment inputs and state must stay in the selected environment")
messages = io.StringIO()
with contextlib.redirect_stdout(messages), contextlib.redirect_stderr(messages):
    if lifecycle.main(["validate", "--config", str(source)]) != 0:
        raise AssertionError("Fresh-clone lifecycle validation failed: " + messages.getvalue())
    if configuration.main(["render", "--config", str(source), "--output", str(rendered)]) != 0:
        raise AssertionError("Fresh-clone public rendering failed: " + messages.getvalue())
arm = lifecycle.parameters(normalized, "core")
expected_arm = json.loads(rendered.read_text(encoding="utf-8"))
expected_arm["services"].pop("modelDeployments")
if arm["parameters"]["configuration"]["value"] != expected_arm:
    raise AssertionError("Rendered public configuration differs from the actual ARM arguments")
arguments.write_text(json.dumps(arm), encoding="utf-8")
print(json.dumps({"valid": True, "resourceStem": normalized["resourceStem"],
    "apiNames": [api["name"] for api in normalized["apiDefinitions"]],
    "modelNames": [item["name"] for item in normalized["services"]["modelDeployments"]],
    "apiPublicationStatus": normalized["apiPublicationStatus"]}))
"""


class FreshCloneReadinessTests(unittest.TestCase):
    """新しい利用者が公開例を編集した時の、入口から出力までの契約を検査する。"""

    def setUp(self):
        self.enterContext(mock.patch.dict("os.environ", {"PYTHONDONTWRITEBYTECODE": "1"}))
        self.directory = tempfile.TemporaryDirectory(prefix="core-public-clone-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        # 読む元を公開ソースの種類へ限定する。*.local.jsonやprivate領域を探索しない。
        patterns = ("scripts/**/*.py", "infra/config/**/*.json",
                    "params/*.example.json", "params/params.schema.json", "infra/modules/monitoring/log-privacy.json",
                    "infra/modules/monitoring/audit-archive.json",
                    "infra/modules/network/nsg/core-rules.json", "infra/modules/network/subnet-names.json",
                    "apps/api-gateway/waf-input-contracts.json", "apps/api-gateway/waf-data-exclusions.json",
                    "apps/api-gateway/apis/*.json", "apps/api-gateway/schemas/*.json", "apps/foundry/model-capabilities.json",
                    "apps/credential-broker/credential_broker/codex_models.json",
                    "apps/api-gateway/public-bindings.json", "apps/foundry/models.json")
        for pattern in patterns:
            for source in CORE.glob(pattern):
                target = self.root / source.relative_to(CORE)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        self.standards_before = self.standard_config_checksums()
        self.assert_no_private_inputs()

    def standard_config_checksums(self):
        directory = self.root / "infra/config"
        catalogs = (self.root / "apps/foundry/models.json", self.root / "apps/foundry/model-capabilities.json",
                    self.root / "apps/credential-broker/credential_broker/codex_models.json")
        return {path.relative_to(self.root): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (*directory.rglob("*.json"), *catalogs)}

    def assert_no_private_inputs(self):
        """既存端末の入力を持ち込まず、検査だけで秘密や状態を生成させない。"""
        for name in PROTECTED_DIRECTORIES:
            self.assertFalse((self.root / name).exists(), name + " must not be required for public validation")
        self.assertFalse((self.root / ".git").exists())
        for environment in (self.root / ".local").glob("*"):
            for name in ("secrets", "state", "generated"):
                self.assertFalse((environment / name).exists(),
                                 "Input validation must not create runtime secrets, state or parameters")

    def enterprise_parameters(self, profile):
        """公開例へ架空の企業情報だけを設定し、標準configは編集しない。"""
        raw = json.loads((self.root / "params" / (profile + ".example.json")).read_text())
        raw.pop("constructionAccess")
        raw["management"].update(accessMode="private", rdpSourceCidrs=["192.0.2.8/32"])
        raw["network"]["subnetPrefixes"].pop("bastion", None)
        self.assertNotIn("codex", raw)
        bind_credential_fixture_id(raw)
        raw.update(subscriptionId=SUBSCRIPTION, tenantId=TENANT)
        standard = json.loads((self.root / "infra/config" / (profile + ".json")).read_text(encoding="utf-8"))
        self.assertNotIn("subscriptionKeyHeader", raw["gateway"]["authentication"])
        self.assertEqual(standard["gateway"]["authentication"]["credentialLogin"]["providerNames"], ["graph-delegated"])
        self.assertNotIn("oauthTenantId", raw["credentialProviders"]["graphDelegated"])
        raw["credentialProviders"]["graphDelegated"]["clientId"] = GATEWAY
        raw["services"]["apimInstanceId"] = "abc123"
        raw["portal"]["publicHostName"] = "portal.fresh-clone.example"
        raw["gateway"]["publicHostName"] = PUBLIC_HOST
        self.assertNotIn("domainNames", raw["certificate"])
        raw["certificate"]["contactEmail"] = "operator@fresh-clone.example"
        bind_dns_subscription(raw["certificate"], SUBSCRIPTION)
        raw["certificate"]["azureDnsManagedIdentityResourceId"] = DNS_IDENTITY
        raw["services"].update(publisherName="Fresh clone organization", publisherEmail="operator@fresh-clone.example")
        raw["monitoring"]["operatorEmailAddresses"] = ["operator@fresh-clone.example"]
        raw["configFile"] = "../../infra/config/" + profile + ".json"
        return raw

    def check_in_isolated_process(self, profile, parameters, *, internal_api_definitions=None):
        """-I/-Sの別プロセスで実loader・CLI・ARM引数生成を一度ずつ通す。"""
        source = self.root / ".local" / parameters["environmentName"] / "params.local.json"
        evidence = source.parent / "evidence"
        rendered, arguments = evidence / "rendered.json", evidence / "arm-arguments.json"
        private_parent(rendered, self.root)
        for target in (source, arguments):
            target.touch(exist_ok=False)
            protect_new_path(target)
        source.write_text(json.dumps(parameters, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        environment = {"PATH": str(self.root / "no-external-tools"), "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"}
        if os.name == "nt":
            environment.update(WORKFORCE_PWSH=locate_powershell(), SystemRoot=os.environ["SystemRoot"])
        command = [sys.executable, "-I", "-S", "-B", "-c", ISOLATED_CHECK,
                   str(self.root), str(source), str(rendered), str(arguments)]
        if internal_api_definitions is not None:
            # API 正本を展開した JSON は Windows のコマンド行上限を超え得る。
            command.append("--internal-api-definitions")
        process = subprocess.run(command, input=json.dumps(internal_api_definitions),
            cwd=self.root, text=True, capture_output=True, timeout=30, env=environment)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        report = json.loads(process.stdout)
        for target in (rendered, arguments):
            check_private_permissions(target)
        public = json.loads(rendered.read_text(encoding="utf-8"))
        arm = json.loads(arguments.read_text(encoding="utf-8"))
        self.assertTrue(report["valid"])
        expected_arm = copy.deepcopy(public)
        expected_arm["services"].pop("modelDeployments")
        self.assertEqual(arm["parameters"]["configuration"]["value"], expected_arm)
        self.assertEqual(arm["parameters"]["monitoringContact"]["value"],
                         {"operatorEmailAddresses": parameters["monitoring"]["operatorEmailAddresses"]})
        self.assertEqual(public["subscriptionId"], SUBSCRIPTION)
        self.assertEqual(public["tenantId"], TENANT)
        self.assertNotIn("operatorEmailAddresses", public["monitoring"])
        self.assertEqual(public["gateway"]["publicHostName"], PUBLIC_HOST)
        self.assertEqual(public["certificate"]["plugin"], "Azure")
        self.assertEqual(public["certificate"]["azureDnsSubscriptionId"], SUBSCRIPTION)
        self.assertEqual(public["certificate"]["azureDnsManagedIdentityResourceId"], DNS_IDENTITY)
        self.assertNotIn("authentication", public["portal"])
        if "credentialProviders" in parameters:
            provider, = public["credentialProviders"]
            self.assertEqual((provider["name"], provider["clientId"], provider["oauthTenantId"]),
                             ("graph-delegated", GATEWAY, TENANT))
            self.assertEqual(provider["identityEndpoint"], "https://graph.microsoft.com/v1.0/me")
        else:
            self.assertEqual(public["credentialProfiles"], {})
            self.assertEqual(public["gateway"]["authentication"], {"subscriptionKeyHeader": "api-key"})
        self.assertNotIn("codex", public)
        self.assertEqual(set(public["resourceGroupNames"]), {"id", "nw", "monitor", "svc", "maint"})
        self.assertEqual(public["monitoring"]["retentionInDays"], 90)
        for field in ("addressSpaces", "subnetPrefixes"):
            self.assertEqual(public["network"][field], parameters["network"][field])
        self.assertNotIn("configFile", public)
        for field in ("sshPublicKeyFile", "pluginArgumentsFile", "clientSecretFile"):
            self.assertNotIn('"' + field + '"', arguments.read_text())
        for secure_input in ("sshPublicKey", "firewallTlsInspection"):
            self.assertNotIn(secure_input, arm["parameters"])
        self.assertEqual(self.standard_config_checksums(), self.standards_before)
        self.assert_no_private_inputs()
        return report, public

    def test_all_public_params_validate_and_render_without_local_assets(self):
        """3プロファイルすべてを新規paramsだけで検査でき、初期モデルを正本から取り込める。"""
        capacity = {
            "prod": ("Premium", 12, 20, 30, 1, "2Gi", 5, 10, 4, "GP_Gen5_2", 14, 2557),
            "stg": ("Premium", 1, 1, 2, 1, "2Gi", 1, 2, 2, "GP_Gen5_2", 7, 21),
            "dev": ("Developer", 1, 1, 2, 0.5, "1Gi", 1, 2, 2, "Basic", 7, 21),
        }
        for profile, expected in capacity.items():
            with self.subTest(profile=profile):
                params = self.enterprise_parameters(profile)
                del params["gateway"]["authentication"], params["credentialProviders"]
                report, public = self.check_in_isolated_process(profile, params)
                self.assertEqual(public["sqlAdministration"], params["sqlAdministration"])
                standard = profile_options(profile, self.root)
                self.assertEqual(report["modelNames"], [item["name"] for item in standard["services"]["modelDeployments"]])
                self.assertEqual(report["apiNames"], [])
                self.assertTrue(public["publishApis"])
                self.assertEqual(public["network"]["firewall"]["sku"], "Premium")
                self.assertEqual(public["network"]["firewall"]["idpsMode"], "Deny")
                self.assertEqual(public["capacityProfile"], profile)
                services, gateway = public["services"], public["gateway"]
                broker, monitor = public["credentialBroker"], public["monitoring"]
                portal_database = public["portalAuthentication"]
                self.assertEqual(broker["zoneRedundant"], "auto")
                self.assertEqual(broker["backupRedundancy"], "Geo")
                self.assertIs(portal_database["zoneRedundant"], False)
                self.assertEqual(gateway["zones"], [])
                self.assertEqual(public["network"]["appGatewayZones"], [])
                self.assertEqual((services["apimSkuName"], services["apimCapacity"],
                    gateway["autoscaleMinCapacity"], gateway["autoscaleMaxCapacity"],
                    broker["cpu"], broker["memory"], broker["minReplicas"], broker["maxReplicas"],
                    broker["sqlCapacity"], portal_database["sqlSkuName"],
                    portal_database["backupRetentionDays"], monitor["auditRetentionDays"]), expected)
                self.assertEqual(monitor["auditPayloadTiers"], standard["monitoring"]["auditPayloadTiers"])
                self.assertEqual((monitor["appInsightsDailyCapGb"], monitor["appInsightsIngestionWarningGb"]), (100, 80))
                self.assertTrue(monitor["enableLogAlerts"])

    def test_enterprise_capacity_reaches_arm_arguments_with_profile_skus(self):
        """利用者が書き替えた各容量が、閉域の実構築入口を通じてARM引数へ渡る。"""
        params = self.enterprise_parameters("stg")
        capacity = params["capacity"]
        capacity["applicationGateway"].update(minInstances=3, maxInstances=6)
        capacity["apim"]["units"] = 4
        capacity["credentialBroker"].update(minReplicas=2, maxReplicas=4)
        capacity["brokerSql"].update(vCores=6, maxDataGiB=64)
        _, public = self.check_in_isolated_process("stg", params)
        gateway = public["gateway"]
        apim = public["services"]
        broker = public["credentialBroker"]
        self.assertEqual((gateway["autoscaleMinCapacity"], gateway["autoscaleMaxCapacity"]), (3, 6))
        self.assertEqual(gateway["skuName"], "WAF_v2")
        self.assertEqual((apim["apimCapacity"], apim["apimSkuName"]), (4, "Premium"))
        self.assertEqual((broker["minReplicas"], broker["maxReplicas"]), (2, 4))
        self.assertEqual((broker["sqlCapacity"], broker["sqlMaxSizeGB"], broker["sqlSkuName"]), (6, 64, "GP_Gen5_6"))
        self.assertEqual({model["capacity"] for model in apim["modelDeployments"]}, {1})

    def test_generated_internal_api_definitions_preserve_registration_and_shared_models(self):
        """内部生成API配列は保持し、企業登録と標準モデルは公開params/configから合成する。"""
        # 配備側と同じく、正本のモデル上限を展開して内部API登録用JSONを生成します。
        prepare = subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
            "import json, sys; from pathlib import Path; sys.path.insert(0, 'scripts'); "
            "from catalog.standard_apis import load_api_definitions; "
            "print(json.dumps({'apiDefinitions': [api for name in "
            "('openai-inference-v1', 'pii-v1', 'graph-profile-v1') for api in "
            "load_api_definitions(Path('apps/api-gateway/apis') / (name + '.json'))]}))"],
            cwd=self.root, text=True, capture_output=True, timeout=30, check=True)
        template = json.loads(prepare.stdout)
        replacements = {"TENANT_ID": TENANT, "CM_CLIENT_ID": GATEWAY, "PUBLIC_HOST_NAME": PUBLIC_HOST}
        payload = json.dumps(template)
        for name, value in replacements.items():
            payload = payload.replace("__" + name + "__", value)
        self.assertIsNone(re.search(r"__[A-Z][A-Z0-9_]+__", payload))
        bound = json.loads(payload)
        for profile in ("prod", "stg", "dev"):
            with self.subTest(profile=profile):
                params = self.enterprise_parameters(profile)
                original_services = copy.deepcopy(params["services"])
                self.assertEqual(params["services"], original_services)
                self.assertNotIn("apiDefinitions", params)
                self.assertNotIn("publishApis", params)
                report, public = self.check_in_isolated_process(profile, params,
                    internal_api_definitions=bound["apiDefinitions"])
                self.assertTrue(public["publishApis"])
                self.assertEqual(report["apiNames"], [item["name"] for item in bound["apiDefinitions"]])
                self.assertEqual(public["credentialProviders"][0]["clientId"], GATEWAY)
                self.assertEqual(public["gateway"]["authentication"]["subscriptionKeyHeader"], "api-key")
                self.assertEqual(public["gateway"]["authentication"]["credentialLogin"]["providerNames"], ["graph-delegated"])
                self.assertTrue(all(api["authorization"]["mode"] == "subscriptionKey" for api in public["apiDefinitions"]))
                standard = profile_options(profile, self.root)
                self.assertEqual(public["services"]["modelDeployments"], standard["services"]["modelDeployments"])


if __name__ == "__main__":
    unittest.main()
