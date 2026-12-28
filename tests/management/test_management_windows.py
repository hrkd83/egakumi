"""Windows 管理 VM と監視設定を Azure に接続せず検証する。"""
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep


def resources(template, resource_type):
    items = template["resources"]
    return [item for item in items.values() if item["type"] == resource_type] if isinstance(items, dict) else [
        item for item in items if item["type"] == resource_type
    ]


class WindowsManagementTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vm = compile_bicep("infra/modules/management/management.bicep")
        cls.monitoring = compile_bicep("infra/modules/monitoring/monitoring.bicep")

    def test_vm_provisions_the_agent_and_update_manager_without_replaying_the_password(self):
        parameters = self.vm["parameters"]
        self.assertEqual(parameters["adminPassword"]["type"].lower(), "securestring")
        vm, = resources(self.vm, "Microsoft.Compute/virtualMachines")
        self.assertEqual(parameters["existingUserAssignedIdentities"]["defaultValue"], {})
        self.assertEqual(vm["properties"]["storageProfile"]["osDisk"]["osType"], "Windows")
        self.assertEqual(vm["properties"]["securityProfile"]["securityType"], "TrustedLaunch")
        defaults = {name: definition["defaultValue"] for name, definition in parameters.items()
                    if "defaultValue" in definition}
        profile = PolicyExpression(vm["properties"]["osProfile"], {"computerName": "mg-fixture"})
        for password in ("SyntheticFixture#2", ""):
            with self.subTest(initial_creation=bool(password)):
                value = profile.evaluate({**defaults, "adminUsername": "fixtureoperator", "adminPassword": password})
                self.assertEqual(value["adminUsername"], "fixtureoperator")
                self.assertTrue(value["allowExtensionOperations"])
                self.assertEqual(value["windowsConfiguration"], {
                    "provisionVMAgent": True,
                    "enableAutomaticUpdates": True,
                    "patchSettings": {
                        "patchMode": "AutomaticByPlatform",
                        "assessmentMode": "AutomaticByPlatform",
                        "enableHotpatching": True,
                    },
                })
                if password:
                    self.assertEqual(value["adminPassword"], password)
                else:
                    self.assertNotIn("adminPassword", value)

    def test_only_reapplication_can_preserve_existing_user_assigned_identities(self):
        vm, = resources(self.vm, "Microsoft.Compute/virtualMachines")
        identity = PolicyExpression(vm["identity"], {})
        path = ("/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-shared/"
                "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-shared-example")
        for password, existing in (("SyntheticFixture#2", {}), ("SyntheticFixture#2", {path: {}}),
                                   ("", {}), ("", {path: {}})):
            with self.subTest(initial_creation=bool(password), assigned=bool(existing)):
                actual = identity.evaluate({"adminPassword": password, "existingUserAssignedIdentities": existing})
                expected = {"type": "SystemAssigned"} if password or not existing else {
                    "type": "SystemAssigned, UserAssigned", "userAssignedIdentities": existing}
                self.assertEqual(actual, expected)

    def test_vm_has_a_private_nic_entra_login_and_its_windows_monitoring_association(self):
        nic, = resources(self.vm, "Microsoft.Network/networkInterfaces")
        ip, = nic["properties"]["ipConfigurations"]
        self.assertIn("subnetId", ip["properties"]["subnet"]["id"])
        self.assertNotIn("publicIPAddress", ip["properties"])
        self.assertFalse(resources(self.vm, "Microsoft.Authorization/roleAssignments"))
        extensions = resources(self.vm, "Microsoft.Compute/virtualMachines/extensions")
        self.assertEqual({(item["properties"]["publisher"], item["properties"]["type"]) for item in extensions}, {
            ("Microsoft.Azure.ActiveDirectory", "AADLoginForWindows"),
            ("Microsoft.Azure.Monitor", "AzureMonitorWindowsAgent"),
        })
        entra_login, = [item["properties"] for item in extensions
                        if item["properties"]["type"] == "AADLoginForWindows"]
        self.assertIsNone(entra_login.get("settings"))
        association, = resources(self.vm, "Microsoft.Insights/dataCollectionRuleAssociations")
        self.assertEqual(association["properties"]["dataCollectionRuleId"],
                         "[parameters('windowsDataCollectionRuleId')]")

    def test_windows_dcr_waits_for_its_tables_and_collects_logons_updates_and_performance(self):
        rule, = [item for item in resources(self.monitoring, "Microsoft.Insights/dataCollectionRules")
                 if item.get("kind") == "Windows"]
        tables, = resources(self.monitoring, "Microsoft.OperationalInsights/workspaces/tables")
        self.assertIn(tables["copy"]["name"], rule["dependsOn"])
        sources = rule["properties"]["dataSources"]
        events, = sources["windowsEventLogs"]
        self.assertEqual(events["streams"], ["Microsoft-Event"])
        self.assertEqual(events["xPathQueries"], [
            "Security!*[System[(EventID=4624 or EventID=4625 or EventID=4634 or EventID=4647)]]",
            "Microsoft-Windows-TerminalServices-LocalSessionManager/Operational!*[System[(EventID=21 or EventID=23 or EventID=24 or EventID=25)]]",
            "System!*[System[Provider[@Name='Microsoft-Windows-WindowsUpdateClient'] and (EventID=19 or EventID=20)]]",
        ])
        counters, = sources["performanceCounters"]
        self.assertEqual(counters["streams"], ["Microsoft-Perf"])
        self.assertEqual(counters["counterSpecifiers"], [
            r"\Processor(_Total)\% Processor Time", r"\Memory\Available MBytes", r"\LogicalDisk(_Total)\% Free Space",
        ])
        self.assertEqual(rule["properties"]["dataFlows"], [{
            "streams": ["Microsoft-Event", "Microsoft-Perf"], "destinations": ["law-core"],
        }])


if __name__ == "__main__":
    unittest.main()
