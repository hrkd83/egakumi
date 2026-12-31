"""Azure 資源の基本名と、保存済み構築識別子を加えたAPIM名を確認する。

実際に配布する Bicep を公式コンパイラーで ARM に変換し、基盤の本体と各
モジュールの既定値を照合する。Azure への接続や資源の作成は行わない。
名前の切り詰めや実行ごとの識別子変更は、Entra に事前登録する URI と実資源の
不整合を招くため、設定検査とは別に生成結果の契約も確認する。
"""
from hashlib import sha256
import unittest

from tests import REPOSITORY
from tests.network.test_parameter_ip_ownership import NetworkArmExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


CORE = REPOSITORY


class ResourceNamingTests(unittest.TestCase):
    """公開名、RG 所有範囲、Storage の例外表記を一つの命名規則で検査する。"""

    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('infra/main.bicep')
        cls.variables = cls.template["variables"]

    @classmethod
    def module(cls, name):
        """main から実際に呼び出される埋め込み ARM モジュールを取得する。"""
        resource = next(item for item in template_resources(cls.template)
                        if item["type"] == "Microsoft.Resources/deployments"
                        and item["name"] == "[format('{0}-" + name + "', variables('stem'))]")
        return resource["properties"]["template"]

    def test_service_names_and_owned_groups_use_environment_product(self):
        self.assertEqual(self.variables["stem"],
                         "[format('{0}-{1}', variables('environmentName'), variables('product'))]")
        expected_names = {
            "keyVault": "[format('kv-{0}-app', variables('stem'))]",
            "documentIntelligence": "[format('di-{0}', variables('stem'))]",
        }
        foundry_families = (("foundryLanguage", "language"), ("foundryAudio", "audio"),
                            ("foundryCreative", "creative"), ("foundryWorkflow", "workflow"))
        for key, suffix in foundry_families:
            expected_names[key] = f"[format('aif-{{0}}-{suffix}', variables('stem'))]"
        expected_names["projects"] = {suffix: f"[format('proj-{{0}}-{suffix}', variables('stem'))]"
                                      for _, suffix in foundry_families}
        expected_names["apimVault"] = "[format('kv-{0}-api', variables('stem'))]"
        expected_names["apim"] = "[format('apim-{0}-{1}', variables('stem'), parameters('configuration').services.apimInstanceId)]"
        self.assertEqual(self.variables["serviceNames"], expected_names)
        storage = self.module("certificate-storage")
        vaults = {item["name"] for item in template_resources(storage) if item["type"] == "Microsoft.KeyVault/vaults"}
        self.assertEqual(vaults, {
            "[format('kv-{0}-tls', parameters('stem'))]",
        })
        self.assertEqual(storage["outputs"]["vaultName"]["value"], "[format('kv-{0}-tls', parameters('stem'))]")
        cleanup = self.template["outputs"]["cleanup"]["value"]
        self.assertEqual(cleanup["certificateVaultName"], "[format('kv-{0}-tls', variables('stem'))]")
        self.assertEqual(cleanup["serviceResourceIds"]["documentIntelligence"],
                         "[resourceId(subscription().subscriptionId, format('rg-{0}-svc', variables('stem')), "
                         "'Microsoft.CognitiveServices/accounts', variables('serviceNames').documentIntelligence)]")
        for service, vault_name in (
            ("keyVault", "variables('serviceNames').keyVault"),
            ("apimVault", "variables('serviceNames').apimVault"),
            ("certificateVault", "format('kv-{0}-tls', variables('stem'))"),
        ):
            with self.subTest(service=service):
                self.assertEqual(
                    cleanup["serviceResourceIds"][service],
                    "[resourceId(subscription().subscriptionId, format('rg-{0}-svc', variables('stem')), "
                    f"'Microsoft.KeyVault/vaults', {vault_name})]")
        groups = [item for item in template_resources(self.template)
                  if item["type"] == "Microsoft.Resources/resourceGroups"]
        self.assertEqual({item["name"] for item in groups}, {
            "[format('rg-{0}-" + kind + "', variables('stem'))]"
            for kind in ("id", "nw", "monitor", "svc", "maint")
        })

    def test_module_defaults_keep_the_same_environment_product_order(self):
        expected = "[format('{0}-{1}', parameters('environmentName'), parameters('productName'))]"
        for name in ("monitoring", "management"):
            with self.subTest(module=name):
                self.assertEqual(self.module(name)["parameters"]["resourceStem"]["defaultValue"], expected)
        gateway = compile_bicep('infra/modules/ingress/application-gateway.bicep')
        self.assertEqual(gateway["parameters"]["resourceStem"]["defaultValue"], expected)

    def test_broker_core_outputs_and_dns_share_the_dedicated_platform(self):
        template = self.module("broker-platform")
        environment, = [item for item in template_resources(template) if item["type"] == "Microsoft.App/managedEnvironments"]
        self.assertEqual(environment["name"], "[format('cae-{0}-broker', parameters('stem'))]")
        self.assertEqual(environment["properties"]["vnetConfiguration"], {
            "infrastructureSubnetId": "[parameters('subnetId')]", "internal": True,
        })
        self.assertEqual(environment["properties"]["publicNetworkAccess"], "Disabled")
        dns = next(item for item in template_resources(self.template)
                   if item["name"] == "[format('{0}-broker-dns', variables('stem'))]")
        for parameter, output in (("defaultDomain", "defaultDomain"), ("staticIp", "privateIp")):
            value = dns["properties"]["parameters"][parameter]["value"]
            self.assertIn("-broker-platform", value)
            self.assertIn(f".outputs.platform.value.{output}", value)
        for key in ("brokerEnvironmentName", "brokerEnvironmentId", "brokerEnvironmentDomain", "brokerSubnetId"):
            self.assertIn(key, self.template["outputs"]["gatewayFoundation"]["value"])

    def test_storage_names_remove_only_hyphens_and_retain_collector_purpose(self):
        monitoring = self.module("monitoring")
        for document_location in ("japaneast", "japanwest", "westus"):
            with self.subTest(document_location=document_location):
                suffix = sha256(document_location.encode('ascii')).hexdigest()[:5]
                document_storage_name = f"sttestegakumid{suffix}"
                parameters = {"resourceStem": "test-egakumi", "location": "japaneast",
                              "documentIntelligenceLocation": document_location,
                              "documentIntelligenceAuditStorageName": document_storage_name}
                accounts = NetworkArmExpression("[variables('auditAccounts')]", monitoring).evaluate(parameters)
                self.assertEqual(accounts, [
                    {"key": "collectPlatform", "name": "sttestegakumiplat", "location": "japaneast"},
                    {"key": "collectDocumentIntelligence", "name": document_storage_name, "location": document_location},
                ])
        certificate = self.module("certificate-storage")
        account, = [resource for resource in template_resources(certificate)
                    if resource["type"] == "Microsoft.Storage/storageAccounts"]
        expression = NetworkArmExpression("[true()]", certificate)
        self.assertEqual(expression.resolve(account["name"], {"stem": "test-egakumi"}), "sttestegakumicert")

    def test_maintenance_storage_is_a_private_versioned_container_in_the_maintenance_group(self):
        deployment = next(item for item in template_resources(self.template)
                          if item["name"] == "[format('{0}-maintenance-storage', variables('stem'))]")
        self.assertEqual(deployment["resourceGroup"], "[format('rg-{0}-maint', variables('stem'))]")
        parameters = deployment["properties"]["parameters"]
        self.assertIn("maintenance-blob-logs", parameters["diagnosticSettingProperties"]["value"])
        self.assertIn("maint", parameters["tags"]["value"])
        template = self.module("maintenance-storage")
        resources = list(template_resources(template))
        self.assertCountEqual([item["type"] for item in resources], [
            "Microsoft.Storage/storageAccounts", "Microsoft.Storage/storageAccounts/blobServices",
            "Microsoft.Storage/storageAccounts/blobServices/containers", "Microsoft.Insights/diagnosticSettings"])
        account = next(item for item in resources if item["type"] == "Microsoft.Storage/storageAccounts")
        expression = NetworkArmExpression("[true()]", template)
        self.assertEqual(expression.resolve(account["name"], {"stem": "test-egakumi"}), "sttestegakumiops")
        self.assertEqual(account["kind"], "StorageV2")
        self.assertEqual(account["properties"], {
            "publicNetworkAccess": "Disabled", "allowBlobPublicAccess": False, "allowSharedKeyAccess": False,
            "supportsHttpsTrafficOnly": True, "minimumTlsVersion": "TLS1_2", "defaultToOAuthAuthentication": True,
            "networkAcls": {"bypass": "None", "defaultAction": "Deny", "ipRules": [], "virtualNetworkRules": []}})
        service = next(item for item in resources if item["type"].endswith("/blobServices"))
        self.assertEqual(service["properties"], {
            "isVersioningEnabled": True, "deleteRetentionPolicy": {"enabled": True, "days": 30},
            "containerDeleteRetentionPolicy": {"enabled": True, "days": 30}})
        container = next(item for item in resources if item["type"].endswith("/containers"))
        self.assertEqual(container["properties"], {"publicAccess": "None"})
        self.assertIn("maintenance", container["name"])
        diagnostics = next(item for item in resources if item["type"].endswith("/diagnosticSettings"))
        self.assertIn("/blobServices", diagnostics["scope"])
        self.assertEqual(diagnostics["name"], "core-audit")
        self.assertIn("privateEndpointId", self.template["outputs"]["maintenanceStorage"]["value"])

    def test_management_keeps_the_azure_resource_name_and_a_windows_length_host_name(self):
        management = self.module("management")
        vm, = [resource for resource in template_resources(management)
               if resource["type"] == "Microsoft.Compute/virtualMachines"]
        self.assertEqual(vm["name"], "[format('vm-{0}-management', parameters('resourceStem'))]")
        self.assertEqual(management["variables"]["computerName"],
                         "[format('mg-{0}', take(uniqueString(resourceGroup().id, parameters('resourceStem')), 12))]")
        self.assertIn("'computerName', variables('computerName')", vm["properties"]["osProfile"])


if __name__ == "__main__":
    unittest.main()
