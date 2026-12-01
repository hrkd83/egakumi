""".localの合成ARM入力をnative azd用bridgeでコンパイルする。

公式Bicep CLIだけをオフラインで実行し、秘密相当の合成値がARM templateへ
埋め込まれず、parameter JSONだけへ渡ることを確認する。Azureへ接続しない。
"""
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import bicep_executable, compile_bicep
from tests import REPOSITORY


ROOT = REPOSITORY
from deployment.helpers.azd_parameters import (
    ARM_PARAMETERS_ENV, ARM_PARAMETER_DEFAULTS, ARM_REQUIRED_OBJECTS, arm_parameters_reference,
    complete_arm_parameters,
)
from deployment.helpers.configuration import normalize_configuration
from deployment.lifecycle import parameters as lifecycle_parameters
from tests.support.configuration_fixtures import fixture


def parameter_document(configuration=None):
    """production producerの正規metadataに、最小の独立した合成入力を組み合わせる。"""
    document = lifecycle_parameters(normalize_configuration(fixture()), "core")
    contact = document["parameters"]["certificateNotificationContact"]
    document["parameters"] = {"configuration": {"value": configuration or {}}, "certificateNotificationContact": contact}
    return document


class ArmParameterContractTests(unittest.TestCase):
    """生成入力と既存mainの境界を、実値なしで検査する。"""

    def test_reference_is_relative_and_cannot_cross_environment_directories(self):
        self.assertEqual(arm_parameters_reference("qa-1"),
                         ".local/qa-1/generated/main.parameters.json")
        for invalid in ("", "../other", "/tmp/input", "test/a", "test\\a", "UPPER", "a" * 5, None):
            with self.subTest(case=invalid), self.assertRaises(ValueError):
                arm_parameters_reference(invalid)

    def test_defaults_do_not_mutate_the_input_or_share_nested_values(self):
        raw = parameter_document({"marker": "synthetic"})
        original = copy.deepcopy(raw)
        completed = complete_arm_parameters(raw)
        self.assertEqual(raw, original)
        self.assertEqual(completed["$schema"], raw["$schema"])
        self.assertEqual(completed["contentVersion"], raw["contentVersion"])
        completed["parameters"]["firewallTlsInspection"]["value"]["synthetic"] = "test-value"
        self.assertEqual(complete_arm_parameters(raw)["parameters"]["firewallTlsInspection"]["value"], {})

    def test_missing_unknown_or_nonvalue_inputs_are_rejected(self):
        valid = parameter_document()
        invalid = [{}, {**valid, "parameters": {}}]
        for entries in (
            {"configuration": {"value": []}},
            {"configuration": {"value": {}}, "certificateNotificationContact": {"value": []}},
            {"configuration": {"value": {}}, "unexpected": {"value": "test"}},
            {"configuration": {"reference": {}}},
        ):
            invalid.append({**valid, "parameters": entries})
        invalid.append({**valid, "unexpected": "test"})
        for raw in invalid:
            with self.subTest(case=raw), self.assertRaises(ValueError):
                complete_arm_parameters(raw)

    def test_producer_metadata_is_required_instead_of_synthesized(self):
        for field in ("$schema", "contentVersion"):
            for replacement in (None, "", "invalid", 1):
                raw = parameter_document()
                raw[field] = replacement
                with self.subTest(field=field, value=replacement), self.assertRaises(ValueError):
                    complete_arm_parameters(raw)
            raw = parameter_document()
            del raw[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                complete_arm_parameters(raw)

    def test_all_main_parameters_are_explicitly_forwarded(self):
        main = (ROOT / "infra/main.bicep").read_text(encoding="utf-8")
        bridge = (ROOT / "infra/main.bicepparam").read_text(encoding="utf-8")
        names = set(re.findall(r"^param (\w+) ", main, re.MULTILINE))
        forwarded = re.findall(r"^param (\w+) =", bridge, re.MULTILINE)
        self.assertEqual(names, ARM_REQUIRED_OBJECTS | ARM_PARAMETER_DEFAULTS.keys())
        self.assertEqual(set(forwarded), names)
        self.assertEqual(len(forwarded), len(names))
        self.assertNotIn(ARM_PARAMETERS_ENV, main)


class NativeBicepParameterBridgeTests(unittest.TestCase):
    """azdが使うbuild-paramsを、公開mainと一時的な合成入力で実行する。"""

    @classmethod
    def setUpClass(cls):
        cls.compiler = bicep_executable()
        cls.temporary = tempfile.TemporaryDirectory(prefix="core-azd-parameter-bridge-")
        cls.project = Path(cls.temporary.name)
        (cls.project / "infra").mkdir()
        # 本体・module・guestの読取元は公開正本のまま。出力と合成値は一時領域だけ。
        relative_main = Path(os.path.relpath(ROOT / "infra/main.bicep", cls.project / "infra")).as_posix()
        bridge = (ROOT / "infra/main.bicepparam").read_text(encoding="utf-8").replace(
            "using './main.bicep'", f"using '{relative_main}'", 1)
        cls.bridge = cls.project / "infra/main.bicepparam"
        cls.bridge.write_text(bridge, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def write_document(self, environment, document):
        reference = arm_parameters_reference(environment)
        path = self.project / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
        return reference

    def compile(self, reference=None):
        environment = {**os.environ,
                       "DOTNET_BUNDLE_EXTRACT_BASE_DIR": str(self.project / "compiler-cache"),
                       "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
        environment.pop(ARM_PARAMETERS_ENV, None)
        if reference is not None:
            environment[ARM_PARAMETERS_ENV] = reference
        return subprocess.run(
            [self.compiler, "build-params", str(self.bridge), "--stdout", "--no-restore"],
            env=environment, capture_output=True, text=True, encoding="utf-8", timeout=90,
        )

    def compiled_documents(self, reference):
        result = self.compile(reference)
        self.assertEqual(result.returncode, 0, result.stderr)
        compiled = json.loads(result.stdout)
        return json.loads(compiled["parametersJson"]), json.loads(compiled["templateJson"])

    def test_sparse_input_uses_the_existing_main_defaults(self):
        raw = parameter_document({"marker": "SYNTHETIC_ALPHA"})
        reference = self.write_document("alfa", raw)
        parameters, template = self.compiled_documents(reference)
        self.assertEqual(parameters, complete_arm_parameters(raw))
        self.assertEqual(template["parameters"]["firewallTlsInspection"]["type"], "secureObject")
        self.assertEqual(template["parameters"]["certificateNotificationContact"]["type"], "secureObject")
        self.assertNotIn("SYNTHETIC_ALPHA", json.dumps(template))

    def test_all_values_are_forwarded_and_two_environments_stay_separate(self):
        for name in ("alfa", "beta"):
            raw = complete_arm_parameters(parameter_document({"marker": name}))
            values = raw["parameters"]
            values["phase"]["value"] = "monitoring"
            values["firewallTlsInspection"]["value"] = {"synthetic": "SYNTHETIC_TOKEN_" + name}
            values["preserveAuditCollection"]["value"] = True
            values["existingNetworkSecurityGroupNames"]["value"] = ["synthetic-nsg"]
            values["existingRouteTableRoutes"]["value"] = {"synthetic": []}
            reference = self.write_document(name, raw)
            parameters, template = self.compiled_documents(reference)
            self.assertEqual(parameters, raw)
            self.assertNotIn("SYNTHETIC_TOKEN_", json.dumps(template))
            self.assertFalse((self.project / "infra/main.parameters.json").exists())

    def test_certificate_job_receives_validation_zone_and_aliases_keyed_by_public_hostname(self):
        config = normalize_configuration(fixture())
        raw = lifecycle_parameters(config, "core")
        parameters, template = self.compiled_documents(self.write_document("alfa", raw))
        configuration = parameters["parameters"]["configuration"]["value"]
        contact = parameters["parameters"]["certificateNotificationContact"]["value"]
        self.assertNotIn("operatorEmailAddresses", configuration["monitoring"])
        self.assertEqual(contact["operatorEmailAddresses"], config["monitoring"]["operatorEmailAddresses"])
        certificate = configuration["certificate"]
        for key in ("azureDnsSubscriptionId", "azureDnsValidationZoneResourceId", "azureDnsChallengeAliases"):
            self.assertEqual(certificate[key], config["certificate"][key])
        aliases = template["variables"]["certificateChallengeAliases"]
        reader = PolicyExpression("[parameters('configuration')]", template["variables"])
        inputs = {"configuration": configuration}
        self.assertEqual({reader.resolve(hostname, inputs): reader.resolve(target, inputs)
                          for hostname, target in aliases.items()}, {
            config["gateway"]["publicHostName"]: certificate["azureDnsChallengeAliases"]["gateway"],
            config["portal"]["publicHostName"]: certificate["azureDnsChallengeAliases"]["portal"],
        })

        bootstrap = template["outputs"]["certificateBootstrap"]["value"]
        self.assertIn("'azureDnsValidationZoneResourceId', variables('certConfig').azureDnsValidationZoneResourceId", bootstrap)
        self.assertIn("'azureDnsChallengeAliases', variables('certificateChallengeAliases')", bootstrap)
        jobs = compile_bicep("infra/modules/certificates/certificate-jobs.bicep")["resources"]
        resources = jobs.values() if isinstance(jobs, dict) else jobs
        job, = (resource for resource in resources if resource["type"] == "Microsoft.App/jobs")
        container, = job["properties"]["template"]["containers"]
        self.assertIn({"name": "CERTIFICATE_CONFIG_JSON", "value": "[string(parameters('jobPlan').tlsConfig)]"},
                      container["env"])

    def test_missing_reference_or_missing_file_fails_without_creating_infra_input(self):
        for reference in (None, arm_parameters_reference("none")):
            with self.subTest(reference=reference):
                result = self.compile(reference)
                self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.project / "infra/main.parameters.json").exists())


if __name__ == "__main__":
    unittest.main()
