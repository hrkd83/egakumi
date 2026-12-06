"""Compile actual deployment payloads with Windows line endings and cloud URLs.

Only local compilation and a parser-only PowerShell check run.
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
            "portal-network": "infra/modules/network/portal-network.bicep",
        }
        with tempfile.TemporaryDirectory(prefix="core-guest-payloads-") as folder:
            root = Path(folder)
            network = "infra/modules/network"
            shutil.copytree(CORE / network, root / network)
            target = root / templates["management-audit"]
            target.parent.mkdir(parents=True)
            shutil.copyfile(CORE / templates["management-audit"], target)
            (root / "infra/guest").mkdir()
            guest = "infra/guest/configure-management-windows.ps1"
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
                    cls.templates[newline, name] = json.loads(output.read_text(encoding="utf-8"))

    @staticmethod
    def payload(template, expression, login_endpoint="https://login.microsoftonline.com/"):
        return PayloadExpression(expression, template.get("variables", {}), functions=template.get("functions")).evaluate(
            {"managementPrefix": "<MANAGEMENT_SUBNET_PREFIX>", "portalPrefix": "<PORTAL_SUBNET_PREFIX>",
             "agwPrefix": "<APPGW_SUBNET_PREFIX>", "azureLoginEndpoint": login_endpoint})


    def test_windows_run_command_configures_the_named_bootstrap_account(self):
        expected = (CORE / "infra/guest/configure-management-windows.ps1").read_text(encoding="utf-8")
        for newline in (b"\n", b"\r\n"):
            with self.subTest(source_newline=newline):
                template = self.templates[newline, "management-audit"]
                command, = [item for item in template["resources"]
                            if item["type"] == "Microsoft.Compute/virtualMachines/runCommands"]
                properties = command["properties"]
                self.assertIn("configure-windows-management", command["name"])
                self.assertFalse(properties["asyncExecution"])
                self.assertTrue(properties["treatFailureAsDeploymentFailure"])
                self.assertEqual(properties["parameters"], [
                    {"name": "AdminUsername", "value": "[parameters('adminUsername')]"},
                ])
                self.assertNotIn("protectedParameters", properties)
                self.assertEqual(self.payload(template, properties["source"]["script"]), expected)

    def test_powershell_payload_parses_without_running_guest_commands(self):
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            self.skipTest("PowerShell parser not installed")
        template = self.templates[b"\n", "management-audit"]
        command, = [item for item in template["resources"]
                    if item["type"] == "Microsoft.Compute/virtualMachines/runCommands"]
        script = self.payload(template, command["properties"]["source"]["script"])
        parser = (
            "$tokens = $null; $errors = $null; "
            "[void][System.Management.Automation.Language.Parser]::ParseInput("
            "[Console]::In.ReadToEnd(), [ref] $tokens, [ref] $errors); "
            "if ($errors.Count) { $errors | ForEach-Object Message; exit 1 }"
        )
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", parser],
                                input=script, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_only_the_named_provisioned_local_administrator_is_disabled(self):
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            self.skipTest("PowerShell not installed")
        source = (CORE / "infra/guest/configure-management-windows.ps1").read_text(encoding="utf-8")
        probe = r"""
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput(
    [Console]::In.ReadToEnd(), [ref] $tokens, [ref] $errors
)
if ($errors) { throw 'The guest script did not parse.' }
$definition = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq 'Disable-BootstrapAdministrator'
}, $true)
. ([scriptblock]::Create($definition.Extent.Text))
function Get-LocalUser { param($Name, $SID) $script:fixture }
function Disable-LocalUser {
    param($SID)
    if ($SID -ne $script:fixture.SID) { throw 'Unexpected disable target.' }
    $script:fixture.Enabled = $false
}
$cases = @(
    @{ actualName = 'bootstrapuser'; source = 'Local'; rid = 500; allowed = $true },
    @{ actualName = 'bootstrapuser'; source = 'Local'; rid = 1001; allowed = $true },
    @{ actualName = 'bootstrapuser'; source = 'Local'; rid = 501; allowed = $false },
    @{ actualName = 'otheruser'; source = 'Local'; rid = 500; allowed = $false },
    @{ actualName = 'bootstrapuser'; source = 'ActiveDirectory'; rid = 500; allowed = $false }
)
foreach ($case in $cases) {
    $script:fixture = [pscustomobject]@{
        Name = $case.actualName
        PrincipalSource = $case.source
        SID = [pscustomobject]@{ Value = "S-1-5-21-10-20-30-$($case.rid)" }
        Enabled = $true
    }
    $accepted = $true
    try { Disable-BootstrapAdministrator -Name 'bootstrapuser' } catch { $accepted = $false }
    if ($accepted -ne $case.allowed -or $script:fixture.Enabled -eq $case.allowed) {
        throw "Unexpected bootstrap account result for RID $($case.rid)."
    }
}
"""
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", probe],
                                input=source, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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
