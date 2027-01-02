"""Exercise the active public TLS certificate worker offline."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4
from tests import REPOSITORY
from tests.support.powershell import PWSH


CORE = REPOSITORY
FIXTURES = Path(__file__).resolve().parent


@unittest.skipUnless(PWSH, "PowerShell is required for certificate worker fixtures")
class CertificateWorkerTests(unittest.TestCase):
    def run_fixture(self, script):
        result = subprocess.run(
            [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(FIXTURES / script)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "Certificate state uses Unix file permissions")
    def test_private_acme_state_permissions_and_backup(self):
        self.run_fixture("certificate-offline.ps1")

    def test_certificate_san_coverage_and_reuse(self):
        self.run_fixture("certificate-hostnames-offline.ps1")

    def test_acme_resume_preserves_order_identity_and_bounds_polling(self):
        self.run_fixture("certificate-order-resume-offline.ps1")

    @unittest.skipUnless(sys.platform.startswith("linux"), "The certificate job's EphemeralKeySet PFX checks require Linux")
    def test_linux_certificate_pfx_validation_and_import_retry(self):
        self.run_fixture("certificate-rotation-offline.ps1")

    def test_worker_entry_rejects_unsupported_providers_or_missing_aliases_before_state_or_secret_access(self):
        """実入口のOS条件だけを代替し、誤った設定が副作用へ届かないことを確認する。"""
        source = (CORE / "infra/guest/certificate.ps1").read_text(encoding="utf-8")
        platform_gate = "if (-not $IsLinux) {throw 'Certificate job requires Linux'}"
        self.assertEqual(source.count(platform_gate), 1)
        source = source.replace(platform_gate, "# Controlled offline platform gate")
        entry = "# 入口処理：入力検証 → 専用領域の準備 → 排他 → 証明書 → 共有鍵 → 定期更新登録。"
        self.assertEqual(source.count(entry), 1)
        source = source.replace(entry, """
function New-PrivateDirectory { Write-Output 'UNEXPECTED_STATE_ACCESS'; throw 'Controlled side-effect boundary' }
function Invoke-Json { Write-Output 'UNEXPECTED_SECRET_ACCESS'; throw 'Controlled side-effect boundary' }
""" + entry)
        subscription = str(uuid4())
        hostnames = ["gateway.example.invalid", "portal.example.invalid"]
        configuration = {
            "mode": "dnsPlugin", "dnsPlugin": "Azure", "hostname": "gateway.example.invalid",
            "hostnames": hostnames, "requiredHostnames": hostnames,
            "keyVaultName": "kv-fixture-tls", "certificateName": "tls-public",
            "directoryUrl": "https://acme-v02.api.letsencrypt.org/directory",
            "azureDnsSubscriptionId": subscription,
            "azureDnsValidationZoneResourceId":
                f"/subscriptions/{subscription}/resourceGroups/dns-test/providers/Microsoft.Network/dnszones/validation.example.invalid",
            "azureDnsChallengeAliases": {
                hostnames[0]: "gateway.validation.example.invalid",
                hostnames[1]: "portal.validation.example.invalid",
            },
        }
        with tempfile.TemporaryDirectory() as temporary:
            worker = Path(temporary) / "worker.ps1"
            worker.write_text(source, encoding="utf-8")
            for override, reaches_state in (({"dnsPlugin": "unrecognized"}, False), ({"dnsPlugin": "azure"}, False),
                                            ({"mode": "other"}, False), ({"azureDnsChallengeAliases": {}}, False),
                                            ({}, True)):
                with self.subTest(override=override):
                    selected = {**configuration, **override}
                    result = subprocess.run(
                        [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive",
                         "-File", str(worker), "-ContainerJob", "-PublicConfigJson", json.dumps(selected)],
                        env={**os.environ, "HOME": temporary, "CERTIFICATE_ACCOUNT_EMAIL": "operator@example.invalid"},
                        capture_output=True, text=True, check=False, timeout=20,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertNotIn("UNEXPECTED_SECRET_ACCESS", result.stdout + result.stderr)
                    self.assertEqual("UNEXPECTED_STATE_ACCESS" in result.stdout, reaches_state)
                    if not reaches_state:
                        self.assertEqual(result.stdout.strip(), "CERTIFICATE_STAGE:configuration")

    def test_pinned_module_import_keeps_os_home_and_rejects_missing_home(self):
        """実際の Ensure 関数を使い、モジュール・ネットワークだけを偽物へ限定する。"""
        fixture_source = r'''param([string]$SourcePath,[string]$FixtureRoot,[switch]$MissingHome)
$ErrorActionPreference='Stop'
$tokens=$null;$parseErrors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($SourcePath,[ref]$tokens,[ref]$parseErrors)
if($parseErrors.Count){throw 'Worker parse failed'}
$definition=@($ast.EndBlock.Statements|Where-Object {$_ -is [Management.Automation.Language.FunctionDefinitionAst] -and $_.Name -eq 'Ensure-PoshAcme'})
if($definition.Count -ne 1){throw 'Pinned module function missing'}
. ([scriptblock]::Create($definition[0].Extent.Text))
$script:Root=$FixtureRoot;$script:ModuleVersion='4.34.0';$Action='Install';$ContainerJob=$true
$script:Imports=0;$beforeHome=$env:HOME;$beforeModulePath=$env:PSModulePath
function Get-Module {param([switch]$ListAvailable,[string]$Name);if($Name -ne 'Posh-ACME'){throw 'Unexpected module'};[pscustomobject]@{Version=[version]'4.34.0'}}
function Install-Module {throw 'Unexpected module installation'}
function New-PrivateDirectory([string]$Path){if($Path -cne (Join-Path $script:Root 'acme')){throw 'Unexpected ACME state path'}}
function Import-Module {param([string]$Name,[version]$RequiredVersion,[switch]$Force,[string]$ErrorAction);if($Name -ne 'Posh-ACME' -or $RequiredVersion -ne [version]'4.34.0' -or $env:HOME -cne $beforeHome){throw 'Module import environment changed'};$script:Imports++}
$blocked=$false
try {Ensure-PoshAcme} catch {if($_.Exception.Message -cne 'Certificate module requires the OS login environment'){throw};$blocked=$true}
if($MissingHome){if(-not $blocked -or $script:Imports -ne 0){throw 'Missing OS HOME did not close module import'}}
else {if($blocked -or $script:Imports -ne 1 -or $env:POSHACME_HOME -cne (Join-Path $script:Root 'acme')){throw 'Module import contract failed'}}
if($env:HOME -cne $beforeHome -or $env:PSModulePath -cne $beforeModulePath){throw 'Common environment was changed'}
'OS_LOGIN_MODULE_FIXTURE_PASS'
'''
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary)
            script = fixture / "module-fixture.ps1"
            script.write_text(fixture_source, encoding="utf-8")
            for missing in (False, True):
                environment = {**os.environ, "HOME": temporary}
                if missing:
                    environment.pop("HOME", None)
                command = [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script), "-SourcePath", str(CORE / "infra/guest/certificate.ps1"), "-FixtureRoot", str(fixture / "private-acme-state")]
                if missing:
                    command.append("-MissingHome")
                result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=20, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.strip(), "OS_LOGIN_MODULE_FIXTURE_PASS")
