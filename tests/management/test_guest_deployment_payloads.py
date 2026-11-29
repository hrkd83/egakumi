"""Compile actual deployment payloads with Windows line endings and cloud URLs.

Only local compilation, shell syntax checks and a harmless shebang probe run.
No guest setup, cloud deployment, credential handling or host service changes run.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import bicep_executable
from tests import REPOSITORY


CORE = REPOSITORY


class PayloadExpression(PolicyExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == "call" and tree[1] == "environment":
            return {"authentication": {"loginEndpoint": parameters["azureLoginEndpoint"]}}
        return super().evaluate(parameters, index, tree, bindings)


class GuestDeploymentPayloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bicep = bicep_executable()
        cls.templates = {}
        templates = {
            "management-audit": "infra/modules/management/management-audit.bicep",
            "management-host-time": "infra/modules/management/management-host-time.bicep",
            "portal-network": "infra/modules/network/portal-network.bicep",
        }
        with tempfile.TemporaryDirectory(prefix="core-guest-payloads-") as folder:
            root = Path(folder)
            network = "infra/modules/network"
            shutil.copytree(CORE / network, root / network)
            for name in ("management-audit", "management-host-time"):
                target = root / templates[name]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(CORE / templates[name], target)
            (root / "infra/guest").mkdir()
            guest = "infra/guest/configure-audit.sh"
            content = (CORE / guest).read_bytes().replace(b"\r\n", b"\n")
            for newline in (b"\n", b"\r\n"):
                (root / guest).write_bytes(content.replace(b"\n", newline))
                for name, relative in templates.items():
                    output = root / (name + ".json")
                    result = subprocess.run(
                        [bicep, "build", str(root / relative), "--outfile", str(output)],
                        capture_output=True, text=True, check=False, timeout=60,
                        env={**os.environ, "DOTNET_BUNDLE_EXTRACT_BASE_DIR": str(root / "dotnet")},
                    )
                    if result.returncode:
                        raise AssertionError(result.stderr)
                    cls.templates[newline, name] = json.loads(output.read_text())

    @staticmethod
    def payload(template, expression, login_endpoint="https://login.microsoftonline.com/"):
        return PayloadExpression(expression, template.get("variables", {}), functions=template.get("functions")).evaluate(
            {"managementPrefix": "<MANAGEMENT_SUBNET_PREFIX>", "portalPrefix": "<PORTAL_SUBNET_PREFIX>",
             "agwPrefix": "<APPGW_SUBNET_PREFIX>", "azureLoginEndpoint": login_endpoint})


    def test_actual_run_command_scripts_are_lf_and_have_a_working_linux_shebang(self):
        for newline in (b"\n", b"\r\n"):
            for name in ("management-audit", "management-host-time"):
                with self.subTest(source_newline=newline, module=name):
                    template = self.templates[newline, name]
                    command, = [item for item in template["resources"]
                                if item["type"] == "Microsoft.Compute/virtualMachines/runCommands"]
                    script = self.payload(template, command["properties"]["source"]["script"])
                    self.assertNotIn("\r", script)
                    self.assertIn(script.partition("\n")[0], ("#!/usr/bin/env bash", "#!/bin/bash"))
                    syntax = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True)
                    self.assertEqual(syntax.returncode, 0, syntax.stderr)
                    if os.name != "nt":
                        # Preserve the emitted shebang bytes; execute no guest setup commands.
                        with tempfile.TemporaryDirectory(prefix="core-shebang-") as folder:
                            probe = Path(folder) / "probe"
                            probe.write_bytes((script[:script.index("\n") + 1] + "printf 'ready\\n'\n").encode())
                            probe.chmod(0o700)
                            result = subprocess.run([str(probe)], capture_output=True, text=True, timeout=5)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(result.stdout, "ready\n")

    def test_host_time_only_payload_shares_the_audit_script_with_one_fixed_mode_change(self):
        for newline in (b"\n", b"\r\n"):
            with self.subTest(source_newline=newline):
                scripts = {}
                for name in ("management-audit", "management-host-time"):
                    template = self.templates[newline, name]
                    command, = [item for item in template["resources"]
                                if item["type"] == "Microsoft.Compute/virtualMachines/runCommands"]
                    scripts[name] = self.payload(template, command["properties"]["source"]["script"])
                mode = "readonly core_host_time_only=false"
                self.assertEqual(scripts["management-audit"].count(mode), 1)
                self.assertEqual(scripts["management-host-time"], scripts["management-audit"].replace(
                    mode, "readonly core_host_time_only=true"))
                self.assertEqual(set(self.templates[newline, "management-host-time"]["parameters"]),
                                 {"vmName", "location", "tags"})

    def test_portal_firewall_uses_hosts_without_url_separators_in_each_cloud(self):
        template = self.templates[b"\n", "portal-network"]
        resources = template["resources"]
        resources = resources.values() if isinstance(resources, dict) else resources
        group, = [item for item in resources
                  if item["type"] == "Microsoft.Network/firewallPolicies/ruleCollectionGroups"]
        for host in ("login.microsoftonline.com", "login.microsoftonline.us", "login.chinacloudapi.cn"):
            for suffix in ("", "/"):
                with self.subTest(host=host, suffix=suffix):
                    endpoint = "https://" + host + suffix
                    reader = PayloadExpression("[true()]", template.get("variables", {}), functions=template.get("functions"))
                    parameters = {"managementPrefix": "<MANAGEMENT_SUBNET_PREFIX>",
                                  "portalPrefix": "<PORTAL_SUBNET_PREFIX>", "brokerPrefix": "<BROKER_SUBNET_PREFIX>",
                                  "agwPrefix": "<APPGW_SUBNET_PREFIX>", "azureLoginEndpoint": endpoint}
                    properties = reader.resolve(group["properties"], parameters)
                    values = [fqdn for collection in properties["ruleCollections"]
                              for rule in collection["rules"] for fqdn in rule.get("targetFqdns", [])]
                    self.assertIn(host, values)
                    self.assertIn("*." + host, values)
                    for value in values:
                        self.assertRegex(value, r"^(?:\*\.)?[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


if __name__ == "__main__":
    unittest.main()
