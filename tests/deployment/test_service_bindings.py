"""APIM・Foundry・ProjectのAzure RBAC割当を検証する。

Bicepコンパイル結果のrole ID・scope・principalを照合し、組み込みロールを必要な対象へ付ける構造を確認する。Entraの管理ロールは作成しない。
"""

from tests.support.bicep_helpers import compile_bicep

import unittest
from uuid import UUID

from tests.support.configuration_fixtures import fixture
from tests.support.arm_helpers import PolicyExpression
from deployment.helpers.registry_naming import registry_name
from deployment.helpers import diagnostics
from deployment.helpers.configuration import normalize_configuration
from tests.network.test_parameter_ip_ownership import NetworkArmExpression
from tests.waf.test_ssml_waf import GatewayExpression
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
        self.assertEqual([g['properties']['principalId'] for g in grants], ["[parameters('principalIds').apim]"])
        for grant in grants:
            self.assertEqual(grant["type"], "Microsoft.Authorization/roleAssignments")
            self.assertEqual(grant["scope"], "[resourceId('Microsoft.CognitiveServices/accounts', parameters('names').foundryLanguage)]")
            self.assertEqual(grant["properties"]["principalType"], "ServicePrincipal")

    def test_receipt_database_is_private_and_defines_only_receipt_operations(self):
        template = compile_bicep('infra/modules/services/pii-receipts.bicep')
        rows = {resource['type'].rsplit('/', 1)[-1]: resource for resource in template['resources']}
        self.assertIs(template['parameters']['existingAccount']['defaultValue'], False)
        self.assertEqual(rows['databaseAccounts']['condition'], "[not(parameters('existingAccount'))]")
        for child in ('sqlDatabases', 'containers', 'sqlRoleDefinitions'):
            self.assertNotIn('condition', rows[child])
        self.assertEqual(rows['databaseAccounts']['name'], "[format('cosno-{0}-pii', parameters('stem'))]")
        self.assertEqual(template['variables']['databaseName'], "[format('cosmos-{0}-masking', parameters('stem'))]")
        self.assertEqual(rows['sqlDatabases']['properties']['resource']['id'], "[variables('databaseName')]")
        account = rows['databaseAccounts']['properties']
        self.assertEqual(account['publicNetworkAccess'], 'Disabled')
        self.assertTrue(account['disableLocalAuth'])
        data = rows['containers']['properties']['resource']
        self.assertEqual(data['partitionKey'], {'paths': ['/pk'], 'kind': 'Hash', 'version': 2})
        self.assertNotIn('defaultTtl', data)
        role = rows['sqlRoleDefinitions']['properties']['permissions'][0]['dataActions']
        prefix = 'Microsoft.DocumentDB/databaseAccounts/'
        self.assertEqual(set(role), {prefix + item for item in (
            'readMetadata', 'sqlDatabases/containers/executeQuery', 'sqlDatabases/containers/readChangeFeed',
            'sqlDatabases/containers/items/read', 'sqlDatabases/containers/items/upsert')})

    def test_existing_receipt_account_requires_the_configured_storage_contract(self):
        from unittest.mock import Mock
        from deployment.arm_response import DeploymentError
        from deployment.helpers.pii_foundation import verify_receipt_store
        from deployment.helpers.tags import resource_tags

        config = dict(resourceStem='test-example', environmentName='test', productName='example',
                      subscriptionId='<AZURE_SUBSCRIPTION_ID>', resourceGroupNames={'svc': 'rg-test-example-svc'},
                      location='japaneast')
        kind = 'Microsoft.DocumentDB/databaseAccounts'
        account_id = ('/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-test-example-svc/providers/'
                      + kind + '/cosno-test-example-pii')
        props = dict(provisioningState='Succeeded', disableLocalAuth=True, publicNetworkAccess='Disabled',
                     capabilities=[{'name': 'EnableServerless'}], minimalTlsVersion='Tls12',
                     disableKeyBasedMetadataWriteAccess=True, databaseAccountOfferType='Standard',
                     consistencyPolicy={'defaultConsistencyLevel': 'Session'},
                     locations=[dict(locationName='Japan East', failoverPriority=0)])
        missing = {'statusCode': 404, 'body': {}}
        transport = Mock()
        transport.request.return_value = missing
        self.assertIs(verify_receipt_store(config, transport, require_ready=False), False)
        for field, changed in (('minimalTlsVersion', 'Tls'), ('locations', []), ('consistencyPolicy', {}),
                               ('disableKeyBasedMetadataWriteAccess', False), ('databaseAccountOfferType', 'other'),
                               ('publicNetworkAccess', 'Enabled'), ('valid', True)):
            with self.subTest(field=field):
                account = dict(id=account_id, type=kind, location=config['location'], kind='GlobalDocumentDB',
                               tags=resource_tags(config, 'svc'), properties={**props, field: changed})
                transport.request.side_effect = [{'statusCode': 200, 'body': account}, missing]
                if field == 'valid':
                    self.assertIs(verify_receipt_store(config, transport, require_ready=False), True)
                else:
                    with self.assertRaises(DeploymentError):
                        verify_receipt_store(config, transport, require_ready=False)
        self.assertTrue(all(call.args[0] == 'GET' for call in transport.request.call_args_list))

    def test_each_foundry_has_its_own_project_and_the_language_alias(self):
        main = self.templates["main"]
        names = main["variables"]["serviceNames"]
        families = {"language": "foundryLanguage", "audio": "foundryAudio",
                    "creative": "foundryCreative", "workflow": "foundryWorkflow"}
        for suffix, key in families.items():
            self.assertEqual(names[key], f"[format('aif-{{0}}-{suffix}', variables('stem'))]")
            self.assertEqual(names["projects"][suffix], f"[format('proj-{{0}}-{suffix}', variables('stem'))]")
        self.assertEqual(set(names["projects"]), set(families))
        self.assertEqual(main["outputs"]["names"]["value"]["project"], "[variables('serviceNames').projects.language]")
        self.assertIn(".outputs.foundryProjects.value", main["outputs"]["foundryProjects"]["value"])
        template = self.templates["services"]
        project_type = "Microsoft.CognitiveServices/accounts/projects"
        project, = [item for item in template["resources"] if item["type"] == project_type]
        self.assertEqual(project["name"], "[format('{0}/{1}', parameters('names').foundryLanguage, parameters('names').projects.language)]")
        self.assertEqual(project["identity"], {"type": "SystemAssigned"})
        model_foundry, = [item for item in template["resources"]
                           if item.get("copy", {}).get("name") == "modelFoundries"]
        self.assertEqual(template["variables"]["additionalFoundries"], [
            {"key": key, "suffix": suffix} for suffix, key in families.items() if suffix != "language"
        ])
        params = model_foundry["properties"]["parameters"]
        self.assertEqual(params["accountName"]["value"], "[parameters('names')[variables('additionalFoundries')[copyIndex()].key]]")
        self.assertEqual(params["projectName"]["value"], "[parameters('names').projects[variables('additionalFoundries')[copyIndex()].suffix]]")
        sibling_template = model_foundry["properties"]["template"]
        sibling, = [item for item in sibling_template["resources"] if item["type"] == project_type]
        self.assertEqual(sibling["name"], "[format('{0}/{1}', parameters('accountName'), parameters('projectName'))]")
        self.assertEqual(sibling["identity"], {"type": "SystemAssigned"})
        self.assertEqual(sibling["dependsOn"], ["[resourceId('Microsoft.CognitiveServices/accounts', parameters('accountName'))]"])
        for foundation_template in (template, sibling_template):
            self.assertFalse(any(item["type"] == "Microsoft.CognitiveServices/accounts/deployments"
                                 for item in foundation_template["resources"]))
        audit, = [item for item in sibling_template["resources"] if item["properties"] == "[parameters('projectAuditProperties')]"]
        self.assertEqual(audit["scope"], "[resourceId('Microsoft.CognitiveServices/accounts/projects', parameters('accountName'), parameters('projectName'))]")
        projects = template["outputs"]["foundryProjects"]["value"]
        self.assertEqual(set(projects), set(families))
        self.assertEqual(projects["language"]["id"], template["outputs"]["serviceResourceIds"]["value"]["project"])
        self.assertEqual(projects["language"]["endpoint"], template["outputs"]["projectEndpoint"]["value"])
        for index, suffix in enumerate(family for family in families if family != "language"):
            self.assertIn(f"variables('additionalFoundries')[{index}].suffix", projects[suffix])
            self.assertIn(".outputs.project.value", projects[suffix])

    def test_explicit_foundry_regions_keep_projects_and_cleanup_aligned(self):
        main = self.templates["main"]
        expression = GatewayExpression("[variables('foundryLocations')]", main["variables"])
        foundry_locations = {"foundryLanguage": "japaneast", "foundryAudio": "eastus2",
                             "foundryCreative": "westus3", "foundryWorkflow": "centralus"}
        config = {"foundryLocations": foundry_locations, "documentIntelligenceLocation": "eastus",
                  "documentIntelligenceAuditStorageName": "stsynthetictestdabcde"}
        self.assertEqual(expression.evaluate({"configuration": config}), foundry_locations)

        def module_parameters(name):
            module = next(item for item in main["resources"]
                          if item.get("name") == f"[format('{{0}}-{name}', variables('stem'))]")
            return module["properties"]["parameters"]

        self.assertEqual(module_parameters("services")["foundryLocations"]["value"], "[variables('foundryLocations')]")
        for name in ("services", "monitoring"):
            expression = GatewayExpression(module_parameters(name)["documentIntelligenceLocation"]["value"], main["variables"])
            self.assertEqual(expression.evaluate({"configuration": config}), "eastus")
        storage_name = module_parameters("monitoring")["documentIntelligenceAuditStorageName"]["value"]
        self.assertEqual(GatewayExpression(storage_name, main["variables"]).evaluate({"configuration": config}),
                         "stsynthetictestdabcde")
        cleanup = main["outputs"]["cleanup"]["value"]
        self.assertIn("union(variables('foundryLocations')", cleanup["serviceLocations"])
        self.assertIn("'documentIntelligence', variables('documentIntelligenceLocation')", cleanup["serviceLocations"])
        template = self.templates["services"]
        locations = {item["type"]: item["location"] for item in template["resources"]
                     if item.get("name") in {"[parameters('names').foundryLanguage]",
                                             "[format('{0}/{1}', parameters('names').foundryLanguage, parameters('names').projects.language)]"}}
        self.assertEqual(locations, dict.fromkeys({"Microsoft.CognitiveServices/accounts",
                                                  "Microsoft.CognitiveServices/accounts/projects"},
                                                 "[parameters('foundryLocations').foundryLanguage]"))
        document = next(item for item in template["resources"] if item.get("kind") == "FormRecognizer")
        self.assertEqual(document["location"], "[parameters('documentIntelligenceLocation')]")
        sibling = next(item for item in template["resources"] if item.get("copy", {}).get("name") == "modelFoundries")
        self.assertEqual(sibling["properties"]["parameters"]["location"]["value"],
                         "[parameters('foundryLocations')[variables('additionalFoundries')[copyIndex()].key]]")
        for resource in sibling["properties"]["template"]["resources"]:
            if resource["type"].startswith("Microsoft.CognitiveServices/accounts"):
                self.assertEqual(resource["location"], "[parameters('location')]")

    def test_core_does_not_connect_foundry_tracing_before_body_access_is_verified(self):
        connection_type = "microsoft.cognitiveservices/accounts/projects/connections"
        services = self.templates["services"]
        sibling, = [item["properties"]["template"] for item in services["resources"]
                    if item.get("copy", {}).get("name") == "modelFoundries"]
        for template in (services, sibling):
            self.assertFalse(any(resource["type"].casefold() == connection_type
                                 for resource in template["resources"]))

    def test_document_intelligence_has_a_private_account_and_dedicated_apim_role(self):
        main = self.templates["main"]
        names = main["variables"]["serviceNames"]
        self.assertEqual(names["documentIntelligence"], "[format('di-{0}', variables('stem'))]")
        services = self.templates["services"]
        document, = [item for item in services["resources"]
                     if item["type"] == "Microsoft.CognitiveServices/accounts" and item["kind"] == "FormRecognizer"]
        self.assertEqual(document["name"], "[parameters('names').documentIntelligence]")
        self.assertEqual(document["sku"], {"name": "S0"})
        document_name = "di-test-fixture"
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
        grants = [resource for resource in template["resources"].values()
                  if resource["type"] == "Microsoft.Authorization/roleAssignments"
                  and resource.get("properties", {}).get("principalId") == "[parameters('tlsPrincipalId')]"
                  and "Microsoft.KeyVault/vaults" in resource.get("scope", "")]
        self.assertEqual(len(grants), 1)
        self.assertEqual(grants[0]["scope"], "[resourceId('Microsoft.KeyVault/vaults', format('kv-{0}-tls', parameters('stem')))]")
        self.assertEqual(grants[0]["properties"]["principalType"], "ServicePrincipal")

    def test_public_tls_worker_can_write_only_to_its_receipt_container(self):
        grant, = [row for row in self.templates["certificate_storage"]["resources"].values()
                  if row["type"] == "Microsoft.Authorization/roleAssignments"
                  and "certificate-state-blob-operator" in row["properties"]["roleDefinitionId"]]
        self.assertEqual(grant["properties"]["principalId"], "[parameters('tlsPrincipalId')]")
        self.assertIn("storageAccounts/blobServices/containers", grant["scope"])
        self.assertIn("'certificate-jobs'", grant["scope"])

    def test_registry_name_matches_deployment_for_short_hyphenated_and_long_names(self):
        template = self.templates["registry"]
        registry, = [row for row in template["resources"].values()
                     if row["type"] == "Microsoft.ContainerRegistry/registries"]
        for stem, expected in (("a-b", "crabapp"), ("a-b0", "crab0app"),
                               ("dev-test-app", "crdevtestappapp"),
                               ("test-abcdefghijkl", "crtestabcdefghijklapp")):
            with self.subTest(stem=stem):
                name = PolicyExpression(registry["name"], template["variables"]).evaluate({"stem": stem})
                self.assertEqual(name, expected)
                self.assertEqual(registry_name(stem), expected)

    def test_private_registry_preserves_restrictions_with_managed_identity_pull(self):
        registry, = [row for row in self.templates["registry"]["resources"].values()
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
            "roleAssignmentMode": "AbacRepositoryPermissions",
            "policies": {"azureADAuthenticationAsArmPolicy": {"status": "enabled"}},
        })

    def test_cm_connection_roles_have_exact_actions_and_provider_assignments(self):
        core = self.templates["main"]
        roles = next(item["properties"]["template"] for item in core["resources"]
                     if "credential-manager-roles" in item["name"])
        definition, = roles["resources"]
        self.assertEqual(definition["type"], "Microsoft.Authorization/roleDefinitions")
        self.assertEqual(definition["properties"]["assignableScopes"], ["[parameters('serviceGroupId')]"])
        self.assertEqual(definition["properties"]["type"], "CustomRole")
        action_prefix = "Microsoft.ApiManagement/service/authorizationProviders/authorizations/"
        actions = NetworkArmExpression(roles["variables"]["actions"], roles).evaluate({})
        self.assertEqual(actions, {
            "broker": [action_prefix + name for name in ("read", "write", "delete", "getLoginLinks/action", "*/write")],
            "reconcile": [action_prefix + name for name in ("read", "delete")],
        })
        gateway = self.templates["gateway"]
        module = next(item for item in gateway["resources"] if "cm-broker-" in item["name"])
        self.assertIn("credentialLogin", gateway["variables"]["login"])
        template = module["properties"]["template"]
        grant, = template["resources"]
        self.assertEqual(grant["type"], "Microsoft.Authorization/roleAssignments")
        self.assertIn("Microsoft.ApiManagement/service/authorizationProviders", grant["scope"])
        self.assertEqual(template["variables"]["assignments"], [
            {"principalId": "[parameters('brokerPrincipalId')]", "roleId": "[parameters('roleIds').broker]"},
            {"principalId": "[parameters('reconcilePrincipalId')]", "roleId": "[parameters('roleIds').reconcile]"},
        ])


    def test_core_bindings_exclude_tool_host_roles_and_provision_only_owned_app_platforms(self):
        """基盤で共用ACRと各専用ACA環境を作り、Gateway配備でBroker本体を作る。"""
        template = self.templates["bindings"]
        self.assertNotIn("containerAppOperators", template["parameters"])
        self.assertNotIn("containerAppsOperatorRoleId", template.get("variables", {}))
        self.assertNotIn("containerAppOperators", self.templates["main"]["parameters"])

        def hosts(value):
            result = []
            if isinstance(value, dict):
                if not value.get("existing") and value.get("type", "").startswith(("Microsoft.App/", "Microsoft.ContainerRegistry/")):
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
            "Microsoft.App/managedEnvironments/httpRouteConfigs",
            "Microsoft.ContainerRegistry/registries",
        })
        self.assertEqual([name for resource_type, name in portal_hosts
                          if resource_type == "Microsoft.App/managedEnvironments/httpRouteConfigs"],
                         ["[format('{0}/{1}', format('cae-{0}', parameters('stem')), 'ptl')]"])
        dedicated_modules = {
            "certificate-environment": ("certificate",),
            "broker-platform": ("broker",),
            "pii-platform": ("pii",),
            "payload-environment": ("audit",),
            "payload-index-environment": ("audit-index",),
        }
        dedicated_hosts = []
        for module_name, environment_names in dedicated_modules.items():
            with self.subTest(module=module_name):
                dedicated, = [
                    resource for resource in self.templates["main"]["resources"]
                    if resource.get("name") == f"[format('{{0}}-{module_name}', variables('stem'))]"
                ]
                expected = [("Microsoft.App/managedEnvironments",
                             f"[format('cae-{{0}}-{environment_name}', parameters('stem'))]")
                            for environment_name in environment_names]
                self.assertEqual(hosts(dedicated), sorted(expected))
                dedicated_hosts.extend(expected)
        self.assertEqual(hosts(self.templates["main"]), sorted(portal_hosts + dedicated_hosts))
        self.assertIn(("Microsoft.App/containerApps", "[format('ca-{0}-credentials', parameters('stem'))]"),
                      hosts(self.templates["gateway"]))

    def test_core_deploys_pii_environment_dns_and_network_together(self):
        template = self.templates["main"]
        for suffix, group in (("platform", "svc"), ("dns", "nw"), ("network", "nw")):
            with self.subTest(suffix=suffix):
                module, = [item for item in template["resources"]
                           if item["name"] == f"[format('{{0}}-pii-{suffix}', variables('stem'))]"]
                self.assertEqual(module["condition"], "[variables('deployCore')]")
                self.assertEqual(module["resourceGroup"], f"[format('rg-{{0}}-{group}', variables('stem'))]")
        self.assertIn("if(variables('deployCore'),", template["outputs"]["piiPlatform"]["value"])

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
        ):
            resources = template["resources"]
            vault, = [item for item in (resources.values() if isinstance(resources, dict) else resources)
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
        setting, = [item for item in template['resources'].values() if item['type'] == 'Microsoft.Insights/diagnosticSettings'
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
