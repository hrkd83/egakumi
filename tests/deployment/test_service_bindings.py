"""APIM・Foundry・ProjectのAzure RBAC割当を検証する。

Bicepコンパイル結果のrole ID・scope・principalを照合し、組み込みロールを必要な対象へ付ける構造を確認する。Entraの管理ロールは作成しない。
"""

from tests.support.bicep_helpers import compile_bicep

import unittest
from uuid import UUID

from tests.support.configuration_fixtures import fixture
from deployment.helpers import diagnostics
from deployment.helpers.configuration import normalize_configuration
from tests.network.test_parameter_ip_ownership import NetworkArmExpression
from tests import REPOSITORY


CORE = REPOSITORY
LANGUAGE_READER = "7628b7b8-a8b2-4cdc-b46f-e9b35248918e"


class ServiceBindingDeploymentTests(unittest.TestCase):
    """APIM・Foundry・ProjectのAzure RBAC割当を検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""
    @classmethod
    def setUpClass(cls):
        cls.templates = {
            'bindings': compile_bicep('infra/modules/services/service-bindings.bicep'),
            'main': compile_bicep('infra/main.bicep'),
            'services': compile_bicep('infra/modules/services/services.bicep'),
            'public_ingress': compile_bicep('infra/modules/ingress/public-ingress.bicep'),
            'certificate_storage': compile_bicep('infra/modules/certificates/certificate-storage.bicep'),
            'registry': compile_bicep('infra/modules/container-apps/portal-registry.bicep'),
            'gateway': compile_bicep('apps/api-gateway/deploy/main.bicep'),
        }

    def test_pii_uses_builtin_language_reader_at_exact_foundry_account_for_apim(self):
        template = self.templates["bindings"]
        resources = template["resources"]
        resources = list(resources.values()) if isinstance(resources, dict) else resources
        self.assertIn(LANGUAGE_READER, template["variables"]["languageReaderRoleId"])
        grants = [resource for resource in resources if resource.get("properties", {}).get("roleDefinitionId") == "[variables('languageReaderRoleId')]"]
        self.assertEqual(len(grants), 1)
        grant = grants[0]
        self.assertEqual(grant["type"], "Microsoft.Authorization/roleAssignments")
        self.assertEqual(grant["scope"], "[resourceId('Microsoft.CognitiveServices/accounts', parameters('names').foundryLanguage)]")
        self.assertEqual(grant["properties"]["principalId"], "[parameters('principalIds').apim]")
        self.assertEqual(grant["properties"]["principalType"], "ServicePrincipal")

    def test_shared_project_is_a_child_of_the_language_account_only(self):
        names = self.templates["main"]["variables"]["serviceNames"]
        for key, suffix in (("foundryLanguage", "language"), ("foundryAudio", "audio"),
                            ("foundryCreative", "creative"), ("foundryWorkflow", "workflow")):
            self.assertEqual(names[key], f"[format('aif-{{0}}-{suffix}', variables('stem'))]")
        self.assertEqual(names["project"], "[format('proj-{0}', variables('stem'))]")
        template = self.templates["services"]
        project_type = "Microsoft.CognitiveServices/accounts/projects"
        project, = [item for item in template["resources"] if item["type"] == project_type]
        self.assertEqual(project["name"], "[format('{0}/{1}', parameters('names').foundryLanguage, parameters('names').project)]")
        self.assertEqual(project["identity"], {"type": "SystemAssigned"})
        model_foundry, = [item for item in template["resources"]
                           if item.get("copy", {}).get("name") == "modelFoundries"]
        self.assertNotIn(project_type, {item["type"] for item in model_foundry["properties"]["template"]["resources"]})

    def test_document_intelligence_has_a_private_account_and_dedicated_apim_role(self):
        main = self.templates["main"]
        names = main["variables"]["serviceNames"]
        self.assertEqual(names["documentIntelligence"], "[format('aif-{0}-document', variables('stem'))]")
        services = self.templates["services"]
        document, = [item for item in services["resources"]
                     if item["type"] == "Microsoft.CognitiveServices/accounts" and item["kind"] == "FormRecognizer"]
        self.assertEqual(document["name"], "[parameters('names').documentIntelligence]")
        self.assertEqual(document["sku"], {"name": "S0"})
        document_name = "aif-test-fixture-document"
        properties = NetworkArmExpression(document["properties"], services).evaluate(
            {"names": {"documentIntelligence": document_name}})
        self.assertEqual(properties["customSubDomainName"], document_name)
        self.assertTrue(properties["disableLocalAuth"])
        self.assertEqual(properties["publicNetworkAccess"], "Disabled")
        self.assertEqual(properties["networkAcls"], {
            "defaultAction": "Deny", "ipRules": [], "virtualNetworkRules": []})
        self.assertNotIn("allowProjectManagement", properties)

        scope = "[resourceId('Microsoft.CognitiveServices/accounts', parameters('names').documentIntelligence)]"
        document_diagnostics = {item["name"]: item["properties"] for item in services["resources"]
                                if item.get("scope") == scope}
        self.assertEqual(document_diagnostics, {
            "core-audit": "[parameters('diagnosticSettingProperties')['document-audit']]",
            "core-metrics": "[parameters('diagnosticSettingProperties')['document-metrics']]",
        })
        grants = self.templates["bindings"]["resources"]
        grants = grants.values() if isinstance(grants, dict) else grants
        grant, = [item for item in grants if item.get("scope") == scope]
        self.assertNotIn("condition", grant)
        self.assertEqual(grant["properties"], {
            "principalId": "[parameters('principalIds').apim]",
            "principalType": "ServicePrincipal",
            "roleDefinitionId": "[variables('cognitiveServicesUserRoleId')]",
        })

    def test_certificate_worker_is_scoped_to_the_isolated_vault(self):
        template = self.templates["certificate_storage"]
        self.assertNotIn("managementPrincipalId", template["parameters"])
        self.assertNotIn("managementPrincipalId", self.templates["bindings"]["parameters"])
        grants = [resource for resource in template["resources"]
                  if resource["type"] == "Microsoft.Authorization/roleAssignments"
                  and resource.get("properties", {}).get("principalId") == "[parameters('tlsPrincipalId')]"
                  and "Microsoft.KeyVault/vaults" in resource.get("scope", "")]
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0]["scope"], "[resourceId('Microsoft.KeyVault/vaults', format('kv-{0}-tls', parameters('stem')))]")
        self.assertEqual(grants[0]["properties"]["principalType"], "ServicePrincipal")

    def test_public_tls_and_portal_cannot_write_each_others_receipts(self):
        grants = [row for row in self.templates["certificate_storage"]["resources"]
                  if row["type"] == "Microsoft.Authorization/roleAssignments"
                  and "certificate-state-blob-operator" in row["properties"]["roleDefinitionId"]]
        self.assertEqual(len(grants), 2)
        self.assertTrue(all("storageAccounts/blobServices/containers" in row["scope"] for row in grants))
        scopes = {row["properties"]["principalId"]: row["scope"] for row in grants}
        self.assertIn("'certificate-jobs'", scopes["[parameters('tlsPrincipalId')]"])
        self.assertNotIn("'portal-certificate-state'", scopes["[parameters('tlsPrincipalId')]"])
        self.assertIn("'portal-certificate-state'", scopes["[parameters('portalPrincipalId')]"])
        self.assertNotIn("'certificate-jobs'", scopes["[parameters('portalPrincipalId')]"])

    def test_private_registry_preserves_restrictions_with_managed_identity_pull(self):
        registry, = [row for row in self.templates["registry"]["resources"]
                     if row["type"] == "Microsoft.ContainerRegistry/registries"]
        self.assertEqual(registry["apiVersion"], "2025-11-01")
        self.assertEqual(registry["sku"]["name"], "Premium")
        self.assertEqual(registry["properties"], {
            "adminUserEnabled": False,
            "publicNetworkAccess": "Disabled",
            "networkRuleBypassOptions": "None",
            "networkRuleBypassAllowedForTasks": False,
            "dataEndpointEnabled": True,
            "anonymousPullEnabled": False,
            "roleAssignmentMode": "LegacyRegistryPermissions",
            "policies": {"azureADAuthenticationAsArmPolicy": {"status": "enabled"}},
        })

    def test_cm_uses_builtin_apim_contributor_only_at_the_provider_scope(self):
        roles = []
        login_templates = []
        def walk(value):
            if isinstance(value, dict):
                if value.get("type") == "Microsoft.Authorization/roleDefinitions":
                    roles.append(value)
                if "apiManagementContributorRoleId" in value.get("variables", {}):
                    login_templates.append(value)
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(self.templates["main"])
        self.assertEqual(login_templates, [])
        # 基盤の保守用カスタムロールと、CM用provider権限を分けて確認する。
        roles.clear()
        walk(self.templates["gateway"])
        signer, = roles
        self.assertEqual(signer["condition"], "[not(empty(parameters('oboKeyName')))]")
        permission, = signer["properties"]["permissions"]
        self.assertEqual(permission["actions"], [])
        self.assertEqual(permission["dataActions"], ["Microsoft.KeyVault/vaults/keys/sign/action"])
        # APIMがトークンを取得し、brokerが接続を作成するため、それぞれ同じ限定ロールを使います。
        self.assertEqual(len(login_templates), 2)
        self.assertEqual(login_templates[0], login_templates[1])
        template = login_templates[0]
        self.assertEqual(template["variables"]["apiManagementContributorRoleId"],
                         "[subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '312a565d-c81f-4fd8-895a-4e21e48d571c')]")
        self.assertEqual(len(template["resources"]), 1)
        grant = template["resources"][0]
        self.assertEqual(grant["type"], "Microsoft.Authorization/roleAssignments")
        provider_scope = "resourceId('Microsoft.ApiManagement/service/authorizationProviders', parameters('apimName'), parameters('providerName'))"
        self.assertEqual(grant["scope"], "[" + provider_scope + "]")
        self.assertEqual(grant["name"], "[guid(" + provider_scope + ", parameters('apimPrincipalId'), variables('apiManagementContributorRoleId'))]")
        self.assertEqual(grant["properties"], {
            "roleDefinitionId": "[variables('apiManagementContributorRoleId')]",
            "principalId": "[parameters('apimPrincipalId')]",
            "principalType": "ServicePrincipal"})
        self.assertNotIn("piiRoleDefinitionId", self.templates["main"]["outputs"]["cleanup"]["value"])
        self.assertNotIn("piiRoleDefinitionResourceId", self.templates["bindings"].get("outputs", {}))


    def test_core_bindings_exclude_tool_host_roles_and_provision_only_owned_app_platforms(self):
        """基盤で共用ACRと各専用ACA環境を作り、Gateway配備でBroker本体を作る。"""
        template = self.templates["bindings"]
        self.assertNotIn("containerAppOperators", template["parameters"])
        self.assertNotIn("containerAppsOperatorRoleId", template.get("variables", {}))
        self.assertNotIn("containerAppOperators", self.templates["main"]["parameters"])

        def hosts(value):
            result = []
            if isinstance(value, dict):
                if value.get("type", "").startswith(("Microsoft.App/", "Microsoft.ContainerRegistry/")):
                    result.append((value["type"], value.get("name")))
                for item in value.values():
                    result.extend(hosts(item))
            elif isinstance(value, list):
                for item in value:
                    result.extend(hosts(item))
            return sorted(result)

        self.assertEqual(hosts(template), [])
        portal_modules = [resource for resource in self.templates["main"]["resources"]
                          if resource.get("name") in {
                              "[format('{0}-portal', variables('stem'))]",
                              "[format('{0}-portal-registry', variables('stem'))]",
                          }]
        self.assertEqual(len(portal_modules), 2)
        portal_hosts = hosts(portal_modules)
        self.assertEqual({resource_type for resource_type, _ in portal_hosts}, {
            "Microsoft.App/containerApps",
            "Microsoft.App/managedEnvironments",
            "Microsoft.ContainerRegistry/registries",
        })
        dedicated_modules = {
            "certificate-environment": "certificate",
            "broker-platform": "broker",
            "payload-environment": "audit",
        }
        dedicated_hosts = []
        for module_name, environment_name in dedicated_modules.items():
            with self.subTest(platform=environment_name):
                dedicated, = [
                    resource for resource in self.templates["main"]["resources"]
                    if resource.get("name") == f"[format('{{0}}-{module_name}', variables('stem'))]"
                ]
                expected = ("Microsoft.App/managedEnvironments",
                            f"[format('cae-{{0}}-{environment_name}', parameters('stem'))]")
                self.assertEqual(hosts(dedicated), [expected])
                dedicated_hosts.append(expected)
        self.assertEqual(hosts(self.templates["main"]), sorted(portal_hosts + dedicated_hosts))
        self.assertIn(("Microsoft.App/containerApps", "[format('ca-{0}-credentials', parameters('stem'))]"),
                      hosts(self.templates["gateway"]))

    def test_vaults_remain_separate_and_private(self):
        """用途別Vaultの公開アクセス、管理面例外とRBACを確認する。"""
        services_template = self.templates["services"]
        tls_template = self.templates["certificate_storage"]
        options = {'tenantId': str(UUID(int=1)), 'vaultSkuName': 'standard', 'vaultRetentionDays': 90,
                   'vaultPurgeProtection': True}
        for template, name, bypass in (
            (services_template, "[parameters('names').keyVault]", "None"),
            (services_template, "[parameters('names').apimVault]", "AzureServices"),
            (tls_template, "[format('kv-{0}-tls', parameters('stem'))]", "AzureServices"),
            (tls_template, "[format('kv-{0}-obo', parameters('stem'))]", "None"),
        ):
            vault, = [item for item in template["resources"]
                      if item["type"] == "Microsoft.KeyVault/vaults" and item["name"] == name]
            properties = NetworkArmExpression(vault["properties"], template).evaluate(options)
            self.assertEqual(properties['publicNetworkAccess'], 'Disabled')
            self.assertEqual(properties['networkAcls'], {
                'defaultAction': 'Deny', 'bypass': bypass, 'ipRules': [], 'virtualNetworkRules': []})
            self.assertTrue(properties['enableRbacAuthorization'])
            self.assertTrue(properties['enablePurgeProtection'])
        foundry_properties = NetworkArmExpression(
            services_template["variables"]["foundryAccountProperties"], services_template).evaluate({})
        self.assertEqual(foundry_properties["publicNetworkAccess"], "Disabled")
        self.assertTrue(foundry_properties["disableLocalAuth"])
        self.assertEqual(foundry_properties["networkAcls"]["bypass"], "None")
        model_foundry, = [item for item in services_template["resources"]
                          if item["type"] == "Microsoft.Resources/deployments"
                          and item.get("copy", {}).get("name") == "modelFoundries"]
        self.assertEqual(model_foundry["properties"]["parameters"]["accountProperties"]["value"],
                         "[variables('foundryAccountProperties')]")
        config = normalize_configuration(fixture())
        setting = diagnostics.canonical_settings(config, 'core')['apim-vault-logs']
        self.assertEqual(setting['properties']['logs'], [{'category': 'AuditEvent', 'enabled': True}])
        diagnostic, = [item for item in services_template['resources']
                       if item.get('properties') == "[parameters('diagnosticSettingProperties')['apim-vault-logs']]"]
        self.assertEqual(diagnostic['scope'], "[resourceId('Microsoft.KeyVault/vaults', parameters('names').apimVault)]")

    def test_public_tls_vault_delivers_audit_events_to_the_existing_sinks(self):
        template = self.templates['certificate_storage']
        config = normalize_configuration(fixture())
        destinations = diagnostics.canonical_settings(config, 'core')['certificate-vault-logs']['properties']
        setting, = [item for item in template['resources'] if item['type'] == 'Microsoft.Insights/diagnosticSettings'
                    and item['properties'] == "[parameters('diagnosticSettingProperties')['certificate-vault-logs']]"]
        self.assertEqual(setting['scope'], "[resourceId('Microsoft.KeyVault/vaults', format('kv-{0}-tls', parameters('stem')))]")
        self.assertEqual(setting['name'], 'core-audit')
        self.assertEqual(destinations['logs'], [{'category': 'AuditEvent', 'enabled': True}])
        self.assertIn('/workspaces/', destinations['workspaceId'])
        self.assertIn('/storageAccounts/', destinations['storageAccountId'])

    def test_apim_and_appgw_use_distinct_managed_identities(self):
        """コンパイル済みの RBAC と本体を照合し、APIM と AppGW の ID を混同しない。"""
        bindings = self.templates["bindings"]
        resources = bindings["resources"]
        resources = list(resources.values()) if isinstance(resources, dict) else resources
        grants = [item for item in resources
            if item.get("properties", {}).get("roleDefinitionId") == "[variables('secretsUserRoleId')]"
            and item.get("properties", {}).get("principalId") == "[parameters('principalIds').apim]"]
        self.assertEqual(len(grants), 1)
        self.assertIn("4633458b-17de-408a-b874-0445c86b69e6", bindings["variables"]["secretsUserRoleId"])
        self.assertEqual(grants[0]["scope"], "[resourceId('Microsoft.KeyVault/vaults', parameters('names').apimVault)]")
        self.assertEqual(grants[0]["properties"]["principalType"], "ServicePrincipal")
        ingress = self.templates["public_ingress"]
        certificate_reader, = [item for item in ingress["resources"]
                               if item.get("name") == "[format('{0}-public-certificate-reader', parameters('gatewayPlan').resourceStem)]"]
        reader_parameters = certificate_reader["properties"]["parameters"]
        self.assertEqual(reader_parameters["vaultName"]["value"], "[parameters('gatewayPlan').certificateVaultName]")
        self.assertEqual(reader_parameters["certificateName"]["value"], "[parameters('gatewayPlan').certificateName]")
        self.assertEqual(reader_parameters["principalId"]["value"], "[parameters('gatewayPlan').certificateReaderPrincipalId]")
        certificate_grant, = certificate_reader["properties"]["template"]["resources"]
        self.assertEqual(certificate_grant["scope"],
                         "[resourceId('Microsoft.KeyVault/vaults/secrets', parameters('vaultName'), parameters('certificateName'))]")
        self.assertEqual(certificate_grant["properties"]["principalId"], "[parameters('principalId')]")

        found = []
        def walk(value):
            if isinstance(value, dict):
                if value.get("type") in ("Microsoft.ApiManagement/service", "Microsoft.Network/applicationGateways"):
                    found.append(value)
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(self.templates["main"])
        walk(ingress)
        # Bicep の existing APIM 参照も type を持つ。実際に identity を配備する本体を対象にする。
        apim = [item for item in found if item["type"] == "Microsoft.ApiManagement/service" and "identity" in item]
        gateways = [item for item in found if item["type"] == "Microsoft.Network/applicationGateways"]
        self.assertEqual(len(apim), 1)
        self.assertEqual(apim[0]["identity"], {"type": "SystemAssigned"})
        self.assertEqual(len(gateways), 1)
        self.assertEqual(gateways[0]["identity"]["type"], "UserAssigned")
        self.assertTrue(gateways[0]["identity"]["userAssignedIdentities"])


if __name__ == "__main__":
    unittest.main()
