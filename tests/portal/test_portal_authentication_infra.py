"""Portal配備がDBを所有し、共通基盤を変更しないことを確認する。"""
from tests.support.schema_helpers import read_schema
from tests.support.bicep_helpers import compile_bicep

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from jsonschema import Draft202012Validator
from tests import REPOSITORY


ROOT = REPOSITORY
from deployment.helpers.configuration import normalize_configuration, build_bicep_configuration, ConfigurationError
from deployment.helpers.portal_authentication import prepare_secret, remove_secret
from deployment.helpers.ingress import secret_path
from tests.support.configuration_fixtures import profile_options
from tests.support.configuration_fixtures import fixture


class PortalAuthenticationOptionsTests(unittest.TestCase):
    def test_normalization_supplies_settings_without_changing_the_input(self):
        raw = fixture()
        raw.pop("portalAuthentication", None)
        original = copy.deepcopy(raw)
        result = normalize_configuration(raw)
        self.assertEqual(raw, original)
        settings = result["portalAuthentication"]
        self.assertEqual(settings["sqlTier"], "Basic")
        self.assertEqual(settings["sqlCapacity"], 5)
        self.assertEqual(build_bicep_configuration(result)["portalAuthentication"], settings)

    def test_normalization_rejects_invalid_database_combinations(self):
        for key, value in (("sqlSkuName", "GP_Gen5_2"), ("sqlCapacity", 2),
                           ("sqlMaxSizeGB", 3), ("backupRetentionDays", 8),
                           ("zoneRedundant", True)):
            with self.subTest(key=key):
                raw = fixture()
                raw["portalAuthentication"][key] = value
                with self.assertRaises(ConfigurationError):
                    normalize_configuration(raw)

    def test_profile_settings_do_not_contain_tenant_specific_inputs(self):
        schemas = [read_schema(name.removesuffix(".schema.json"))
                   for name in ("options.schema.json", "configuration.schema.json")]
        self.assertEqual(schemas[0]["properties"]["portalAuthentication"],
                         schemas[1]["properties"]["portalAuthentication"])
        self.validator = Draft202012Validator(schemas[0]["properties"]["portalAuthentication"])
        for profile, tier in (("prod", "GeneralPurpose"), ("stg", "GeneralPurpose"), ("dev", "Basic")):
            settings = profile_options(profile, ROOT)["portalAuthentication"]
            self.assertEqual(list(self.validator.iter_errors(settings)), [])
            self.assertEqual(settings["sqlTier"], tier)
            self.assertTrue(set(settings) <= {"sqlSkuName", "sqlTier", "sqlCapacity",
                                             "sqlMaxSizeGB", "backupRetentionDays", "zoneRedundant", "backupRedundancy"})

    def test_basic_configuration_rejects_unavailable_size_retention_and_zone_features(self):
        schema = json.loads((ROOT / "infra/config/options.schema.json").read_text(encoding="utf-8"))["properties"]["portalAuthentication"]
        validator = Draft202012Validator(schema)
        basic = profile_options("dev", ROOT)["portalAuthentication"]
        for key, value in (("sqlSkuName", "GP_Gen5_2"), ("sqlCapacity", 2), ("sqlMaxSizeGB", 3),
                           ("backupRetentionDays", 8), ("zoneRedundant", True)):
            with self.subTest(key=key):
                invalid = copy.deepcopy(basic)
                invalid[key] = value
                self.assertTrue(list(validator.iter_errors(invalid)))


class PortalSigningSecretTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="portal-authentication-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1"}))
        self.config = {"subscriptionId": "11111111-1111-4111-8111-111111111111",
                       "tenantId": "22222222-2222-4222-8222-222222222222",
                       "resourceStem": "test-fixture", "environmentName": "test"}

    def write_protected(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)

    def test_signing_key_is_generated_once_and_is_separate_from_other_credentials(self):
        result = prepare_secret(self.config, self.root, self.write_protected)
        again = prepare_secret(self.config, self.root, lambda *_: self.fail("Existing key was overwritten"))
        self.assertEqual(result, again)
        self.assertRegex(result["portalAuthenticationSecret"], r"^[a-f0-9]{128}$")
        expected = self.root / ".local/test/secrets/portal-auth-test-fixture.json"
        self.assertEqual(secret_path(self.config, self.root, "portal-auth"), expected)
        self.assertTrue(expected.is_file())
        self.assertFalse(secret_path(self.config, self.root, "credential-broker").exists())
        self.assertFalse((self.root / "params").exists())

    def test_other_environment_key_cannot_be_reused_or_removed(self):
        prepare_secret(self.config, self.root, self.write_protected)
        foreign = {**self.config, "tenantId": "33333333-3333-4333-8333-333333333333"}
        with self.assertRaisesRegex(ValueError, "different environment"):
            prepare_secret(foreign, self.root, self.write_protected)
        with self.assertRaisesRegex(ValueError, "different environment"):
            remove_secret(foreign, self.root)
        self.assertTrue(secret_path(self.config, self.root, "portal-auth").is_file())

    def test_cleanup_only_removes_the_portal_key(self):
        prepare_secret(self.config, self.root, self.write_protected)
        other = secret_path(self.config, self.root, "credential-broker")
        self.write_protected(other, {"kept": True})
        remove_secret(self.config, self.root)
        self.assertFalse(secret_path(self.config, self.root, "portal-auth").exists())
        self.assertTrue(other.is_file())


class PortalAuthenticationBicepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {
            'core': compile_bicep('infra/main.bicep'),
            'portal': compile_bicep('apps/portal/deploy/main.bicep'),
        }
        cls.main = cls.templates["core"]

    def module(self, name, target="core"):
        return next(resource for resource in self.templates[target]["resources"]
                    if resource["type"] == "Microsoft.Resources/deployments"
                    and resource["name"] == "[format('{0}-" + name + "', "
                    + ("variables" if target == "core" else "parameters") + "('stem'))]")

    def test_public_tls_job_pulls_private_image_with_the_dedicated_identity(self):
        jobs = compile_bicep('infra/modules/certificates/certificate-jobs.bicep')
        resources = jobs['resources']
        if isinstance(resources, dict):
            resources = resources.values()
        job, = [resource for resource in resources if resource['type'] == 'Microsoft.App/jobs']
        parameters = jobs['parameters']
        self.assertEqual(parameters['accountEmail']['type'].casefold(), 'securestring')
        self.assertIn('imageDigest', parameters)
        self.assertIn('identitySettings', json.dumps(job['properties']['configuration']))
        self.assertEqual(job['properties']['configuration']['triggerType'], 'Schedule')
        container, = job['properties']['template']['containers']
        self.assertIn({'name': 'CERTIFICATE_MODE', 'value': 'tls'}, container['env'])

    def test_portal_federation_and_api_token_storage_have_distinct_identities(self):
        portal = self.module('portal-auth-identity')['properties']
        storage = self.module('portal-api-auth-identity')['properties']
        self.assertEqual(portal['template']['parameters']['purpose']['defaultValue'], 'portal-auth')
        self.assertEqual(storage['parameters']['purpose']['value'], 'portal-api-auth')
        for module in (portal, storage):
            template = module['template']
            identity, = template['resources']
            self.assertEqual(identity['type'], 'Microsoft.ManagedIdentity/userAssignedIdentities')
            self.assertEqual(identity['name'], "[format('id-{0}-{1}', parameters('stem'), parameters('purpose'))]")
            self.assertEqual(set(template['outputs']['identity']['value']), {'id', 'clientId', 'principalId'})
        self.assertIn('authIdentity', self.main['outputs']['portal']['value'])
        self.assertIn('apiAuthIdentity', self.main['outputs']['portal']['value'])
        reader, = [item for item in self.templates['portal']['resources']
                   if item['type'] == 'Microsoft.Authorization/roleAssignments']
        self.assertEqual(reader['properties']['principalId'], "[parameters('apiAuthentication').identity.principalId]")
        self.assertIn('Microsoft.KeyVault/vaults/secrets', reader['scope'])
        self.assertIn('core-portal-api-auth-key', reader['scope'])

    def test_graph_obo_foundation_provides_the_federated_client_identity(self):
        template = self.module('graph-obo-identity')['properties']['template']
        identity, = template['resources']
        self.assertEqual(identity['type'], 'Microsoft.ManagedIdentity/userAssignedIdentities')
        self.assertEqual(identity['name'], "[format('id-{0}-graph-obo', parameters('stem'))]")
        self.assertEqual(set(template['outputs']['identity']['value']), {'id', 'clientId', 'principalId'})
        self.assertIn('graphOboIdentity', self.main['outputs']['gatewayFoundation']['value'])

    def test_core_owns_the_separate_portal_database_and_basic_sku(self):
        sql = self.module("credential-sql")["properties"]["template"]
        definition = sql["variables"]["databases"][1]
        self.assertEqual(definition, {"name": "[format('sqldb-{0}-portal', parameters('stem'))]",
                                      "settings": "[parameters('portalDatabaseSettings')]"})
        database, = [item for item in sql["resources"] if item["type"] == "Microsoft.Sql/servers/databases"]
        self.assertIn("'Basic'", database["sku"])
        self.assertIn("'family', 'Gen5'", database["sku"])
        self.assertEqual(self.templates["portal"]["outputs"]["databaseId"]["value"], "[parameters('databaseResourceId')]")

    def test_secret_read_rights_are_scoped_to_each_workload(self):
        resources = self.module("portal-signing-secret", "portal")["properties"]["template"]["resources"]
        secrets = [item for item in resources if item["type"] == "Microsoft.KeyVault/vaults/secrets"]
        secret, = secrets
        self.assertIn("core-portal-auth-secret", secret["name"])
        self.assertEqual(secret["condition"], "[not(empty(parameters('signingSecret')))]")
        role, = [item for item in resources if item["type"] == "Microsoft.Authorization/roleAssignments"]
        self.assertIn("Microsoft.KeyVault/vaults/secrets", role["scope"])
        self.assertIn("core-portal-auth-secret", role["scope"])
        self.assertEqual(role["properties"]["principalId"], "[parameters('runtimeIdentity').principalId]")
        self.assertNotIn("Microsoft.Authorization/roleDefinitions", {item["type"] for item in resources})

    def test_existing_portal_identity_and_schema_identity_are_reused(self):
        identity = self.module("portal-identity")["properties"]["template"]
        names = [item["name"] for item in identity["resources"]]
        self.assertEqual(names, ["[format('id-{0}-portal-pull', parameters('stem'))]"])
        self.assertEqual(set(identity["outputs"]["identity"]["value"]), {"id", "name", "principalId", "clientId"})
        sql = self.module("credential-sql")["properties"]["template"]
        server, = [item for item in sql["resources"] if item["type"] == "Microsoft.Sql/servers"]
        self.assertEqual(server["properties"]["publicNetworkAccess"], "Disabled")
        self.assertIs(server["properties"]["administrators"]["azureADOnlyAuthentication"], True)
        self.assertEqual(server["properties"]["administrators"]["sid"], "[parameters('administration').entraDbaGroupId]")
        self.assertEqual(server["properties"]["administrators"]["principalType"], "Group")
        self.assertEqual(self.templates["portal"]["parameters"]["signingSecret"]["type"].lower(), "securestring")
        self.assertNotIn("authentication", self.main["outputs"]["portal"]["value"])
        for key in ("runtimeIdentity", "schemaIdentity", "sharedSqlServer", "sharedSqlServerId", "sharedSqlPrivateEndpointId",
                    "databaseName", "databaseId"):
            self.assertIn(key, self.main["outputs"]["portal"]["value"])

    def test_migration_is_manual_and_application_only_follows_explicit_second_phase(self):
        portal = self.templates["portal"]
        self.assertIs(portal["parameters"]["deployApplication"]["defaultValue"], False)
        app = self.module("portal-application", "portal")
        self.assertEqual(app["condition"], "[parameters('deployApplication')]")
        schema = self.module("portal-schema-job", "portal")["properties"]["template"]
        migration, = [item for item in schema["resources"].values() if item["type"] == "Microsoft.App/jobs"]
        self.assertNotIn("condition", migration)
        self.assertEqual(migration["name"], "[format('caj-{0}-psql', parameters('stem'))]")
        config = migration["properties"]["configuration"]
        self.assertEqual(config["triggerType"], "Manual")
        self.assertEqual(config["replicaRetryLimit"], 0)
        self.assertEqual(config["manualTriggerConfig"]["parallelism"], 1)
        self.assertEqual(schema["variables"]["variables"]["AZURE_CLIENT_ID"], "[parameters('schemaIdentity').clientId]")
        self.assertEqual(schema["variables"]["variables"]["PORTAL_SQL_RUNTIME_CLIENT_ID"], "[parameters('runtimeIdentity').clientId]")
        self.assertEqual(schema["variables"]["variables"]["PORTAL_SQL_RUNTIME_USER_NAME"],
                         "[parameters('runtimeIdentity').name]")
        self.assertEqual(migration["identity"]["userAssignedIdentities"],
                         {"[format('{0}', parameters('schemaIdentity').id)]": {}})
        container = migration["properties"]["template"]["containers"][0]
        self.assertIn("scripts/migrate-auth.ts", container["command"])
        image_access, = [item for item in schema["resources"].values() if item["type"] == "Microsoft.Authorization/roleAssignments"]
        self.assertEqual(image_access["properties"]["principalId"], "[parameters('schemaIdentity').principalId]")
        self.assertIn("Microsoft.ContainerRegistry/registries", image_access["scope"])
        self.assertIn("b93aa761-3e63-49ed-ac28-beffa264f7ac", json.dumps(schema["variables"]))
        self.assertEqual(image_access["properties"]["conditionVersion"], "2.0")
        self.assertIn("'portal'", image_access["properties"]["condition"])

    def test_portal_ingress_keeps_the_configured_long_request_budget(self):
        ingress = compile_bicep('infra/modules/ingress/public-ingress.bicep')
        resources = ingress['resources']
        if isinstance(resources, dict):
            resources = resources.values()
        gateway = next(item for item in resources if "{0}-gateway" in item.get('name', ''))
        self.assertEqual(gateway["properties"]["parameters"]["backendRequestTimeoutSeconds"],
                         {"value": "[parameters('gatewayPlan').backendRequestTimeoutSeconds]"})
        self.assertIn("variables('gatewayConfig').backendRequestTimeoutSeconds",
                      self.main['variables']['gatewayPlan']['backendRequestTimeoutSeconds'])
        template = gateway["properties"]["template"]
        app_gateway, = [item for item in template["resources"]
                        if item["type"] == "Microsoft.Network/applicationGateways"]
        properties = app_gateway["properties"]
        # Both HTTP paths must preserve the configured budget. Health probes keep
        # their shorter failure-detection timers and are not inference requests.
        self.assertEqual(properties.count("'requestTimeout', parameters('backendRequestTimeoutSeconds')"), 2)
        self.assertNotIn("'requestTimeout', 30", properties)
        self.assertIn("'timeout', 10", properties)

    def test_gateway_egress_only_allows_selected_gateway_from_aca(self):
        module = self.module("portal-gateway-egress", "portal")
        self.assertNotIn("condition", module)
        self.assertEqual(module["resourceGroup"], "[parameters('networkResourceGroup')]")
        rules = module["properties"]["template"]["resources"][0]
        self.assertNotIn("condition", rules)
        self.assertIn("rcg-portal-gateway", rules["name"])
        self.assertEqual(rules["properties"]["priority"], 370)
        collections = rules["properties"]["ruleCollections"]
        self.assertEqual(len(collections), 1)
        self.assertEqual(collections[0]["name"], "portal-gateway")
        self.assertEqual(collections[0]["priority"], 100)
        self.assertEqual(collections[0]["ruleCollectionType"], "FirewallPolicyFilterRuleCollection")
        self.assertEqual(collections[0]["action"], {"type": "Allow"})
        self.assertEqual(len(collections[0]["rules"]), 1)
        rule = collections[0]["rules"][0]
        self.assertEqual(rule["name"], "allow-aca-appgw-https")
        self.assertEqual(rule["ruleType"], "ApplicationRule")
        self.assertEqual(rule["sourceAddresses"], ["[parameters('portalPrefix')]"])
        self.assertEqual(rule["protocols"], [{"protocolType": "Https", "port": 443}])
        self.assertEqual(rule["targetFqdns"], ["[split(parameters('gatewayOrigin'), '/')[2]]"])
        self.assertFalse(rule["terminateTLS"])

    def test_application_uses_vault_references_and_managed_identity_sql(self):
        template = self.module("portal-application", "portal")["properties"]["template"]
        app, = [item for item in template["resources"] if item["type"] == "Microsoft.App/containerApps"]
        secrets = app["properties"]["configuration"]["secrets"]
        self.assertEqual(secrets, [{
            "name": "auth-signing-secret", "identity": "[parameters('runtimeIdentity').id]",
            "keyVaultUrl": "[parameters('signingSecretUri')]",
        }])
        environment = template["variables"]["variables"]
        for name, expression in {
            'PORTAL_SQL_AUTH': "'managed-identity'",
            'PORTAL_CANONICAL_SQL_SERVER': "parameters('sqlServer')", 'PORTAL_CANONICAL_SQL_DATABASE': "parameters('database')",
            'AZURE_CLIENT_ID': "parameters('runtimeIdentity').clientId", 'PORTAL_GATEWAY_URL': "parameters('gatewayOrigin')",
            'PORTAL_GATEWAY_KEY_HEADER': "parameters('gatewayKeyHeader')",
            'PORTAL_AUTH_IDENTITY_CLIENT_ID': "parameters('authIdentity').clientId",
        }.items():
            self.assertIn("'" + name + "', " + expression, environment)
        container, = app['properties']['template']['containers']
        for name in ('MICROSOFT_TENANT_ID', 'AZURE_TENANT_ID'):
            self.assertIn(f"createObject('name', '{name}', 'value', parameters('tenantId'))", container['env'])
        self.assertIn("parameters('authIdentity').id", app['identity']['userAssignedIdentities'])
        self.assertEqual(self.module("portal-application", "portal")["properties"]["parameters"]["gatewayOrigin"],
                         {"value": "[parameters('gatewayOrigin')]"})
        self.assertEqual(app["properties"]["configuration"]["ingress"]["targetPort"], 3000)

if __name__ == "__main__":
    unittest.main()
