"""Core・Gateway・Portalの配備境界と初期化前のアプリ更新防止を確認する。"""
import unittest
from uuid import UUID

from deployment.helpers.configuration import _compose_configuration_source
from tests import REPOSITORY
from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep
from tests.support.configuration_fixtures import public_parameters


def resources(template):
    """入れ子の配備を含めて、ARMテンプレートの実リソース定義を列挙する。"""
    entries = template.get("resources", [])
    for item in entries.values() if isinstance(entries, dict) else entries:
        yield item
        properties = item.get("properties", {})
        if isinstance(properties, dict):
            nested = properties.get("template", {})
            if isinstance(nested, dict):
                yield from resources(nested)


class GatewayInfrastructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {
            'core': compile_bicep('infra/main.bicep'),
            'gateway': compile_bicep('apps/api-gateway/deploy/main.bicep'),
            'portal': compile_bicep('apps/portal/deploy/main.bicep'),
        }

    def module(self, suffix, phase="gateway"):
        return next(item for item in self.templates[phase]["resources"]
                    if item["name"] == "[format('{0}-" + suffix + "', variables('stem'))]")

    def test_core_owns_database_and_identity_preparation_before_gateway_application(self):
        core = self.templates["core"]
        raw = public_parameters()
        raw["gateway"].pop("authentication", None)
        raw.pop("credentialProviders", None)
        raw["portal"].pop("authentication", None)
        config = _compose_configuration_source(REPOSITORY / "params/dev.example.json", raw, foundation_only=True)
        parameters = {"configuration": config, "phase": "core", "diagnosticSettingProperties": {}}
        reader = PolicyExpression("[true()]", core["variables"])
        for module in ("credential-identities", "gateway-identity", "portal-identity", "portal-auth-identity",
                       "graph-obo-identity", "credential-oidc-identity", "credential-sql"):
            node = self.module(module, "core")
            self.assertTrue(reader.resolve(node["condition"], parameters))
            values = reader.resolve(node["properties"]["parameters"], parameters)
            self.assertEqual(values["location"]["value"], config["location"])
        sql = self.module("credential-sql", "core")["properties"]["parameters"]
        self.assertEqual(reader.resolve(sql["tenantId"]["value"], parameters), raw["tenantId"])

        all_resources = list(resources(core))
        types = {item["type"].lower() for item in all_resources}
        self.assertIn("microsoft.sql/servers/databases", types)
        self.assertFalse(any("authorizationproviders" in item for item in types))
        self.assertFalse(any(item["type"].lower() == "microsoft.app/containerapps"
                             and "-credentials" in item["name"] for item in all_resources))
        identities = self.module("credential-identities", "core")["properties"]["template"]
        runtime = self.module("gateway-identity", "core")["properties"]["template"]
        self.assertEqual(identities["variables"]["purposes"], ["credential-schema", "portal-schema", "credential-reconcile"])
        self.assertEqual(runtime["resources"][0]["name"], "[format('id-{0}-credential-broker', parameters('stem'))]")
        for output, bindings in (
            ("gatewayFoundation", ("outputs.brokerSchema.value", "outputs.identity.value", "outputs.reconcile.value")),
            ("portal", ("outputs.portalSchema.value", "outputs.identity.value")),
        ):
            for binding in bindings:
                self.assertIn(binding, core["outputs"][output]["value"])

    def test_core_keeps_shared_private_sql_and_its_authentication(self):
        all_resources = list(resources(self.templates["core"]))
        server, = [item for item in all_resources if item["type"] == "Microsoft.Sql/servers"]
        self.assertEqual(server["name"], "[format('sql-{0}', parameters('stem'))]")
        self.assertEqual(server["properties"]["publicNetworkAccess"], "Disabled")
        self.assertEqual(server["properties"]["minimalTlsVersion"], "1.2")
        self.assertIs(server["properties"]["administrators"]["azureADOnlyAuthentication"], True)
        self.assertEqual(server["properties"]["administrators"]["principalType"], "Group")
        self.assertEqual(server["properties"]["administrators"]["sid"], "[parameters('administration').entraDbaGroupId]")
        self.assertEqual(server["properties"]["administrators"]["tenantId"], "[parameters('tenantId')]")
        policy, = [item for item in all_resources if item["type"] == "Microsoft.Sql/servers/connectionPolicies"]
        self.assertEqual(policy["properties"]["connectionType"], "Proxy")

    def test_app_deployments_use_the_two_core_databases(self):
        shared = {"microsoft.sql/servers/databases", "microsoft.sql/servers", "microsoft.apimanagement/service",
                  "microsoft.app/managedenvironments", "microsoft.network/privateendpoints"}
        for phase in ("gateway", "portal"):
            managed = {item["type"].lower() for item in resources(self.templates[phase]) if not item.get("existing")}
            self.assertTrue(shared.isdisjoint(managed))
            outputs = self.templates[phase]["outputs"]
            self.assertEqual(outputs["managementMaintenance"]["value"]["sqlDatabaseIds"], [outputs["databaseId"]["value"]])
        database = self.module("credential-sql", "core")["properties"]["template"]
        db, = [item for item in resources(database) if item["type"] == "Microsoft.Sql/servers/databases"
               and not item.get("existing")]
        self.assertEqual(db["copy"]["count"], "[length(variables('databases'))]")
        reader = PolicyExpression("[variables('databases')]", database["variables"])
        entries = reader.evaluate({"stem": "test-fixture", "brokerDatabaseSettings": {}, "portalDatabaseSettings": {}})
        self.assertEqual([entry["name"] for entry in entries], ["sqldb-test-fixture-credentials", "sqldb-test-fixture-portal"])
        self.assertEqual(db["properties"]["collation"], "Latin1_General_100_BIN2")

    def test_gateway_creates_connection_children_for_prepared_federated_providers(self):
        root = "Microsoft.ApiManagement/service/authorizationProviders"
        managed = [item for item in resources(self.templates["gateway"])
                   if item["type"].startswith(root) and not item.get("existing")]
        self.assertEqual({item["type"] for item in managed}, {root + "/authorizations", root + "/authorizations/accessPolicies"})
        connection, = [item for item in managed if item["type"] == root + "/authorizations"]
        self.assertEqual(connection["properties"], {
            "authorizationType": "OAuth2", "oauth2grantType": "AuthorizationCodeWithFederatedIdentityCredentials",
        })
        policy, = [item for item in managed if item["type"] == root + "/authorizations/accessPolicies"]
        principal = str(UUID(int=55, version=4))
        tenant_id = public_parameters()["tenantId"]
        reader = PolicyExpression("[true()]", {})
        observed = reader.resolve(policy["properties"], {"apimPrincipalId": principal, "tenantId": tenant_id})
        self.assertEqual(observed, {"objectId": principal, "tenantId": tenant_id})

    def test_graph_obo_assigns_the_foundation_identity_only_to_the_broker_app(self):
        core = self.templates["core"]
        module_name = "[format('{0}-graph-obo-identity', variables('stem'))]"
        identity_module = next(item for item in core["resources"] if item["name"] == module_name)
        identity_template = identity_module["properties"]["template"]
        identity, = identity_template["resources"]
        self.assertEqual(identity["type"], "Microsoft.ManagedIdentity/userAssignedIdentities")
        self.assertEqual(identity["name"], "[format('id-{0}-graph-obo', parameters('stem'))]")
        identity_outputs = identity_template["outputs"]["identity"]["value"]
        self.assertEqual(set(identity_outputs), {"id", "clientId", "principalId"})
        self.assertIn("resourceId('Microsoft.ManagedIdentity/userAssignedIdentities'", identity_outputs["id"])
        self.assertTrue(identity_outputs["clientId"].endswith(".clientId]"))
        self.assertTrue(identity_outputs["principalId"].endswith(".principalId]"))
        foundation = core["outputs"]["gatewayFoundation"]["value"]
        self.assertIn("'graphOboIdentity'", foundation)
        self.assertIn("format('{0}-graph-obo-identity', variables('stem'))), '2025-04-01').outputs.identity.value", foundation)

        broker_module = self.module("gateway-broker")["properties"]
        self.assertEqual(broker_module["parameters"]["graphObo"]["value"], "[parameters('graphObo')]")
        broker = broker_module["template"]
        app, = [item for item in broker["resources"] if item["type"] == "Microsoft.App/containerApps"]
        jobs = [item for item in broker["resources"] if item["type"] == "Microsoft.App/jobs"]
        fixture = public_parameters()
        graph_obo = {
            "tenantId": fixture["tenantId"],
            "clientId": fixture["gateway"]["authentication"]["entra"]["audience"],
            "managedIdentityClientId": str(UUID(int=33, version=4)),
            "managedIdentityResourceId": "synthetic-graph-obo-resource",
        }
        parameters = {
            "graphObo": graph_obo,
            "runtimeIdentity": {"id": "synthetic-runtime-resource"},
            "credentialOidcIdentity": {"id": "synthetic-credential-oidc-resource", "clientId": str(UUID(int=44, version=4))},
        }
        app_identities = PolicyExpression(app["identity"]["userAssignedIdentities"], broker["variables"])
        self.assertEqual(app_identities.evaluate(parameters), {
            "synthetic-runtime-resource": {}, "synthetic-graph-obo-resource": {}, "synthetic-credential-oidc-resource": {},
        })
        self.assertEqual([list(job["identity"]["userAssignedIdentities"]) for job in jobs], [
            ["[format('{0}', parameters('schemaIdentity').id)]"],
            ["[format('{0}', parameters('reconcileIdentity').id)]"],
        ])
        self.assertIn("variables('oboEnvironment')", app["properties"]["template"]["containers"][0]["env"])
        environment = PolicyExpression(broker["variables"]["oboEnvironment"], broker["variables"])
        self.assertEqual(environment.evaluate(parameters), {
            "BROKER_OBO_TENANT_ID": graph_obo["tenantId"],
            "BROKER_OBO_CLIENT_ID": graph_obo["clientId"],
            "BROKER_OBO_MANAGED_IDENTITY_CLIENT_ID": graph_obo["managedIdentityClientId"],
        })

    def test_application_and_apim_settings_require_second_phase(self):
        gateway = self.templates["gateway"]
        self.assertIs(gateway["parameters"]["deployApplication"]["defaultValue"], False)
        settings = self.module("gateway-apim-settings")
        self.assertEqual(settings["condition"], "[parameters('deployApplication')]")
        broker = self.module("gateway-broker")["properties"]["template"]
        app, = [item for item in broker["resources"] if item["type"] == "Microsoft.App/containerApps"]
        self.assertEqual(app["condition"], "[parameters('deployApplication')]")
        jobs = [item for item in broker["resources"] if item["type"] == "Microsoft.App/jobs"]
        manual, = [item for item in jobs if item["properties"]["configuration"]["triggerType"] == "Manual"]
        self.assertNotIn("condition", manual)
        self.assertEqual(manual["name"], "[format('caj-{0}-schema', parameters('stem'))]")
        scheduled, = [item for item in jobs if item["properties"]["configuration"]["triggerType"] == "Schedule"]
        self.assertEqual(scheduled["condition"], "[parameters('deployApplication')]")

    def test_broker_application_jobs_and_apim_address_bind_the_dedicated_environment(self):
        broker = self.module("gateway-broker")["properties"]["template"]
        broker_environment = broker["outputs"]["environmentId"]["value"]
        self.assertIn("cae-{0}-broker", broker_environment)
        broker_app, = [item for item in broker["resources"] if item["type"] == "Microsoft.App/containerApps"]
        self.assertEqual(broker_app["properties"]["managedEnvironmentId"], broker_environment)
        self.assertIs(broker_app["properties"]["configuration"]["ingress"]["external"], True)
        self.assertIs(broker_app["properties"]["configuration"]["ingress"]["allowInsecure"], False)
        jobs = [item for item in broker["resources"] if item["type"] == "Microsoft.App/jobs"]
        self.assertEqual([item["properties"]["environmentId"] for item in jobs], [broker_environment] * 2)
        apim_url = self.module("gateway-apim-settings")["properties"]["parameters"]["credentialBrokerUrl"]["value"]
        self.assertIn("outputs.environmentDomain.value", apim_url)
        self.assertTrue(apim_url.startswith("[format('https://"))

    def test_gateway_key_is_secure_and_has_its_own_vault_binding(self):
        gateway = self.templates["gateway"]
        self.assertTrue(gateway["parameters"]["brokerKey"]["type"].lower().startswith("secure"))
        access = self.module("gateway-access")["properties"]["template"]
        key, = [item for item in resources(access) if item["type"] == "Microsoft.KeyVault/vaults/secrets"
                and not item.get("existing")
                and "core-credential-broker-key" in item["name"]]
        self.assertEqual(key["condition"], "[not(empty(parameters('brokerKey')))]")
        self.assertIn("core-credential-broker-key", key["name"])
        self.assertEqual(key["properties"]["value"], "[parameters('brokerKey')]")
        grants = [item for item in resources(access) if item["type"] == "Microsoft.Authorization/roleAssignments"]
        key_reader, = [grant for grant in grants if "core-credential-broker-key" in grant["scope"]]
        self.assertEqual(key_reader["properties"]["principalId"], "[parameters('runtimeIdentity').principalId]")
        registry_pull, = [grant for grant in grants if "Microsoft.ContainerRegistry/registries" in grant["scope"]]
        props = registry_pull["properties"]
        self.assertEqual(props["roleDefinitionId"], "[variables('repositoryReader')]")
        self.assertEqual(access["variables"]["repositoryReaderRole"], "b93aa761-3e63-49ed-ac28-beffa264f7ac")
        self.assertEqual(props["conditionVersion"], "2.0")
        self.assertEqual(props["condition"], "[__bicep.repositoryReadCondition(createArray('credential-broker'))]")
        for identity in ("runtimeIdentity", "schemaIdentity", "reconcileIdentity"):
            self.assertIn(f"parameters('{identity}')", props["principalId"])


if __name__ == "__main__":
    unittest.main()
