"""Offline regression coverage for the fixed-zone Azure DNS-01 plugin."""
import subprocess
import unittest

from tests import REPOSITORY
from tests.support.powershell import PWSH


@unittest.skipUnless(PWSH, "PowerShell is required to exercise the DNS plugin")
class EgakumiAzureDnsTests(unittest.TestCase):
    def test_scoped_conditional_txt_changes_preserve_existing_dns_state(self):
        result = subprocess.run(
            [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
             str(REPOSITORY / "tests/certificates/egakumi-azure-dns-offline.ps1")],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
