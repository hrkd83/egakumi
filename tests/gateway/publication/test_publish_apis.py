"""構築済み基盤へAPIの差分だけを反映する計画を検証する。

偽のARM transportで対象・権限・モデル版・外部FQDNを照合する。通常は計画作成だけで、明示した実行時だけ変更する境界を確認する。
"""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4
import xml.etree.ElementTree as ET
from unittest import mock
from tests import REPOSITORY

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "apps/api-gateway/deploy"))
import api_publication as publish
from deployment.helpers.configuration import build_bicep_configuration
from deployment.helpers.foundry_accounts import DOCUMENT_ACCOUNT_KEY, FOUNDRY_ACCOUNT_KEYS, ai_account_endpoint, ai_account_ids, ai_account_location
from deployment.helpers.apim_authentication import render_service_policy, validate_common_authentication_policy
from deployment.helpers.apim_common_authentication import render_common_authentication_fragments
from policy import render_apim_policy
from catalog.standard_apis import API_DEFINITION_DIRECTORY, load_api_definitions


FIXTURE_AI_ACCOUNT_NAMES = {
    "foundryLanguage": "aif-test-fixture-language",
    "foundryAudio": "aif-test-fixture-audio",
    "foundryCreative": "aif-test-fixture-creative",
    "foundryWorkflow": "aif-test-fixture-workflow",
    "documentIntelligence": "di-test-fixture",
}
FIXTURE_LLM_ACCOUNT = FIXTURE_AI_ACCOUNT_NAMES["foundryLanguage"]
FIXTURE_OPENAI_DOMAIN = ".".join(("openai", "azure", "com"))
FIXTURE_LLM_OPENAI_ORIGIN = f"https://{FIXTURE_LLM_ACCOUNT}.{FIXTURE_OPENAI_DOMAIN}"


def ok(body, status=200, headers=None):
    """偽transportから返す成功応答を作る。実ARM接続の代わりに使う。"""
    return {"statusCode": status, "body": copy.deepcopy(body), "headers": headers or {}}


class Transport:
    """ネットワークの代わりに決めた応答を返し、対象ID・更新順・失敗時の停止を調べる。"""
    def __init__(self, inventory):
        self.inventory = inventory
        self.calls = []

    def request(self, method, path, body=None, headers=None):
        self.calls.append((method, path, copy.deepcopy(body), headers))
        resource_id = path.split("?", 1)[0]
        if method == "GET":
            if resource_id.endswith("/products") and resource_id not in self.inventory:
                return ok({"value": []})
            if resource_id not in self.inventory and resource_id.endswith(("/apis/echo-api", "/products/starter", "/products/unlimited")):
                return ok({}, 404)
            return copy.deepcopy(self.inventory[resource_id])
        if method == "PUT":
            observed = {"id": resource_id, **copy.deepcopy(body)}
            observed["properties"]["provisioningState"] = "Succeeded"
            if "/deployments/" in resource_id:
                apim = self.inventory[resource_id]["body"]["fixtureApimId"]
                observed["properties"]["outputs"] = {"publishedApiResourceIds": {"value": [apim + "/apis/model", apim + "/apis/sample"]}}
            self.inventory[resource_id] = ok(observed)
            return ok(observed, 202)
        raise AssertionError("Unexpected ARM method")


def publication_fixture():
    """API配備計画を検査する独立した合成設定と状態を返す。"""
    config = {"subscriptionId": "11111111-1111-4111-8111-111111111111",
        "tenantId": "22222222-2222-4222-8222-222222222222", "resourceStem": "test-fixture",
        "productName": "fixture", "environmentName": "test", "location": "japaneast",
        "documentIntelligenceLocation": "eastus2", "foundryLocations": dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "eastus2"),
        "services": {"apimInstanceId": "abc123"},
        "resourceGroupNames": {layer: "rg-test-fixture-" + layer for layer in publish.LAYERS},
        "gateway": {"publicHostName": "fixture.example.com", "realtimeControlEnabled": True,
            "authentication": {"subscriptionKeyHeader": "api-key"}},
        "network": {"subnetPrefixes": {"apim": "10.40.2.64/26"}}, "publishApis": True,
        "apiDefinitions": [{"name": "model", "backendService": "foundryOpenAi"},
            {"name": "sample", "backendService": "external", "backendUrl": "https://sample.azurecontainerapps.io"}]}
    # 本番と同じ公開契約を持たせる。接続説明の生成に内部URLや試験固有IDは使わない。
    for api in config["apiDefinitions"]:
        api.update(displayName=api["name"].title(), path="tools/" + api["name"], apiType="http",
            productId="tool-users", subscriptionKeyHeader="api-key",
            operations=[{"name": "invoke", "method": "POST", "urlTemplate": "/invoke"}],
            authorization={"mode": "subscriptionKey",
                "operationConstraints": {"invoke": {"kind": "registeredOperation", "maxRequestBytes": 32768}}})
    names = {"apim": "apim-test-fixture-abc123", "keyVault": "kv-test-fixture-app", "apimVault": "kv-test-fixture-api",
        **FIXTURE_AI_ACCOUNT_NAMES, "project": "proj-test-fixture-language"}
    svc = publish._scope(config, "svc")
    ids = {key: svc + "/providers/" + value + "/" + names[key] for key, value in {
        "apim": "Microsoft.ApiManagement/service", "keyVault": "Microsoft.KeyVault/vaults",
        "apimVault": "Microsoft.KeyVault/vaults"}.items()}
    ids.update(ai_account_ids(config))
    state = {**{key: config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "resourceGroupNames")},
        "serviceLocations": {key: ai_account_location(config, key) for key in FIXTURE_AI_ACCOUNT_NAMES},
        "apimInstanceId": "abc123", "serviceResourceIds": ids, "outputs": {"names": names, "resourceGroups": config["resourceGroupNames"],
            "cleanup": {"serviceResourceIds": ids}, "services": ids,
            "endpoints": {"public": "https://fixture.example.com",
                          **{key: ai_account_endpoint(key, name) for key, name in FIXTURE_AI_ACCOUNT_NAMES.items()}},
            "ingressSecrets": {"enabled": True, "l7IngressEnabled": True, "publicHostName": "fixture.example.com", "realtimeEnabled": True}}}
    return config, state


def add_foundry_inventory(inventory, state, tags, principal, *, extra_roles=None):
    for key, name in FIXTURE_AI_ACCOUNT_NAMES.items():
        account_id = state["serviceResourceIds"][key]
        kind = "FormRecognizer" if key == DOCUMENT_ACCOUNT_KEY else "AIServices"
        properties = {"disableLocalAuth": True, "publicNetworkAccess": "Disabled", "customSubDomainName": name}
        roles = [publish.COGNITIVE_SERVICES_USER_ROLE if key == DOCUMENT_ACCOUNT_KEY else publish.OPENAI_USER_ROLE,
                 *(extra_roles or {}).get(key, ())]
        if key == "foundryLanguage":
            roles.append(publish.LANGUAGE_READER_ROLE)
        inventory[account_id] = ok({"id": account_id, "kind": kind, "tags": tags, "properties": properties})
        inventory[account_id + "/providers/Microsoft.Authorization/roleAssignments"] = ok({"value": [
            {"properties": {"scope": account_id, "principalId": principal,
                            "roleDefinitionId": "/providers/Microsoft.Authorization/roleDefinitions/" + role}}
            for role in roles]})


class FoundryPublicationTests(unittest.TestCase):
    def test_backend_origin_and_model_contract_must_share_foundry_account(self):
        config, state = publication_fixture()
        api = config["apiDefinitions"][0]
        api["foundry"] = "foundryCreative"
        model = {"name": "fixture-model", "foundry": "foundryCreative", "modelName": "fixture-model",
                 "modelFormat": "OpenAI", "modelVersion": "1", "skuName": "GlobalStandard"}
        config["services"]["modelDeployments"] = [model]
        api["authorization"]["operationConstraints"]["invoke"]["allowedModels"] = [model["name"]]
        plan = publish.prepare_plan(config, state)
        expected = f"https://{FIXTURE_AI_ACCOUNT_NAMES['foundryCreative']}.{FIXTURE_OPENAI_DOMAIN}/openai/v1"
        self.assertEqual(plan["parameters"]["apiDefinitions"]["value"][0]["backendUrl"], expected)
        api.update(backendService="external", backendUrl=expected)
        self.assertEqual(publish.prepare_plan(config, state)["firewall"]["externalFqdns"], ["sample.azurecontainerapps.io"])
        api["backendUrl"] = FIXTURE_LLM_OPENAI_ORIGIN + "/openai/v1"
        with self.assertRaisesRegex(ValueError, "does not match its selected Foundry account"):
            publish.prepare_plan(config, state)
        api["backendUrl"] = expected
        model["foundry"] = "foundryLanguage"
        with self.assertRaisesRegex(ValueError, "outside its selected Foundry account"):
            publish.prepare_plan(config, state)

    def test_unrelated_external_override_does_not_inherit_the_api_account(self):
        config, state = publication_fixture()
        api = config["apiDefinitions"][0]
        api["foundry"] = "foundryWorkflow"
        api["operations"][0]["backendOverride"] = {"backendService": "external", "backendUrl": "https://fallback.example.com"}
        plan = publish.prepare_plan(config, state)
        self.assertEqual(plan["firewall"]["externalFqdns"], ["fallback.example.com", "sample.azurecontainerapps.io"])

    def test_roles_and_model_are_verified_at_their_exact_account(self):
        config, state = publication_fixture()
        config["services"].update(speechEnabled=True, grantApimFoundryModelsAccess=True, modelDeployments=[{
            "name": "fixture-audio", "modelName": "fixture-audio", "modelVersion": "1", "modelFormat": "OpenAI",
            "skuName": "GlobalStandard", "foundry": "foundryAudio",
        }])
        principal = "44444444-4444-4444-8444-444444444444"
        apim = {"identity": {"principalId": principal}}
        extra_roles = {key: (publish.COGNITIVE_SERVICES_USER_ROLE,)
                       for key in ("foundryLanguage", "foundryCreative", "foundryWorkflow")}
        extra_roles["foundryAudio"] = (publish.SPEECH_USER_ROLE,)
        inventory = {}
        tags = {"project": publish.PROJECT_NAME, "azd-product": config["productName"], "azd-env-name": config["environmentName"]}
        add_foundry_inventory(inventory, state, tags, principal, extra_roles=extra_roles)
        audio_id = state["serviceResourceIds"]["foundryAudio"]
        path = audio_id + "/deployments/fixture-audio"
        inventory[path] = ok({"id": path, "sku": {"name": "GlobalStandard"}, "properties": {
            "provisioningState": "Succeeded", "model": {"name": "fixture-audio", "format": "OpenAI", "version": "1"},
        }})
        transport = Transport(inventory)
        publish.verify_foundry_inventory(config, state, apim, transport)
        self.assertIn(path, [request.split("?")[0] for _, request, _, _ in transport.calls])
        path = audio_id + "/providers/Microsoft.Authorization/roleAssignments"
        inventory[path]["body"]["value"][-1]["properties"]["scope"] = state["serviceResourceIds"]["foundryLanguage"]
        with self.assertRaisesRegex(ValueError, "roles must be prepared on the selected AI accounts"):
            publish.verify_foundry_inventory(config, state, apim, Transport(inventory))

    def test_document_analysis_resolves_one_dedicated_origin_without_firewall_egress(self):
        config, state = publication_fixture()
        doc_api, = load_api_definitions(API_DEFINITION_DIRECTORY / "document-analysis-v1.json")
        doc_api["apiType"] = "http"
        config["apiDefinitions"] = [doc_api]
        plan = publish.prepare_plan(config, state)
        published, = plan["parameters"]["apiDefinitions"]["value"]
        cognitive_domain = ".".join(("cognitiveservices", "azure", "com"))
        expected = f"https://{FIXTURE_AI_ACCOUNT_NAMES[DOCUMENT_ACCOUNT_KEY]}.{cognitive_domain}"
        self.assertEqual(published["backendUrl"], expected)
        self.assertEqual([operation["name"] for operation in published["operations"]],
                         ["analyze_document", "get_document_operation"])
        self.assertFalse(any("backendOverride" in operation for operation in published["operations"]))
        self.assertEqual(plan["firewall"]["externalFqdns"], [])
        doc_api["operations"][1]["backendOverride"] = {"backendService": "foundryCognitive"}
        with self.assertRaisesRegex(ValueError, "single fixed API backend"):
            publish.prepare_plan(config, state)

    def test_document_inventory_requires_private_single_service_and_role_without_model_reads(self):
        config, state = publication_fixture()
        principal = "44444444-4444-4444-8444-444444444444"
        apim = {"identity": {"principalId": principal}}
        tags = {"project": publish.PROJECT_NAME, "azd-product": config["productName"], "azd-env-name": config["environmentName"]}
        inventory = {}
        add_foundry_inventory(inventory, state, tags, principal)
        account_id = state["serviceResourceIds"][DOCUMENT_ACCOUNT_KEY]
        transport = Transport(inventory)
        publish.verify_foundry_inventory(config, state, apim, transport)
        self.assertFalse(any(request.startswith(account_id + "/deployments") for _, request, _, _ in transport.calls))
        roles = account_id + "/providers/Microsoft.Authorization/roleAssignments"
        for field, value in (("kind", "AIServices"), ("publicNetworkAccess", "Enabled"),
                             ("customSubDomainName", FIXTURE_LLM_ACCOUNT), ("disableLocalAuth", False),
                             ("role", publish.OPENAI_USER_ROLE)):
            changed = copy.deepcopy(inventory)
            if field == "kind":
                changed[account_id]["body"][field] = value
            elif field == "role":
                changed[roles]["body"]["value"][0]["properties"]["roleDefinitionId"] = "/roleDefinitions/" + value
            else:
                changed[account_id]["body"]["properties"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                publish.verify_foundry_inventory(config, state, apim, Transport(changed))


class BackendSecretAccessTests(unittest.TestCase):
    def test_an_explicit_backend_uses_the_dedicated_apim_vault_and_its_role_assignment(self):
        config, state = publication_fixture()
        vault = state["serviceResourceIds"]["apimVault"]
        host = ".".join((vault.rsplit("/", 1)[-1], "vault.azure.net"))
        path = vault + "/providers/Microsoft.Authorization/roleAssignments"
        principal = str(uuid4())
        assignment = {"principalId": principal, "roleDefinitionId":
            "/subscriptions/" + config["subscriptionId"]
            + "/providers/Microsoft.Authorization/roleDefinitions/4633458b-17de-408a-b874-0445c86b69e6"}
        definitions = [{"operations": [], "backendAuthentication": {"mode": "keyVaultHeader",
            "secretIdentifier": f"https://{host}/secrets/provider"}}]
        apim = {"identity": {"principalId": principal}}
        for allowed_scope in (vault, state["serviceResourceIds"]["keyVault"], vault + "/secrets/provider"):
            with self.subTest(allowed_scope=allowed_scope):
                transport = Transport({path: ok({"value": [{"properties": {**assignment, "scope": allowed_scope}}]})})
                if allowed_scope == vault:
                    publish.verify_backend_secret_access(config, definitions, vault, apim, transport)
                else:
                    with self.assertRaisesRegex(ValueError, "on the dedicated APIM Vault"):
                        publish.verify_backend_secret_access(config, definitions, vault, apim, transport)
                self.assertEqual([call[0] for call in transport.calls], ["GET"])

    def test_nonowned_versioned_or_internal_backend_secret_stops_before_rbac_readback(self):
        config, state = publication_fixture()
        vault = state["serviceResourceIds"]["apimVault"]
        host = ".".join((vault.rsplit("/", 1)[-1], "vault.azure.net"))
        business_vault = state["outputs"]["names"]["keyVault"]
        for identifier in (f"https://{business_vault}.vault.azure.net/secrets/example",
                           f"https://{host}/secrets/example/version", f"https://{host}/secrets/CORE-l7-ingress-secret"):
            definitions = [{"backendAuthentication": {"mode": "keyVaultHeader", "secretIdentifier": identifier}}]
            transport = Transport({})
            with self.subTest(identifier=identifier), self.assertRaisesRegex(ValueError, "A Key Vault backend"):
                publish.verify_backend_secret_access(config, definitions, vault, {}, transport)
            self.assertEqual(transport.calls, [])


class SubscriptionProductReadbackTests(unittest.TestCase):
    """API関連付けの部分情報ではなく正規Productを読んで認可条件を検査する。"""
    def setUp(self):
        config, state = publication_fixture()
        self.plan = publish.prepare_plan(config, state)
        self.api_a, self.api_b = self.plan["publishedApiIds"][:2]
        self.product = self.plan["apimId"] + "/products/tool-users"

    def transport(self, *, association=None, properties=None, actual_id=None):
        association = {"id": self.product} if association is None else association
        inventory = {
            self.api_a + "/products": ok({"value": [association]}),
            self.product: ok({"id": actual_id or self.product,
                              "properties": {"subscriptionRequired": True} if properties is None else properties}),
        }
        return Transport(inventory)

    def test_root_and_nested_associations_read_canonical_product_when_properties_are_partial(self):
        for nested in (False, True):
            with self.subTest(nested=nested):
                alias = self.api_a + "/products/tool-users" if nested else self.product
                transport = self.transport(association={"id": alias, "properties": {"displayName": "Synthetic product"}})
                publish.verify_subscription_products(self.plan, transport)
                self.assertEqual([path.split("?", 1)[0] for method, path, _, _ in transport.calls
                                  if path.split("?", 1)[0] == self.product], [self.product])
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_shared_product_readback_is_cached_across_root_and_nested_memberships(self):
        transport = self.transport()
        transport.inventory[self.api_b + "/products"] = ok({"value": [{"id": self.api_b + "/products/tool-users"}]})
        publish.verify_subscription_products(self.plan, transport)
        self.assertEqual(sum(path.split("?", 1)[0] == self.product for _, path, _, _ in transport.calls), 1)

    def test_association_subscription_flag_cannot_override_the_canonical_product(self):
        for observed_flag in (None, True, False):
            with self.subTest(association_flag=observed_flag):
                association = {"id": self.api_a + "/products/tool-users", "properties": {"subscriptionRequired": observed_flag}}
                transport = self.transport(association=association, properties={"subscriptionRequired": False})
                with self.assertRaisesRegex(ValueError, "subscription-free"):
                    publish.verify_subscription_products(self.plan, transport)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_wrong_api_or_service_association_and_wrong_direct_product_identity_are_rejected(self):
        for alias in (self.api_b + "/products/tool-users", self.api_a + ";rev=2/products/tool-users",
                      self.product + "/extra", self.plan["apimId"] + "/other/products/tool-users",
                      self.product.replace("/service/", "/other-service/")):
            with self.subTest(alias=alias):
                transport = self.transport(association={"id": alias})
                with self.assertRaises(ValueError):
                    publish.verify_subscription_products(self.plan, transport)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))
        transport = self.transport(actual_id=self.product.replace("tool-users", "foreign-product"))
        with self.assertRaisesRegex(ValueError, "selected environment"):
            publish.verify_subscription_products(self.plan, transport)
        self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_only_strict_native_subscription_required_true_is_accepted(self):
        for properties in ({}, {"subscriptionRequired": None}, {"subscriptionRequired": "true"},
                           {"subscriptionRequired": 1}, {"subscriptionRequired": False}):
            with self.subTest(properties=properties):
                transport = self.transport(properties=properties)
                with self.assertRaisesRegex(ValueError, "subscription-free"):
                    publish.verify_subscription_products(self.plan, transport)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_dedicated_employee_product_requires_complete_owned_canonical_properties(self):
        employee = self.plan["apimId"] + "/products/" + publish.ENTRA_OPEN_PRODUCT_ID
        import entra_publication
        for valid in (True, False):
            with self.subTest(valid=valid):
                properties = copy.deepcopy(entra_publication.OPEN_PRODUCT_PROPERTIES)
                if not valid:
                    properties["description"] = "foreign-owner"
                transport = Transport({
                    self.api_a + "/products": ok({"value": [{"id": self.api_a + "/products/" + publish.ENTRA_OPEN_PRODUCT_ID}]}),
                    employee: ok({"id": employee, "properties": properties}),
                })
                if valid:
                    publish.verify_subscription_products(self.plan, transport)
                else:
                    with self.assertRaisesRegex(ValueError, "conflicting"):
                        publish.verify_subscription_products(self.plan, transport)
                self.assertTrue(any(path.split("?", 1)[0] == employee for _, path, _, _ in transport.calls))
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))


class PublicationTests(unittest.TestCase):
    """構築済み基盤へAPIの差分だけを反映する計画を検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""
    def setUp(self):
        self.config, self.state = publication_fixture()
        names = self.state["outputs"]["names"]
        ids = self.state["serviceResourceIds"]
        self.plan = publish.prepare_plan(self.config, self.state)
        self.tags = {"azd-product": "fixture", "azd-env-name": "test"}
        self.inventory = {}
        for layer in publish.LAYERS:
            rid = publish._scope(self.config, layer)
            self.inventory[rid] = ok({"id": rid, "tags": {**self.tags, "module": layer}})
        principal = "44444444-4444-4444-8444-444444444444"
        self.inventory[ids["apim"]] = ok({"id": ids["apim"], "tags": self.tags,
            "identity": {"type": "SystemAssigned", "principalId": principal},
            "properties": {"virtualNetworkType": "Internal", "customProperties": {publish.ingress.HTTP2: "false"}}})
        add_foundry_inventory(self.inventory, self.state, self.tags, principal)
        self.inventory[ids["apim"] + "/policies/policy"] = ok({"properties": {"format": "rawxml", "value": render_service_policy()}})
        for identifier, value in render_common_authentication_fragments(entra_enabled=False).items():
            self.inventory[ids["apim"] + "/policyFragments/" + identifier] = ok({"properties": {"format": "rawxml", "value": value}})
        for name, value in self.plan["commonAuthentication"].items():
            self.inventory[ids["apim"] + "/namedValues/" + name] = ok({"properties": {
                "displayName": name, "secret": False, "value": value}})
        # 通常の再配備fixtureでは接続初期化済み。初回作成は専用ケースで検証する。
        policy = self.plan["firewall"]["policyId"]
        self.inventory[policy] = ok({"id": policy, "tags": self.tags})
        subnet = publish._scope(self.config, "nw") + "/providers/Microsoft.Network/virtualNetworks/vnet-test-fixture/subnets/ApiManagementSubnet"
        self.inventory[subnet] = ok({"id": subnet, "properties": {"addressPrefix": "10.40.2.64/26"}})
        self.inventory[self.plan["deploymentId"]] = ok({"fixtureApimId": ids["apim"], "properties": {
            "provisioningState": "Succeeded", "outputs": {"publishedApiResourceIds": {"value": [ids["apim"] + "/apis/model"]}}}})
        for name in (publish.ingress.SECRET_NAME, publish.ingress.TICKET_NAME):
            self.inventory[ids["apim"] + "/namedValues/" + name] = ok({"properties": {"keyVault": {
                "secretIdentifier": "https://" + names["apimVault"] + ".vault.azure.net/secrets/" + name,
                "lastStatus": {"code": "Success"}}}})
        self.old_rule = {"name": "existing-apim-rule", "ruleType": "ApplicationRule", "targetFqdns": ["existing.example.com"]}
        self.other_collection = {"name": "allow-management-egress", "priority": 210, "rules": [{"name": "keep-vm", "targetFqdns": ["vm.example.com"]}]}
        self.group = {"id": self.plan["firewall"]["groupId"], "etag": '"fixture-etag"', "properties": {
            "priority": 400, "provisioningState": "Succeeded", "ruleCollections": [{"name": "allow-apim-egress",
                "priority": 200, "ruleCollectionType": "FirewallPolicyFilterRuleCollection", "action": {"type": "Allow"},
                "rules": [self.old_rule]}, self.other_collection]}}
        self.inventory[self.group["id"]] = ok(self.group)
        self.template = {"resources": [{"type": "Microsoft.ApiManagement/service/apis"}]}

    def test_render_uses_owned_outputs_and_contains_no_secret_values_or_core_resource_templates(self):
        params = self.plan["parameters"]
        self.assertEqual(params["apiDefinitions"]["value"][0]["backendUrl"], FIXTURE_LLM_OPENAI_ORIGIN + "/openai/v1")
        self.assertEqual(self.plan["azureRequests"], 0)
        self.assertEqual(self.plan["firewall"]["externalFqdns"], ["sample.azurecontainerapps.io"])
        self.assertIn(".vault.azure.net/secrets/core-realtime-ticket-key", params["realtimeTicketSecretIdentifier"]["value"])
        self.assertNotIn("realtimeTicketKey", params)
        self.assertNotIn("l7IngressSecret", params)
        self.assertNotIn("l7IngressIdentityClientId", params)
        self.assertNotIn("realtimeTicketIdentityClientId", params)

    def renamed_apim_state(self, name):
        """APIM 本体の出力だけを切り替え、他サービスを変更しない配備記録を作る。"""
        state = copy.deepcopy(self.state)
        resource_id = publish._scope(self.config, "svc") + "/providers/Microsoft.ApiManagement/service/" + name
        state["outputs"]["names"]["apim"] = name
        for ids in (state["serviceResourceIds"], state["outputs"]["cleanup"]["serviceResourceIds"],
                    state["outputs"]["services"]):
            ids["apim"] = resource_id
        return state

    def test_standard_service_names_share_the_environment_product_stem(self):
        self.assertEqual(self.plan["parameters"]["names"]["value"], {
            "apim": "apim-test-fixture-abc123", "keyVault": "kv-test-fixture-app", "apimVault": "kv-test-fixture-api",
            **FIXTURE_AI_ACCOUNT_NAMES, "project": "proj-test-fixture-language"})
        state = copy.deepcopy(self.state)
        state["outputs"]["names"]["additionalService"] = "fixture-extra"
        self.assertEqual(publish.prepare_plan(self.config, state), self.plan)

    def test_plan_requires_selected_language_foundry_project_name(self):
        for name in (None, "proj-test-fixture", "proj-test-fixture-audio", "proj-test-other-language"):
            with self.subTest(name=name):
                state = copy.deepcopy(self.state)
                if name is None:
                    del state["outputs"]["names"]["project"]
                else:
                    state["outputs"]["names"]["project"] = name
                with self.assertRaisesRegex(ValueError, "Infrastructure service names differ"):
                    publish.prepare_plan(self.config, state)

    def test_other_or_missing_instance_state_and_same_environment_old_apim_are_rejected(self):
        for value in (None, 'def456'):
            with self.subTest(instance=value):
                state = copy.deepcopy(self.state)
                if value is None:
                    del state['apimInstanceId']
                else:
                    state['apimInstanceId'] = value
                with self.assertRaisesRegex(ValueError, 'construction instance'):
                    publish.prepare_plan(self.config, state)
        for name in ('apim-test-fixture', 'apim-test-fixture-def456'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'naming policy'):
                publish.prepare_plan(self.config, self.renamed_apim_state(name))

    def test_open_product_membership_is_rejected_before_any_change(self):
        api_id=self.plan["publishedApiIds"][0]
        product_id=self.plan['apimId']+'/products/unreviewed-open'
        self.inventory[api_id+"/products"]=ok({"value":[{"id":product_id}]})
        self.inventory[product_id]=ok({'id':product_id,'properties':{'subscriptionRequired':False}})
        transport=Transport(self.inventory)
        with self.assertRaisesRegex(ValueError,"subscription-free"):
            publish.execute_plan(self.config,self.state,self.plan,self.template,transport)
        self.assertTrue(all(method=="GET" for method,_,_,_ in transport.calls))

    def test_publication_records_the_tenant_of_the_selected_foundation(self):
        wrong_state = {**self.state, 'tenantId': '55555555-5555-4555-8555-555555555555'}
        with self.assertRaisesRegex(ValueError, 'Deployment state does not belong'):
            publish.prepare_plan(self.config, wrong_state)
        plan = publish.prepare_plan(self.config, self.state)
        self.assertEqual(plan['tenantId'], self.state['tenantId'])
        self.assertEqual(plan['apimId'], self.plan['apimId'])
        self.assertEqual(plan['deploymentId'], self.plan['deploymentId'])
        transport = Transport(self.inventory)
        result = publish.execute_plan(self.config, self.state, plan, self.template, transport, sleep=lambda _: None)
        self.assertEqual(result['tenantId'], self.state['tenantId'])
        self.assertTrue(result['cleanupIdsPreserved'])

    def test_publication_preserves_cleanup_when_the_foundation_skipped_a_model(self):
        skipped = [{"name": "fixture-model", "reason": "configured-sku-not-listed"}]
        self.state["outputs"]["foundryDeploymentPlan"] = {
            "location": self.config["foundryLocations"]["foundryLanguage"], "models": [], "skipped": skipped,
        }
        self.state.update(foundryModels=[], skippedFoundryModels=skipped)
        result = publish.execute_plan(self.config, self.state, self.plan, self.template, Transport(self.inventory), sleep=lambda _: None)
        self.assertTrue(result["cleanupIdsPreserved"])
        self.assertEqual(self.state["skippedFoundryModels"], skipped)

    def test_common_authentication_plan_requires_explicit_foundation_and_matching_api_settings(self):
        """基盤と各APIの購読キーヘッダーを一致させ、公開前に検査する。"""
        for reason in ("missing", "invalid-header", "api-header"):
            config = copy.deepcopy(self.config)
            if reason == "missing": config["gateway"].pop("authentication")
            elif reason == "invalid-header": config["gateway"]["authentication"]["subscriptionKeyHeader"] = "Authorization"
            else: config["apiDefinitions"][0]["subscriptionKeyHeader"] = "Another-Key"
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                publish.prepare_plan(config, self.state)

    def credential_role_fixture(self):
        """二つの物理poolとbroker基盤を読み取り検査するfixture。"""
        from uuid import UUID
        from deployment.helpers.credential_manager_roles import ROLE_NAMES
        from deployment.helpers.credential_provider_federation import provider_properties

        role_actions = json.loads((REPOSITORY / 'infra/config/credential-manager-role-actions.json').read_text(encoding='utf-8'))
        role_prefix = "/subscriptions/" + self.config["subscriptionId"] + "/providers/Microsoft.Authorization/roleDefinitions/"
        role_ids = {purpose: role_prefix + str(UUID(int=index, version=4))
                    for index, purpose in enumerate(ROLE_NAMES, 101)}
        expected = {"name": "graph-delegated", "displayName":"Graph delegated", "pool":{"count":2,"capacity":8000}, "clientId": "66666666-6666-4666-8666-666666666666",
                    "oauthTenantId": self.config["tenantId"], "resourceUri": "https://graph.microsoft.com"}
        config = copy.deepcopy(self.config)
        config["credentialProviders"] = [expected]
        config["gateway"]["authentication"]["credentialLogin"] = {"providerNames": [expected["name"]],
            "identity": {"clientId": str(UUID(int=108, version=4)), "tenantId": config["tenantId"]}}
        plan = {**self.plan, "credentialLogin": {"providerNames": [expected["name"]]}}
        apim = self.inventory[self.plan["apimId"]]["body"]
        names=publish.resource_names(config)
        identity_id=publish._scope(config,"id")+"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/"+names["runtimeIdentity"]
        app_id=publish._scope(config,"svc")+"/providers/Microsoft.App/containerApps/"+names["application"]
        environment_id=app_id.split("/containerApps/",1)[0]+"/managedEnvironments/cae-"+config["resourceStem"]+"-broker"
        broker_principal="88888888-8888-4888-8888-888888888888"
        reconcile_name = f"id-{config['resourceStem']}-credential-reconcile"
        reconcile = {'id': identity_id.rsplit('/', 1)[0] + '/' + reconcile_name, 'name': reconcile_name,
                     'clientId': str(UUID(int=103, version=4)), 'principalId': str(UUID(int=104, version=4))}
        self.credential_state = copy.deepcopy(self.state)
        self.credential_state['outputs'].setdefault('gatewayFoundation', {}).update(
            reconcileIdentity=reconcile, credentialManagerRoleIds=role_ids)
        oidc_name = f"id-{config['resourceStem']}-credential-oidc"
        oidc = {'id': identity_id.rsplit('/', 1)[0] + '/' + oidc_name, 'name': oidc_name,
                'clientId': str(UUID(int=109, version=4)), 'principalId': str(UUID(int=110, version=4))}
        self.credential_state['outputs']['gatewayFoundation']['credentialOidcIdentity'] = oidc
        binding = [{"name": "APIM_PRINCIPAL_ID", "value": apim["identity"]["principalId"]},
                   {"name": "AZURE_TENANT_ID", "value": config["tenantId"]},
                   {"name": "BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID", "value": oidc['clientId']}]
        url="https://"+names["application"]+".internal.fixture.azurecontainerapps.io"
        apim_vault_name = plan["parameters"]["names"]["value"]["apimVault"]
        shared_key_uri = f"https://{apim_vault_name}.vault.azure.net/secrets/core-credential-broker-key"
        inventory={identity_id:ok({"id":identity_id,"properties":{"principalId":broker_principal}}),
          app_id:ok({"id":app_id,"identity":{"userAssignedIdentities":{identity_id:{}, oidc['id']: {}}},"properties":{"managedEnvironmentId":environment_id,
              "provisioningState":"Succeeded","latestReadyRevisionName":"ready-001","latestRevisionName":"ready-001",
              "configuration":{"ingress":{"fqdn":url[8:],"external":True,"allowInsecure":False},
                "secrets":[{"name":"broker-key","keyVaultUrl":shared_key_uri,"identity":identity_id}]},
              "template":{"containers":[{"image":"fixture.azurecr.io/credential-broker@sha256:"+"a"*64, "env": binding,
                  "probes":[{"type":"Readiness","httpGet":{"path":"/health/gateway-caller-v1","port":8000,"scheme":"HTTP"}}]}]}}}),
          plan["apimId"]+"/backends/credential-broker":ok({"properties":{"url":url}}),
          plan["apimId"]+"/namedValues/core-credential-broker-url":ok({"properties":{"displayName":"core-credential-broker-url","secret":False,"value":url}}),
          plan["apimId"]+"/namedValues/core-credential-broker-secret":ok({"properties":{"secret":True,"keyVault":{"secretIdentifier":shared_key_uri}}})}
        revision_id = app_id + "/revisions/ready-001"
        inventory[reconcile['id']] = ok({'id': reconcile['id'], 'properties': {'tenantId': config['tenantId'],
            'clientId': reconcile['clientId'], 'principalId': reconcile['principalId']}})
        inventory[oidc['id']] = ok({'id': oidc['id'], 'properties': {'tenantId': config['tenantId'],
            'clientId': oidc['clientId'], 'principalId': oidc['principalId']}})
        for purpose, role_id in role_ids.items():
            inventory[role_id] = ok({'id': role_id, 'properties': {'roleName': f"{config['resourceStem']} {ROLE_NAMES[purpose]}",
                'type': 'CustomRole', 'assignableScopes': [publish._scope(config, 'svc')],
                'permissions': [{'actions': role_actions[purpose], 'notActions': [], 'dataActions': [], 'notDataActions': []}]}})
        inventory[revision_id] = ok({"id": revision_id, "properties": {
            "active": True, "healthState": "Healthy",
            "provisioningState": "Provisioned", "runningState": "Running",
            "template": copy.deepcopy(
                inventory[app_id]["body"]["properties"]["template"]
            )}})
        for suffix in ("a","b"):
            provider_id=plan["apimId"]+"/authorizationProviders/graph-delegated-"+suffix
            assignment_path=provider_id+"/providers/Microsoft.Authorization/roleAssignments"
            properties = provider_properties(expected, plan['apimId'].rsplit('/', 1)[-1])
            properties['oauth2']['federatedIdentityCredentialsProperties'] = {
                'issuer': f"https://login.microsoftonline.com/{config['tenantId']}/v2.0",
                'subject': f'synthetic-subject-{suffix}', 'audience': 'api://AzureADTokenExchange'}
            inventory[provider_id] = ok({'id': provider_id, 'properties': properties})
            inventory[assignment_path] = ok({'value': [
                {'properties': {'principalId': principal, 'scope': provider_id, 'roleDefinitionId': role_ids[purpose]}}
                for purpose, principal in (('broker', broker_principal), ('reconcile', reconcile['principalId']))]})
        return config,plan,apim,inventory,plan["apimId"]+"/authorizationProviders/graph-delegated-a/providers/Microsoft.Authorization/roleAssignments"

    def test_masking_publication_requires_broker_startup_in_the_active_ready_revision(self):
        config, plan, apim, inventory, _ = self.credential_role_fixture()
        app_path = next(path for path in inventory if "/containerApps/" in path and "/revisions/" not in path)
        targets = (app_path, app_path + "/revisions/ready-001")
        for login in (None, plan["credentialLogin"]):
            plan["credentialLogin"] = login
            for profile, template_version, ready_version, mode, allowed in (
                ("responses", None, 2, "Single", False),
                ("responses", 2, None, "Single", False),
                ("responses", 1, 1, "Single", False),
                ("responses", 2, 1, "Single", False),
                ("responses", 2, 2, "Multiple", False),
                ("responses", 2, 2, "Single", True),
                ("chat", 1, 1, "Single", True),
                ("chat", 2, 2, "Single", True),
            ):
                with self.subTest(login=bool(login), profile=profile, template=template_version, ready=ready_version, mode=mode):
                    plan["parameters"]["apiDefinitions"] = {"value": [{"operations": [{"piiMasking": profile}]}]}
                    current = copy.deepcopy(inventory)
                    current[app_path]["body"]["properties"]["configuration"]["activeRevisionsMode"] = mode
                    for path, version in zip(targets, (template_version, ready_version)):
                        props = current[path]["body"]["properties"]
                        probes = list(props["template"]["containers"][0]["probes"])
                        props["template"] = copy.deepcopy(props["template"])
                        if version:
                            probes.append({"type": "Startup", "httpGet": {
                                "path": f"/health/pii-masking-v{version}", "port": 8000, "scheme": "HTTP"}})
                        props["template"]["containers"][0]["probes"] = probes
                    transport = Transport(current)
                    if allowed:
                        publish.verify_credential_login(config, plan, apim, transport, state=self.credential_state)
                    else:
                        with self.assertRaisesRegex(ValueError, "PII masking startup"):
                            publish.verify_credential_login(config, plan, apim, transport, state=self.credential_state)
                    self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_personal_cm_access_uses_connection_policy_for_apim_and_provider_role_for_broker(self):
        config, plan, apim, inventory, assignment_path = self.credential_role_fixture()
        for case_insensitive_ids in (False, True):
            current = copy.deepcopy(inventory)
            if case_insensitive_ids:
                properties = current[assignment_path]["body"]["value"][0]["properties"]
                for key in ("principalId", "scope", "roleDefinitionId"):
                    properties[key] = properties[key].upper()
            transport = Transport(current)
            publish.verify_credential_login(config, plan, apim, transport, state=self.credential_state)
            self.assertTrue(all(method == 'GET' for method, _, _, _ in transport.calls))
            self.assertEqual([path.split("?")[0] for _, path, _, _ in transport.calls][-4:],
                             [plan["apimId"]+"/authorizationProviders/graph-delegated-a",assignment_path,plan["apimId"]+"/authorizationProviders/graph-delegated-b",assignment_path.replace("graph-delegated-a/","graph-delegated-b/")])

    def test_graph_publication_enables_obo_with_dedicated_core_registrations(self):
        config, state = publication_fixture()
        graph = next(api for api in load_api_definitions(API_DEFINITION_DIRECTORY) if api["name"] == "graph-profile-v1")
        config["apiDefinitions"] = [dict(graph, apiType="http")]
        tenant = config["tenantId"]
        auth = config["gateway"]["authentication"]
        auth["entra"] = {"audience": str(uuid4()), "requiredScope": "Gateway.Invoke",
                         "userLimits": dict.fromkeys(("requestRate", "tokensPerMinute", "tokenQuota"))}
        auth["credentialLogin"] = {"identity": {"clientId": str(uuid4()), "tenantId": tenant},
                                   "providerNames": ["graph-delegated"]}
        config["credentialProviders"] = [{"name": "graph-delegated", "displayName": "Graph delegated",
            "clientId": str(uuid4()), "oauthTenantId": tenant,
            "identityEndpoint": "https://graph.microsoft.com/v1.0/me", "identityIdProperty": "id"}]

        self.assertEqual(publish.prepare_plan(config, state)["parameters"]["graphOboEnabled"], {"value": True})
        del auth["entra"]
        self.assertNotIn("graphOboEnabled", publish.prepare_plan(config, state)["parameters"])

    def test_graph_obo_publication_validates_the_exact_ready_broker_identity_binding(self):
        from deployment.helpers.gateway_obo_identity import runtime_environment

        config, plan, apim, inventory, _ = self.credential_role_fixture()
        plan["parameters"] = {**plan["parameters"], "graphOboEnabled": {"value": True}}
        settings = {"tenantId": config["tenantId"], "clientId": "66666666-6666-4666-8666-666666666666",
                    "managedIdentityResourceId": publish._scope(config, "id") +
                    "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-fixture-graph-obo",
                    "managedIdentityClientId": "77777777-7777-4777-8777-777777777777"}
        app_id = publish._scope(config, "svc") + "/providers/Microsoft.App/containerApps/" + publish.resource_names(config)["application"]
        identities = inventory[app_id]["body"]["identity"]["userAssignedIdentities"]
        identities[settings["managedIdentityResourceId"]] = {}
        revision_id = app_id + "/revisions/ready-001"
        for resource_id in (app_id, revision_id):
            inventory[resource_id]["body"]["properties"]["template"]["containers"][0]["env"] += [
                {"name": key, "value": value} for key, value in runtime_environment(settings).items()
            ]
        selected_state = self.credential_state
        selected_state['outputs']['gatewayFoundation']['graphOboIdentity'] = {}
        with mock.patch("deployment.helpers.gateway_obo_identity.deployment_settings", return_value=settings) as resolve:
            publish.verify_credential_login(config, plan, apim, Transport(inventory), state=selected_state)
            resolve.assert_called_once_with(config, selected_state)
            inventory[revision_id]["body"]["properties"]["template"]["containers"][0]["env"][-1]["value"] = "different"
            transport = Transport(inventory)
            with self.assertRaisesRegex(ValueError, "exact Graph OBO identity binding"):
                publish.verify_credential_login(config, plan, apim, transport, state=selected_state)
            self.assertTrue(all(method == 'GET' for method, _, _, _ in transport.calls))

    def test_personal_cm_access_rejects_mismatched_policy_permissions_before_publication(self):
        config, plan, apim, inventory, _ = self.credential_role_fixture()
        role = self.credential_state["outputs"]["gatewayFoundation"]["credentialManagerRoleIds"]["broker"]
        prefix = "Microsoft.ApiManagement/service/authorizationProviders/authorizations/"
        for suffix in ("permission/write", "*", "*/read"):
            with self.subTest(suffix=suffix):
                current = copy.deepcopy(inventory)
                actions = current[role]["body"]["properties"]["permissions"][0]["actions"]
                actions[actions.index(prefix + "*/write")] = prefix + suffix
                transport = Transport(current)
                with self.assertRaisesRegex(ValueError, "role permissions"):
                    publish.verify_credential_login(config, plan, apim, transport, state=self.credential_state)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_personal_cm_access_rejects_other_roles_scopes_principals_and_incomplete_inventory(self):
        role_guids = {
            "old-custom": "55555555-5555-4555-8555-555555555555",
            "owner": "8e3af657-a8ff-443c-a75c-2fe8c4bcb635",
            "contributor": "b24988ac-6180-42a0-ab88-20f7382dd24c",
            "service-operator": "e022b0c1-759a-4c35-9cf1-926f5b851a56",
        }
        for reason in (*role_guids, "custom-role-scope", "role-subscription", "resource-group", "apim-scope", "other-provider",
                       "child-scope", "principal", "apim-principal", "missing-principal", "missing-role", "missing-scope",
                       "empty-inventory", "pagination"):
            config, plan, apim, inventory, assignment_path = self.credential_role_fixture()
            listing = inventory[assignment_path]["body"]
            properties = listing["value"][0]["properties"]
            if reason in role_guids:
                properties["roleDefinitionId"] = properties["roleDefinitionId"].rsplit("/", 1)[0] + "/" + role_guids[reason]
            elif reason == "custom-role-scope":
                properties["roleDefinitionId"] = publish._scope(config, "svc") + "/providers/Microsoft.Authorization/roleDefinitions/55555555-5555-4555-8555-555555555555"
            elif reason == "role-subscription":
                properties["roleDefinitionId"] = properties["roleDefinitionId"].replace(config["subscriptionId"], "77777777-7777-4777-8777-777777777777")
            elif reason == "resource-group": properties["scope"] = publish._scope(config, "svc")
            elif reason == "apim-scope": properties["scope"] = plan["apimId"]
            elif reason == "other-provider": properties["scope"] += "-other"
            elif reason == "child-scope": properties["scope"] += "/authorizations/connection"
            elif reason == "principal": properties["principalId"] = "77777777-7777-4777-8777-777777777777"
            elif reason == "apim-principal": properties["principalId"] = apim["identity"]["principalId"]
            elif reason.startswith("missing-"):
                properties.pop({"missing-principal": "principalId", "missing-role": "roleDefinitionId", "missing-scope": "scope"}[reason])
            elif reason == "empty-inventory": listing["value"] = []
            else: listing["nextLink"] = "https://management.azure.com/next-page"
            transport = Transport(inventory)
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    publish.verify_credential_login(config, plan, apim, transport, state=self.credential_state)
                self.assertTrue(all(method == "GET" for method, _, _, _ in transport.calls))
                self.assertEqual(transport.calls[-1][1].split('?')[0], assignment_path)

    def test_caller_capability_requires_exact_readiness_probe_and_live_revision(self):
        """旧版・旧SQL・停止revisionへ新CM契約を公開しない。"""
        failures = ("legacy-probe", "missing-probe", "duplicate-probe",
                    "wrong-port", "wrong-scheme", "revision-probe",
                    "revision-image", "revision-id", "inactive",
                    "unhealthy", "not-provisioned", "not-running",
                    "revision-unavailable", "app-acl", "revision-acl")
        for failure in failures:
            config, plan, apim, inventory, _ = self.credential_role_fixture()
            app_id = next(key for key in inventory
                          if "/containerApps/" in key)
            container = inventory[app_id]["body"]["properties"][
                "template"]["containers"][0]
            revision_id = app_id + "/revisions/ready-001"
            revision = inventory[revision_id]["body"]
            ready = revision["properties"]
            if failure == "legacy-probe":
                container["probes"][0]["httpGet"]["path"] = "/health"
            elif failure == "missing-probe":
                container.pop("probes")
            elif failure == "duplicate-probe":
                container["probes"] *= 2
            elif failure == "wrong-port":
                container["probes"][0]["httpGet"]["port"] = 8001
            elif failure == "wrong-scheme":
                container["probes"][0]["httpGet"]["scheme"] = "HTTPS"
            elif failure == "revision-probe":
                ready["template"]["containers"][0]["probes"][0][
                    "httpGet"]["path"] = "/health"
            elif failure == "revision-image":
                ready["template"]["containers"][0]["image"] = (
                    "fixture.azurecr.io/credential-broker@sha256:"
                    + "b" * 64
                )
            elif failure == "revision-id":
                revision["id"] += "-another"
            elif failure == "inactive":
                ready["active"] = False
            elif failure == "unhealthy":
                ready["healthState"] = "Unhealthy"
            elif failure == "not-provisioned":
                ready["provisioningState"] = "Failed"
            elif failure == "not-running":
                ready["runningState"] = "Stopped"
            elif failure == "app-acl":
                container["env"][0]["value"] = self.config["subscriptionId"]
            elif failure == "revision-acl":
                ready["template"]["containers"][0]["env"][1]["value"] = self.config["subscriptionId"]
            else:
                inventory[revision_id] = ok({}, 404)
            transport = Transport(inventory)
            with self.subTest(failure=failure):
                with self.assertRaises((ValueError, publish.DeploymentError)):
                    publish.verify_credential_login(
                        config, plan, apim, transport, state=self.credential_state
                    )
                self.assertTrue(all(method == "GET"
                                    for method, _, _, _ in transport.calls))
                self.assertFalse(any("/backends/" in path
                                     for _, path, _, _ in transport.calls))

    def test_api_publication_stops_before_writes_for_legacy_broker(self):
        config, plan, _, inventory, _ = self.credential_role_fixture()
        app = next(value for key, value in inventory.items()
                   if "/containerApps/" in key)
        app["body"]["properties"]["template"]["containers"][0][
            "probes"][0]["httpGet"]["path"] = "/health"
        transport = Transport({**self.inventory, **inventory})
        with mock.patch.object(publish, "prepare_plan", return_value=plan), \
                mock.patch.object(publish, "verify_common_authentication"):
            with self.assertRaises(ValueError):
                publish.execute_plan(config, self.state, plan, self.template,
                                     transport)
        self.assertTrue(all(method == "GET"
                            for method, _, _, _ in transport.calls))

    def test_broker_prerequisites_are_required_before_api_publication(self):
        for failure in ("bootstrap","not-ready","wrong-backend","wrong-secret","broker-vault","broker-role","second-pool-role"):
            config,plan,apim,inventory,assignment_path=self.credential_role_fixture()
            if failure=="bootstrap":
                next(v for k,v in inventory.items() if "/containerApps/" in k)["body"]["properties"]["template"]["containers"][0]["image"]="mcr.microsoft.com/k8se/quickstart:latest"
            elif failure=="not-ready":
                next(v for k,v in inventory.items() if "/containerApps/" in k)["body"]["properties"]["latestReadyRevisionName"]="old"
            elif failure=="wrong-backend":inventory[plan["apimId"]+"/backends/credential-broker"]["body"]["properties"]["url"]="https://elsewhere.example"
            elif failure=="wrong-secret":inventory[plan["apimId"]+"/namedValues/core-credential-broker-secret"]["body"]["properties"]["keyVault"]["secretIdentifier"]+="-wrong"
            elif failure == "broker-vault":
                app = next(value for key, value in inventory.items() if key.endswith('/' + publish.resource_names(config)['application']))
                secret = app['body']['properties']['configuration']['secrets'][0]
                secret['keyVaultUrl'] = secret['keyVaultUrl'].replace('-api.', '.')
            elif failure=="broker-role":inventory[assignment_path]["body"]["value"].pop()
            else:inventory[assignment_path.replace("graph-delegated-a/","graph-delegated-b/")]["body"]["value"].pop()
            with self.subTest(failure=failure),self.assertRaises(ValueError):
                publish.verify_credential_login(config, plan, apim, Transport(inventory), state=self.credential_state)

    def test_common_authentication_modified_or_duplicated_blocks_stop_before_any_write(self):
        """共通認可ブロックの内容を全体照合し、改変を公開前に検出する。"""
        policy_id = self.plan["apimId"] + "/policies/policy"
        for reason in ("malformed", "marker-only", "key-header", "telemetry", "marker", "duplicate", "nested"):
            inventory = copy.deepcopy(self.inventory)
            xml = render_service_policy()
            fragment_id = self.plan["apimId"] + "/policyFragments/core-common-authentication"
            fragment = inventory[fragment_id]["body"]["properties"]["value"]
            if reason == "malformed": xml = '<policies><inbound>'
            elif reason == "marker-only": xml = '<policies><inbound><choose id="core-common-authentication"><otherwise><set-variable name="gatewayCommonAuthenticationValidated" value="@(true)" /></otherwise></choose></inbound></policies>'
            elif reason == "key-header": fragment = fragment.replace('{{core-subscription-key-header}}', 'UNRELATED_PRIVATE_AUDIENCE')
            elif reason == "telemetry": fragment = fragment.replace('source="core-gateway"', 'source="changed"')
            elif reason == "marker": fragment = fragment.replace('name="gatewayCommonAuthenticationValidated" value="@(true)"', 'name="gatewayCommonAuthenticationValidated" value="@(false)"')
            else:
                document = ET.fromstring(xml)
                inbound = document.find("inbound")
                block = inbound.find("include-fragment[@id='core-common-authentication']")
                if reason == "duplicate":
                    document.find("on-error").append(copy.deepcopy(block))
                else:
                    inbound.remove(block)
                    ET.SubElement(ET.SubElement(inbound, "choose"), "otherwise").append(block)
                xml = ET.tostring(document, encoding="unicode")
            inventory[policy_id]["body"]["properties"]["value"] = xml
            inventory[fragment_id]["body"]["properties"]["value"] = fragment
            transport = Transport(inventory)
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, "(?i)authentication") as error:
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport)
            self.assertNotIn("UNRELATED_PRIVATE_AUDIENCE", str(error.exception))
            self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_common_named_values_must_match_foundation_before_any_write(self):
        """公開前に、名前付きの購読キーヘッダー設定と基盤設定を照合する。"""
        for name in self.plan["commonAuthentication"]:
            for reason in ("missing", "value", "display-name", "secret", "key-vault", "invalid-body"):
                inventory = copy.deepcopy(self.inventory)
                named_id = self.plan["apimId"] + "/namedValues/" + name
                props = inventory[named_id]["body"]["properties"]
                if reason == "missing": inventory[named_id] = ok({}, 404)
                elif reason == "value": props["value"] = "PRIVATE_FOREIGN_SETTING"
                elif reason == "display-name": props["displayName"] = "other"
                elif reason == "secret": props["secret"] = True
                elif reason == "key-vault": props["keyVault"] = {"secretIdentifier": "PRIVATE_SECRET_REFERENCE"}
                else: inventory[named_id]["body"]["properties"] = []
                transport = Transport(inventory)
                with self.subTest(name=name, reason=reason), self.assertRaisesRegex(ValueError, "common authentication") as error:
                    publish.execute_plan(self.config, self.state, self.plan, self.template, transport)
                self.assertNotIn("PRIVATE_", str(error.exception))
                self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_common_authentication_unreadable_resources_do_not_fall_back_to_new_or_success(self):
        for suffix in ("/policies/policy", "/namedValues/core-subscription-key-header"):
            inventory = copy.deepcopy(self.inventory)
            inventory[self.plan["apimId"] + suffix] = ok({"error": {"message": "PRIVATE_DIAGNOSTIC"}}, 403)
            transport = Transport(inventory)
            with self.subTest(suffix=suffix), self.assertRaises(publish.DeploymentError) as error:
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport)
            self.assertNotIn("PRIVATE_DIAGNOSTIC", str(error.exception))
            self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_initializes_missing_policy_after_confirmed_api_deployment(self):
        policy_id = self.plan["apimId"] + "/policies/policy"
        factory = '<policies><inbound/><backend><forward-request/></backend><outbound/><on-error/></policies>'
        custom = factory.replace('<inbound/>', '<inbound><!-- operator note --><set-header name="X-Custom" exists-action="override"><value>kept</value></set-header></inbound>')
        for value in (None,):
            with self.subTest(policy=value):
                inventory = copy.deepcopy(self.inventory)
                inventory[policy_id] = ok({}, 404) if value is None else ok({"etag": '"policy-version"', "properties": {"value": value}})
                transport = Transport(inventory)
                result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
                writes = [call for call in transport.calls if call[0] == "PUT"]
                self.assertEqual(writes[-1][1].split("?")[0], policy_id)
                self.assertEqual(writes[-1][3], {"If-None-Match": "*"} if value is None else {"If-Match": '"policy-version"'})
                xml = writes[-1][2]["properties"]["value"]
                self.assertIn('id="core-common-authentication"', xml)
                if value == custom:
                    self.assertIn('operator note', xml)
                    self.assertIn('X-Custom', xml)
                    self.assertLess(xml.index('core-common-authentication'), xml.index('X-Custom'))
                self.assertTrue(result["commonAuthenticationPolicyUpdated"])
                self.assertFalse(any('/namedValues/' in call[1] for call in writes))

    def test_existing_unrepresented_factory_policy_requires_explicit_source_reconciliation(self):
        policy_id = self.plan["apimId"] + "/policies/policy"
        for xml in ('<policies><inbound/><backend><forward-request/></backend><outbound/><on-error/></policies>',
                    '<policies><inbound><set-header name="X-Custom"><value>kept</value></set-header></inbound><backend><forward-request/></backend><outbound/><on-error/></policies>'):
            inventory = copy.deepcopy(self.inventory)
            inventory[policy_id] = ok({"properties": {"value": xml}})
            transport = Transport(inventory)
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport)
            self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_policy_preflight_requires_etag_and_other_prerequisites(self):
        policy_id = self.plan["apimId"] + "/policies/policy"
        factory = '<policies><inbound/><backend><forward-request/></backend><outbound/><on-error/></policies>'
        for reason in ("etag", "named-value", "firewall"):
            inventory = copy.deepcopy(self.inventory)
            inventory[policy_id] = ok({"etag": '"policy-version"', "properties": {"value": factory}})
            if reason == "etag": inventory[policy_id]["body"].pop("etag")
            elif reason == "named-value": inventory[self.plan["apimId"] + "/namedValues/core-subscription-key-header"] = ok({}, 404)
            else: inventory[self.group["id"]]["body"]["properties"]["ruleCollections"] = []
            transport = Transport(inventory)
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
            self.assertFalse(any(call[0] != "GET" for call in transport.calls))

    def test_policy_concurrent_edit_or_failed_readback_reports_failure_after_child_deployment(self):
        policy_id = self.plan["apimId"] + "/policies/policy"
        factory = '<policies><inbound/><backend><forward-request/></backend><outbound/><on-error/></policies>'
        for reason in ("conflict", "ignored"):
            inventory = copy.deepcopy(self.inventory)
            inventory[policy_id] = ok({}, 404)
            class ChangedPolicy(Transport):
                def request(self, method, path, body=None, headers=None):
                    if method == "PUT" and path.split("?")[0] == policy_id:
                        self.calls.append((method, path, body, headers))
                        return ok({}, 412 if reason == "conflict" else 200)
                    return super().request(method, path, body, headers)
            transport = ChangedPolicy(inventory)
            with self.subTest(reason=reason), self.assertRaises((ValueError, publish.DeploymentError)):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
            self.assertTrue(any(call[0] == "PUT" and "/deployments/" in call[1] for call in transport.calls))

    def test_common_preflight_allows_unrelated_custom_global_edits_and_named_value_case(self):
        """独自設定を全体上書きせず保持し、実際の共通ブロックだけを照合する。"""
        policy_id = self.plan["apimId"] + "/policies/policy"
        document = ET.fromstring(render_service_policy())
        ET.SubElement(document.find("inbound"), "set-variable", {"name": "custom-setting", "value": "preserved"})
        custom = ET.tostring(document, encoding="unicode")
        self.inventory[policy_id]["body"]["properties"]["value"] = custom
        for name in self.plan["commonAuthentication"]:
            props = self.inventory[self.plan["apimId"] + "/namedValues/" + name]["body"]["properties"]
            props["value"] = props["value"].upper()
        transport = Transport(self.inventory)
        result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
        self.assertEqual(result["status"], "management-plane-published")
        self.assertEqual(self.inventory[policy_id]["body"]["properties"]["value"], custom)
        self.assertTrue(any(headers == {"Accept": "application/json"} for method, path, _, headers in transport.calls if method == "GET" and "/policies/policy?" in path))
        self.assertTrue(all("/policies/policy" not in path and "/namedValues/" not in path
                            for method, path, _, _ in transport.calls if method != "GET"))

    def test_common_policy_reads_request_rawxml_before_and_after_first_publication(self):
        """ARM の既定 XML 表現による属性の再エスケープと、実際の変更を区別する。"""
        from urllib.parse import parse_qs,urlsplit
        policy_id=self.plan["apimId"]+"/policies/policy"
        inventory=copy.deepcopy(self.inventory)
        inventory[policy_id]=ok({},404)
        class PolicyRepresentations(Transport):
            def request(self,method,path,body=None,headers=None):
                response=super().request(method,path,body,headers)
                if method=="GET" and path.split("?")[0]==policy_id and response.get("statusCode")==200:
                    properties=response["body"]["properties"]
                    if parse_qs(urlsplit(path).query).get("format")!=["rawxml"]:
                        properties["format"]="xml"
                        properties["value"]=properties["value"].replace("&quot;","&amp;quot;")
                return response
        transport=PolicyRepresentations(inventory)
        first=publish.execute_plan(self.config,self.state,self.plan,self.template,transport,sleep=lambda _:None)
        self.assertTrue(first["commonAuthenticationPolicyUpdated"])
        again=publish.verify_common_authentication(self.plan,transport)
        self.assertFalse(again["changed"])
        policy_calls=[call for call in transport.calls if call[1].split("?")[0]==policy_id]
        self.assertEqual(len([call for call in policy_calls if call[0]=="PUT"]),1)
        for method,path,_,headers in policy_calls:
            with self.subTest(method=method,path=path):
                query=parse_qs(urlsplit(path).query)
                if method=="GET":
                    self.assertEqual(query.get("format"),["rawxml"])
                    self.assertEqual(headers,{"Accept":"application/json"})
                else:
                    self.assertNotIn("format",query)

    def test_offline_renderer_generates_reviewable_policy_without_overwriting_existing_file(self):
        from deployment.helpers.private_permissions import check_private_permissions

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "service.xml"
            self.assertEqual(render_apim_policy.main(["--output", str(output)]), 0)
            check_private_permissions(output)
            xml = output.read_text(encoding="utf-8")
            self.assertEqual(xml, render_service_policy())
            self.assertNotIn("__AUTHENTICATION_TELEMETRY_XML__", xml)
            self.assertNotIn("__L7_INGRESS_", xml)
            # 入口検証はSTEP2の部品で行い、共通ポリシーからその部品を呼び出す。
            ingress = ET.fromstring(xml).find('./inbound/include-fragment[@id="core-trusted-ingress"]')
            self.assertIsNotNone(ingress)
            self.assertEqual(ingress.get('fragment-id'), 'core-trusted-ingress')
            publish.validate_common_authentication_policy(xml)
            with self.assertRaises(FileExistsError):
                render_apim_policy.main(["--output", str(output)])


    def test_coherent_foreign_apim_identity_is_rejected_before_publication(self):
        with self.assertRaises(ValueError):
            publish.prepare_plan(self.config, self.renamed_apim_state("apim-unrelated-environment"))

    def test_standard_plan_preserves_external_tool_url_without_hosting_metadata(self):
        """ツールの配備先は独立入力であり、Gatewayの資源名から推測しない。"""
        config = copy.deepcopy(self.config)
        config["apiDefinitions"][1]["backendUrl"] = "https://tools.example.com/mcp"
        plan = publish.prepare_plan(config, self.state)
        self.assertEqual(plan["parameters"]["apiDefinitions"]["value"][1]["backendUrl"],
                         "https://tools.example.com/mcp")
        self.assertNotIn("platformTools", plan)
        self.assertNotIn("managementApplication", plan)

    def test_operation_backends_resolve_owned_services_and_extend_firewall_destinations(self):
        config = copy.deepcopy(self.config)
        operation = config["apiDefinitions"][0]["operations"][0]
        operation["backendOverride"] = {"backendService": "external", "backendUrl": "https://speech.example.com/api"}
        plan = publish.prepare_plan(config, self.state)
        self.assertEqual(plan["firewall"]["externalFqdns"], ["sample.azurecontainerapps.io", "speech.example.com"])
        published = plan["parameters"]["apiDefinitions"]["value"][0]
        self.assertEqual(published["operations"][0]["backendOverride"]["backendUrl"], "https://speech.example.com/api")
        operation["backendOverride"] = {"backendService": "foundryCognitive"}
        published = publish.prepare_plan(config, self.state)["parameters"]["apiDefinitions"]["value"][0]
        cognitive_origin = "https://" + FIXTURE_LLM_ACCOUNT + ".cognitiveservices.azure.com"
        self.assertEqual(published["operations"][0]["backendOverride"]["backendUrl"], cognitive_origin)
        self.assertNotIn("backendUrl", operation["backendOverride"])

    def test_operation_backends_reject_credential_urls_before_publication(self):
        config = copy.deepcopy(self.config)
        config["apiDefinitions"][0]["operations"][0]["backendOverride"] = {
            "backendService": "external", "backendUrl": "https://speech.example.com/api?token=private"}
        with self.assertRaisesRegex(ValueError, "credential-bearing"):
            publish.prepare_plan(config, self.state)

    def test_standard_name_rejects_foreign_apim_scope(self):
        for group in ("rg-other-svc", "rg-test-fixture-svc/other"):
            state = copy.deepcopy(self.state)
            state["outputs"]["services"]["apim"] = state["outputs"]["services"]["apim"].replace("rg-test-fixture-svc", group)
            with self.subTest(group=group), self.assertRaises(ValueError):
                publish.prepare_plan(self.config, state)

    def test_model_catalog_is_used_for_descriptions_and_omitted_from_runtime_settings(self):
        """説明生成後の配備設定では個別の制約や既定値を保ち、掲載候補を取り除く。"""
        config = copy.deepcopy(self.config)
        config.update(management={}, certificate={}, credentialProviders=[])
        model_api, stream = config["apiDefinitions"]
        config["services"]["modelDeployments"] = [
            {"name": "fixture-model", "modelName": "fixture-model", "modelFormat": "OpenAI", "foundry": "foundryLanguage"}
        ]
        model_api["authorization"]["operationConstraints"]["invoke"].update(
            kind="bodyModel", allowedModels=["fixture-model"], modelSettings={"fixture-model": {"maxRequestBytes": 1024}})
        stream.update(apiType="websocket", backendUrl="wss://stream.example.com",
                      websocket={"queryParameters": {}, "defaultModel": "standard", "allowedModels": ["standard", "mini"]})
        stream["operations"][0].update(method="GET", urlTemplate="/")
        original_apis = copy.deepcopy(config["apiDefinitions"])
        native = build_bicep_configuration(config)["apiDefinitions"]
        publication = publish.prepare_plan(config, self.state)["parameters"]["apiDefinitions"]["value"]
        self.assertEqual(config["apiDefinitions"], original_apis)
        self.assertEqual([api["catalogDescription"] for api in native], [api["catalogDescription"] for api in publication])
        self.assertIn("fixture-model", publication[0]["catalogDescription"])
        self.assertIn("standard, mini", publication[1]["catalogDescription"])
        for original, built, published in zip(config["apiDefinitions"], native, publication):
            built.pop("catalogDescription")
            published.pop("catalogDescription")
            self.assertEqual(built, original)
            expected = copy.deepcopy(original)
            if expected["backendService"] == "foundryOpenAi":
                expected["backendUrl"] = FIXTURE_LLM_OPENAI_ORIGIN + "/openai/v1"
                del expected["authorization"]["operationConstraints"]["invoke"]["allowedModels"]
            else:
                del expected["websocket"]["allowedModels"]
            self.assertEqual(published, expected)

    def test_api_plan_requires_applied_permanent_http_ingress(self):
        """公開host・入口secretの準備を検査し、廃止した8443出力には依存しない。"""
        for change in ("disabled", "missing", "host", "proof"):
            state = copy.deepcopy(self.state)
            feature = state["outputs"]["ingressSecrets"]
            if change == "disabled":
                feature["enabled"] = False
            elif change == "missing":
                del state["outputs"]["ingressSecrets"]
            elif change == "host":
                feature["publicHostName"] += ".invalid"
            else:
                feature["l7IngressEnabled"] = False
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Deploy the infrastructure"):
                publish.prepare_plan(self.config, state)

    def test_publication_plan_and_template_validate_api_types(self):
        config = copy.deepcopy(self.config)
        config["apiDefinitions"][0]["apiType"] = "unsupported"
        with self.assertRaisesRegex(ValueError, "supports HTTP, WebSocket and MCP"):
            publish.prepare_plan(config, self.state)
        properties = {"type": "unsupported"}
        template = {"resources": [{"type": "Microsoft.ApiManagement/service/apis", "properties": properties}]}
        with self.assertRaisesRegex(ValueError, "requires a supported API type"):
            publish.validate_publication_template(template)
        for api_type in ("http", "websocket", "mcp"):
            with self.subTest(api_type=api_type):
                properties["type"] = api_type
                publish.validate_publication_template(template)

    def test_foreign_state_names_and_unprepared_feature_flags_fail_offline(self):
        for key in ("subscription", "groups", "names", "l7", "realtime"):
            state = copy.deepcopy(self.state)
            if key == "subscription": state["subscriptionId"] = "other"
            elif key == "groups": state["resourceGroupNames"]["nw"] = "rg-other"
            elif key == "names": state["outputs"]["names"]["keyVault"] = "kv-other"
            elif key == "l7": state["outputs"]["ingressSecrets"]["l7IngressEnabled"] = False
            else: state["outputs"]["ingressSecrets"]["realtimeEnabled"] = False
            with self.subTest(key=key), self.assertRaises(ValueError):
                publish.prepare_plan(self.config, state)

    def test_foreign_backend_ports_ip_literals_and_credential_urls_fail_offline(self):
        for value in ("https://host.example.com:8443", "http://host.example.com", "https://169.254.169.254", "https://host.example.com?api-key=PRIVATE"):
            config = copy.deepcopy(self.config); config["apiDefinitions"][1]["backendUrl"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                publish.prepare_plan(config, self.state)

    def test_firewall_merge_preserves_existing_collections_and_is_idempotent(self):
        body, changed, etag = publish.merge_firewall(ok(self.group), self.plan)
        self.assertTrue(changed); self.assertEqual(etag, '"fixture-etag"')
        collections = body["properties"]["ruleCollections"]
        self.assertEqual(collections[1], self.other_collection)
        self.assertEqual(collections[0]["rules"][0], self.old_rule)
        rule = collections[0]["rules"][-1]
        self.assertEqual(rule["sourceAddresses"], ["10.40.2.64/26"])
        self.assertEqual(rule["targetFqdns"], ["sample.azurecontainerapps.io"])
        repeated = {"id": self.group["id"], "etag": '"next"', **body}
        self.assertFalse(publish.merge_firewall(ok(repeated), self.plan)[1])

    def test_firewall_readonly_size_is_neither_sent_nor_used_as_a_configuration_postcondition(self):
        """宛先追加でsizeが旧値→新値へ変わっても、規則が同じなら保持確認を通す。"""
        group = copy.deepcopy(self.group)
        group["properties"]["size"] = "0.001000000 MB"
        body, changed, _ = publish.merge_firewall(ok(group), self.plan)
        self.assertTrue(changed)
        self.assertNotIn("size", body["properties"])
        self.assertNotIn("provisioningState", body["properties"])
        self.assertEqual(group["properties"]["size"], "0.001000000 MB")
        observed = copy.deepcopy(body["properties"])
        observed.update(size="0.002000000 MB", provisioningState="Succeeded")
        self.assertTrue(publish._contains(observed, body["properties"]))

    def test_duplicate_apim_firewall_rules_fail_before_any_merge(self):
        group = copy.deepcopy(self.group)
        rules = group["properties"]["ruleCollections"][0]["rules"]
        rules.extend({"name": "allow-apim-approved-services"} for _ in range(2))
        before = copy.deepcopy(group)
        with self.assertRaisesRegex(ValueError, "duplicated"):
            publish.merge_firewall(ok(group), self.plan)
        self.assertEqual(group, before)

    def test_apim_firewall_rule_can_receive_its_first_destination(self):
        plan = copy.deepcopy(self.plan)
        plan["firewall"]["externalFqdns"] = []
        self.assertFalse(publish.merge_firewall(ok(self.group), plan)[1])
        group = copy.deepcopy(self.group)
        group["properties"]["ruleCollections"][0]["rules"].append({
            "name": "allow-apim-approved-services", "ruleType": "ApplicationRule",
            "sourceAddresses": [plan["firewall"]["sourcePrefix"]],
            "protocols": [{"protocolType": "Https", "port": 443}], "terminateTLS": False,
            "targetFqdns": [],
        })
        self.assertFalse(publish.merge_firewall(ok(group), plan)[1])
        plan["firewall"]["externalFqdns"] = ["backend.example.com"]
        body, changed, _ = publish.merge_firewall(ok(group), plan)
        self.assertTrue(changed)
        self.assertEqual(body["properties"]["ruleCollections"][0]["rules"][-1]["targetFqdns"],
                         ["backend.example.com"])

    def test_apim_firewall_rule_rejects_extra_permissions_and_invalid_fqdns(self):
        changes = ({"sourceIpGroups": ["fixture-group"]}, {"destinationAddresses": ["*"]},
                   {"fqdnTags": ["fixture-tag"]}, {"targetUrls": ["example.com/restricted"]},
                   {"webCategories": ["fixture-category"]}, {"ipv6Rule": True}, {"ipv6Rule": 0},
                   {"terminateTLS": True}, {"terminateTLS": 0},
                   {"httpHeadersToInsert": [{"headerName": "X-Test", "headerValue": "fixture"}]},
                   {"targetFqdns": ["*"]}, {"targetFqdns": ["https://example.com"]},
                   {"targetFqdns": ["192.0.2.1"]})
        for fields in changes:
            group = copy.deepcopy(self.group)
            rule = {"name": "allow-apim-approved-services", "ruleType": "ApplicationRule",
                    "sourceAddresses": [self.plan["firewall"]["sourcePrefix"]],
                    "protocols": [{"protocolType": "Https", "port": 443}], "terminateTLS": False,
                    "targetFqdns": ["known.example.com"], **fields}
            group["properties"]["ruleCollections"][0]["rules"].append(rule)
            before = copy.deepcopy(group)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                publish.merge_firewall(ok(group), self.plan)
            self.assertEqual(group, before)

    def test_firewall_readback_still_rejects_changed_priorities_actions_sources_protocols_and_rules(self):
        """sizeだけを除外し、予想外の許可拡大や既存規則の欠落・変更は拒否する。"""
        body, _, _ = publish.merge_firewall(ok(self.group), self.plan)
        for reason in ("priority", "action", "source", "protocol", "other-rule", "missing-rule", "extra-target"):
            observed = copy.deepcopy(body["properties"])
            observed.update(size="0.002000000 MB", provisioningState="Succeeded")
            collection = observed["ruleCollections"][0]
            added = collection["rules"][-1]
            if reason == "priority": observed["priority"] += 1
            elif reason == "action": collection["action"]["type"] = "Deny"
            elif reason == "source": added["sourceAddresses"] = ["*"]
            elif reason == "protocol": added["protocols"][0]["port"] = 80
            elif reason == "other-rule": observed["ruleCollections"][1]["rules"][0]["targetFqdns"] = ["other.example.com"]
            elif reason == "missing-rule": collection["rules"].pop(0)
            else: added["targetFqdns"].append("unplanned.example.com")
            with self.subTest(reason=reason):
                self.assertFalse(publish._contains(observed, body["properties"]))

    def test_missing_etag_or_changed_source_protocol_never_produces_a_write(self):
        for change in ("etag", "source", "protocol"):
            group = copy.deepcopy(self.group)
            if change == "etag": group.pop("etag")
            else:
                rule = publish.merge_firewall(ok(group), self.plan)[0]["properties"]["ruleCollections"][0]["rules"][-1]
                if change == "source": rule["sourceAddresses"] = ["*"]
                else: rule["protocols"] = [{"protocolType": "Http", "port": 80}]
                group["properties"]["ruleCollections"][0]["rules"].append(rule)
            with self.subTest(change=change), self.assertRaises(ValueError):
                publish.merge_firewall(ok(group), self.plan)

    def test_execute_reads_all_prerequisites_then_updates_exact_rule_with_etag_and_apim_children_only(self):
        transport = Transport(self.inventory)
        result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
        writes = [call for call in transport.calls if call[0] != "GET"]
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[0][1].split("?")[0], self.group["id"])
        self.assertEqual(writes[0][3], {"If-Match": '"fixture-etag"'})
        self.assertEqual(writes[1][2]["properties"]["mode"], "Incremental")
        self.assertEqual(writes[1][2]["properties"]["template"], self.template)
        self.assertFalse(result["runtimeVerified"])
        self.assertTrue(result["cleanupIdsPreserved"])
        self.assertNotIn("DELETE", [call[0] for call in transport.calls])

    def failed_publication(self):
        """一部成功後の Failed を再現する。成功 outputs は意図的に付けない。"""
        return {"id": self.plan["deploymentId"], "name": self.plan["deploymentId"].rsplit("/", 1)[-1],
                "type": "Microsoft.Resources/deployments", "fixtureApimId": self.plan["apimId"],
                "tags": {"azd-env-name": self.config["environmentName"], "azd-project-name": publish.PROJECT_NAME},
                "properties": {"provisioningState": "Failed", "mode": "Incremental",
                               "parameters": copy.deepcopy(self.plan["parameters"])}}

    def test_owned_failed_publication_can_reapply_fixed_definitions_to_the_same_deployment(self):
        """同じ環境のFailed記録を照合し、outputsがなくても修正したAPIを再公開する。"""
        prior = self.failed_publication()
        prior["properties"]["parameters"]["apiDefinitions"]["value"][1]["backendUrl"] = "https://previous.example.com"
        self.inventory[self.plan["deploymentId"]] = ok(prior)
        transport = Transport(self.inventory)
        result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
        writes = [call for call in transport.calls if call[0] != "GET"]
        self.assertEqual(result["status"], "management-plane-published")
        self.assertEqual([call[0] for call in writes], ["PUT", "PUT"])
        self.assertEqual(writes[1][1].split("?", 1)[0], self.plan["deploymentId"])
        self.assertEqual(writes[1][2]["properties"]["mode"], "Incremental")
        self.assertEqual(writes[1][2]["properties"]["parameters"], self.plan["parameters"])

    def test_failed_publication_rejects_unowned_or_unknown_state_before_any_write(self):
        """他環境・実行中・未知入力の配備を上書きしない。"""
        for reason in ("id", "name", "type", "tags", "mode", "names", "header", "disabled", "missing-input",
                       "api-traversal", "api-duplicate", "foreign-output", "unknown-output", "foreign-resource", "running", "unknown"):
            prior = self.failed_publication()
            props, saved = prior["properties"], prior["properties"]["parameters"]
            if reason in ("id", "name", "type"):
                prior[reason] = "FOREIGN_PRIVATE_FIXTURE"
            elif reason == "tags": prior["tags"]["azd-project-name"] = "other"
            elif reason == "mode": props["mode"] = "Complete"
            elif reason == "names": saved["names"]["value"]["apim"] = "apim-other-prod-123abc"
            elif reason == "header": saved["subscriptionKeyHeader"]["value"] = "other-key"
            elif reason == "disabled": saved["publishApis"]["value"] = False
            elif reason == "missing-input": saved.pop("apiDefinitions")
            elif reason == "api-traversal": saved["apiDefinitions"]["value"][0]["name"] = "../../FOREIGN_PRIVATE_FIXTURE"
            elif reason == "api-duplicate": saved["apiDefinitions"]["value"].append({"name": "MODEL"})
            elif reason == "foreign-output": props["outputs"] = {"publishedApiResourceIds": {"value": [self.plan["apimId"] + "-foreign/apis/model"]}}
            elif reason == "unknown-output": props["outputs"] = []
            elif reason == "foreign-resource": props["outputResources"] = [{"id": self.plan["apimId"] + "-foreign/apis/model"}]
            elif reason == "running": props["provisioningState"] = "Running"
            else: props["provisioningState"] = "Unknown"
            inventory = copy.deepcopy(self.inventory)
            inventory[self.plan["deploymentId"]] = ok(prior)
            transport = Transport(inventory)
            with self.subTest(reason=reason), self.assertRaises(ValueError) as error:
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
            self.assertNotIn("FOREIGN_PRIVATE_FIXTURE", str(error.exception))
            self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_failed_publication_retains_generated_mcp_and_metadata_ids(self):
        """REST 元 API だけでなく生成 MCP と補助 API も、失敗時の保持対象へ数える。"""
        prior = self.failed_publication()
        prior["properties"]["parameters"]["apiDefinitions"]["value"][1]["mcp"] = {"name": "sample-mcp"}
        previous = publish._prior_published_ids(prior, self.config, self.plan)
        self.assertEqual(set(previous), {self.plan["apimId"] + "/apis/" + name
                                        for name in ("model", "sample", "sample-mcp")})

    def test_symbolic_resources_allow_children_and_only_the_compiled_existing_apim_reference(self):
        """Bicep2の参照はAPIM本体の更新ではない。辞書の値を検査して公開だけを行う。"""
        template = {"languageVersion": "2.0", "resources": {
            "apim": {"existing": True, "type": "Microsoft.ApiManagement/service",
                     "apiVersion": publish.APIM_API, "name": "[parameters('names').apim]"},
            "apis": {"type": "Microsoft.ApiManagement/service/apis"},
            "policies": {"type": "Microsoft.ApiManagement/service/apis/operations/policies"},
        }}
        transport = Transport(self.inventory)
        result = publish.execute_plan(self.config, self.state, self.plan, template, transport, sleep=lambda _: None)
        writes = [call for call in transport.calls if call[0] != "GET"]
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[1][2]["properties"]["template"], template)
        self.assertEqual(result["status"], "management-plane-published")

    def test_empty_malformed_or_non_apim_resources_fail_before_any_arm_request(self):
        reference = {"existing": True, "type": "Microsoft.ApiManagement/service",
                     "apiVersion": publish.APIM_API, "name": "[parameters('names').apim]"}
        bad_references = []
        for change in ({"existing": False}, {"existing": "true"}, {"properties": {}},
                       {"name": "another-apim"}, {"name": "[parameters('other').apim]"}):
            bad_references.append({"languageVersion": "2.0", "resources": {
                "apim": {**reference, **change}, "api": self.template["resources"][0]}})
        invalid = [None, [], {}, {"resources": []}, {"resources": {}}, {"resources": None},
                   {"resources": [None]}, {"resources": ["invalid"]}, {"resources": [{"type": None}]},
                   {"resources": [{"type": "Microsoft.ApiManagement/service"}]},
                   {"resources": [{"type": "Microsoft.ApiManagement/service/"}]},
                   {"resources": [{"type": "Microsoft.Compute/virtualMachines"}]},
                   {"resources": [{"type": "Microsoft.CognitiveServices/accounts/deployments"}]},
                   {"resources": [{"type": "Microsoft.ApiManagement/service/apis", "resources": []}]},
                   {"resources": {"apis": self.template["resources"][0]}},
                   {"languageVersion": "2.0", "resources": {"api": None}},
                   {"languageVersion": "2.0", "resources": {"": self.template["resources"][0]}},
                   {"languageVersion": "2.0", "resources": {"apim": reference}},
                   {"languageVersion": "2.0", "resources": {
                       "api": self.template["resources"][0], "vm": {"type": "Microsoft.Compute/virtualMachines"}}},
                   *bad_references]
        for template in invalid:
            transport = Transport(copy.deepcopy(self.inventory))
            with self.subTest(template=template), self.assertRaisesRegex(ValueError, "Only the API publication module"):
                publish.execute_plan(self.config, self.state, self.plan, template, transport)
            self.assertEqual(transport.calls, [])

    def test_foreign_live_tag_or_unprepared_key_prevents_all_writes(self):
        for reason in ("tag", "key"):
            inventory = copy.deepcopy(self.inventory)
            if reason == "tag": inventory[self.plan["apimId"]]["body"]["tags"]["azd-product"] = "other"
            else: inventory[self.plan["apimId"] + "/namedValues/core-realtime-ticket-key"]["body"]["properties"]["keyVault"]["lastStatus"]["code"] = "Denied"
            transport = Transport(inventory)
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport)
            self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_incremental_registration_preserves_apis_outside_the_requested_set(self):
        """既存API一覧の再提出を要求せず、追加・変更分だけをIncrementalで送る。"""
        self.inventory[self.plan["deploymentId"]]["body"]["properties"]["outputs"]["publishedApiResourceIds"]["value"].append(
            self.plan["apimId"] + "/apis/gui-managed-api")
        transport = Transport(self.inventory)
        result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
        self.assertEqual(result["status"], "management-plane-published")
        writes = [call for call in transport.calls if call[0] != "GET"]
        self.assertTrue(all(call[0] == "PUT" for call in writes))
        self.assertEqual(writes[-1][2]["properties"]["mode"], "Incremental")
        self.assertNotIn("gui-managed-api", json.dumps(writes[-1][2]["properties"]["parameters"]))
        forbidden = copy.deepcopy(self.template)
        forbidden["resources"].append({"type": "Microsoft.ApiManagement/service/policies"})
        with self.assertRaisesRegex(ValueError, "global policy"):
            publish.validate_publication_template(forbidden)

    def test_publication_template_cannot_update_foundation_authentication_named_values(self):
        for name in self.plan["commonAuthentication"]:
            template = copy.deepcopy(self.template)
            template["resources"].append({"type": "Microsoft.ApiManagement/service/namedValues",
                "name": "apim-test-fixture-abc123/" + name, "properties": {"displayName": name, "secret": False, "value": "other"}})
            transport = Transport(copy.deepcopy(self.inventory))
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "authentication NamedValues"):
                publish.execute_plan(self.config, self.state, self.plan, template, transport)
            self.assertEqual(transport.calls, [])

    def test_first_registration_accepts_missing_history_but_not_unreadable_history(self):
        """基盤構築直後の404を許可し、権限不足を新規配備と誤認しない。"""
        for status in (404, 403):
            inventory = copy.deepcopy(self.inventory)
            inventory[self.plan["deploymentId"]] = ok({"fixtureApimId": self.plan["apimId"]}, status)
            transport = Transport(inventory)
            with self.subTest(status=status):
                if status == 404:
                    result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
                    self.assertEqual(result["status"], "management-plane-published")
                    self.assertEqual([call[0] for call in transport.calls if call[0] != "GET"], ["PUT", "PUT"])
                else:
                    with self.assertRaises(publish.DeploymentError):
                        publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
                    self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_missing_system_identity_or_user_assigned_secret_reference_prevents_all_writes(self):
        """SAMI の不足と、UAMI を使用した APIM の KV 参照を Azure 変更前に拒否する。"""
        for reason in ("principal", "type", "user-assigned-secret-identity"):
            inventory = copy.deepcopy(self.inventory)
            apim = inventory[self.plan["apimId"]]["body"]
            if reason == "principal":
                apim["identity"].pop("principalId")
            elif reason == "type":
                apim["identity"]["type"] = "UserAssigned"
            else:
                named = inventory[self.plan["apimId"] + "/namedValues/core-l7-ingress-secret"]["body"]
                named["properties"]["keyVault"]["identityClientId"] = "33333333-3333-4333-8333-333333333333"
            transport = Transport(inventory)
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport)
            self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_model_contract_and_scoped_roles_are_checked_while_gui_capacity_is_preserved(self):
        """容量だけのGUI変更は保持し、モデル契約・稼働状態・権限の差は書込前に拒否する。"""
        config = copy.deepcopy(self.config)
        model = {"name": "gpt-6.1-sol", "modelName": "gpt-6.1-sol", "modelVersion": "1",
                 "modelFormat": "OpenAI", "skuName": "GlobalStandard", "capacity": 1}
        config["services"] = {**config["services"], "speechEnabled": True, "grantApimFoundryModelsAccess": True, "modelDeployments": [model]}
        plan = publish.prepare_plan(config, self.state)
        for failure in (None, "model-name", "model-version", "model-format", "sku", "state", "role", "localAuth"):
            inventory = copy.deepcopy(self.inventory)
            principal = inventory[plan["apimId"]]["body"]["identity"]["principalId"]
            extra_roles = {"foundryAudio": (publish.SPEECH_USER_ROLE,),
                           "foundryCreative": (publish.COGNITIVE_SERVICES_USER_ROLE,),
                           "foundryWorkflow": (publish.COGNITIVE_SERVICES_USER_ROLE,)}
            if failure != "role":
                extra_roles["foundryLanguage"] = (publish.COGNITIVE_SERVICES_USER_ROLE,)
            add_foundry_inventory(inventory, self.state, self.tags, principal, extra_roles=extra_roles)
            foundry_id = self.state["serviceResourceIds"]["foundryLanguage"]
            inventory[foundry_id]["body"]["properties"]["disableLocalAuth"] = failure != "localAuth"
            rid = foundry_id + "/deployments/gpt-6.1-sol"
            # The operator changed capacity after initial provisioning; the
            # public configuration retains its original allocation of 1.
            inventory[rid] = ok({"id": rid, "sku": {"name": "GlobalStandard", "capacity": 7},
                "properties": {"provisioningState": "Succeeded", "model": {"name": "gpt-6.1-sol", "format": "OpenAI", "version": "1"}}})
            actual = inventory[rid]["body"]
            if failure == "model-name": actual["properties"]["model"]["name"] = "other-model"
            elif failure == "model-version": actual["properties"]["model"]["version"] = "2"
            elif failure == "model-format": actual["properties"]["model"]["format"] = "Cohere"
            elif failure == "sku": actual["sku"]["name"] = "Standard"
            elif failure == "state": actual["properties"]["provisioningState"] = "Updating"
            prior_model = copy.deepcopy(inventory[rid])
            transport = Transport(inventory)
            with self.subTest(failure=failure):
                if failure:
                    with self.assertRaises(ValueError):
                        publish.execute_plan(config, self.state, plan, self.template, transport)
                    self.assertTrue(all(call[0] == "GET" for call in transport.calls))
                else:
                    result = publish.execute_plan(config, self.state, plan, self.template, transport)
                    self.assertEqual(result["status"], "management-plane-published")
                    self.assertTrue(any(call[0] != "GET" for call in transport.calls))
                    self.assertEqual(inventory[rid], prior_model)
                    self.assertEqual(config["services"]["modelDeployments"][0]["capacity"], 1)
                    self.assertNotIn("modelDeployments", plan["parameters"])
                    self.assertTrue(all(method == "GET" or not path.split("?")[0].startswith(foundry_id)
                                        for method, path, _, _ in transport.calls))


    def test_sample_cleanup_read_expiring_shared_budget_sends_no_delete(self):
        starter = self.plan["apimId"] + "/products/starter"
        self.inventory[starter] = ok({"id": starter, "properties": {"displayName": "Starter"}})
        self.inventory[starter + "/apis"] = ok({"value": []})
        self.inventory[self.plan["apimId"] + "/subscriptions"] = ok({"value": []})
        transport = Transport(self.inventory)
        clock, starter_reads = [0], [0]
        original = transport.request
        cleanup_samples = publish.cleanup_default_samples

        def cleanup_near_deadline(*args, **kwargs):
            clock[0] = 7199
            return cleanup_samples(*args, **kwargs)
        def expiring_read(method, path, *args, **kwargs):
            result = original(method, path, *args, **kwargs)
            if method == "GET" and path.split("?", 1)[0] == starter:
                starter_reads[0] += 1
                if starter_reads[0] == 2:
                    clock[0] = 7200
            return result
        with mock.patch.object(publish, "cleanup_default_samples", side_effect=cleanup_near_deadline), \
                mock.patch.object(transport, "request", side_effect=expiring_read), \
                mock.patch.object(publish.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(publish.DeploymentError, "deadline expired before normal stage write"):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
        self.assertEqual(starter_reads[0], 2)
        self.assertIn(starter, transport.inventory)
        self.assertFalse(any(method == "DELETE" for method, *_ in transport.calls))

    def test_default_sample_cleanup_follows_successful_publication_and_is_recorded(self):
        transport = Transport(self.inventory)
        phases = []
        summary = {"status": "complete", "deletedApiIds": [], "deletedProductIds": [],
                   "skipped": []}

        def cleanup(apim_id, apis, actual_transport, **kwargs):
            self.assertTrue(any(method == "PUT" and path.startswith(self.plan["deploymentId"] + "?")
                                for method, path, _, _ in transport.calls))
            self.assertEqual(apim_id, self.plan["apimId"])
            self.assertEqual(apis, self.plan["parameters"]["apiDefinitions"]["value"])
            self.assertIs(actual_transport.inner, transport)
            phases.append("cleanup")
            return summary

        with mock.patch.object(publish, "cleanup_default_samples", side_effect=cleanup):
            result = publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
        self.assertEqual(phases, ["cleanup"])
        self.assertEqual(result["defaultSampleCleanup"], summary)

    def test_failed_publication_or_finishing_never_starts_sample_deletion(self):
        for failure in ("deployment", "policy"):
            with self.subTest(failure=failure):
                transport = Transport(copy.deepcopy(self.inventory))
                request = transport.request

                def failing_request(method, path, body=None, headers=None):
                    response = request(method, path, body, headers)
                    if failure == "deployment" and method == "PUT" and path.startswith(self.plan["deploymentId"] + "?"):
                        transport.inventory[self.plan["deploymentId"]]["body"]["properties"]["provisioningState"] = "Failed"
                    return response

                transport.request = failing_request
                with mock.patch.object(publish, "cleanup_default_samples") as cleanup, \
                        mock.patch.object(publish, "install_common_authentication", side_effect=publish.DeploymentError("policy failed") if failure == "policy" else None):
                    with self.assertRaises(publish.DeploymentError):
                        publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)
                    cleanup.assert_not_called()

    def test_sample_cleanup_failure_identifies_that_api_publication_already_succeeded(self):
        transport = Transport(self.inventory)
        with mock.patch.object(publish, "cleanup_default_samples", side_effect=ValueError("HTTP 403")):
            with self.assertRaisesRegex(publish.DeploymentError, "APIs were published.*HTTP 403"):
                publish.execute_plan(self.config, self.state, self.plan, self.template, transport, sleep=lambda _: None)

    def test_disabled_publication_can_render_but_cannot_execute(self):
        config = copy.deepcopy(self.config)
        config["publishApis"] = False
        plan = publish.prepare_plan(config, self.state)
        transport = Transport(copy.deepcopy(self.inventory))
        with self.assertRaisesRegex(ValueError, "publishApis=true"):
            publish.execute_plan(config, self.state, plan, self.template, transport)
        self.assertEqual(transport.calls, [])


    def test_formal_cohere_deployment_name_with_dot_and_uppercase_is_accepted(self):
        config = copy.deepcopy(self.config)
        name = "Cohere-rerank-v4.0-fast"
        config["services"] = {**config["services"], "modelDeployments": [{"name": name, "modelName": name,
            "modelVersion": "1", "modelFormat": "Cohere", "skuName": "GlobalStandard", "capacity": 1}]}
        plan = publish.prepare_plan(config, self.state)
        inventory = copy.deepcopy(self.inventory)
        foundry_id = self.state["serviceResourceIds"]["foundryLanguage"]
        inventory[foundry_id] = ok({"id": foundry_id, "tags": self.tags, "properties": {"disableLocalAuth": True}})
        rid = foundry_id + "/deployments/" + name
        inventory[rid] = ok({"id": rid, "sku": {"name": "GlobalStandard", "capacity": 1}, "properties": {
            "provisioningState": "Succeeded", "model": {"name": name, "version": "1", "format": "Cohere"}}})
        transport = Transport(inventory)
        result = publish.execute_plan(config, self.state, plan, self.template, transport, sleep=lambda _: None)
        self.assertEqual(result["status"], "management-plane-published")
        self.assertIn(rid, [path.split("?")[0] for method, path, _, _ in transport.calls if method == "GET"])


class CurrentAuthenticationPublicationTests(unittest.TestCase):
    """配備済みの認証ポリシーとAPI公開範囲を読取り、再配備時に照合する。"""

    def fixture(self, enabled=True):
        from tests.gateway.publication.test_entra_named_value_publication import checkpoint_fixture

        base, _, inventory, _, global_policy, saved = checkpoint_fixture(entra_enabled=enabled)
        state = {**base.state, "apiPublicationSourceCheckpoint": copy.deepcopy(saved)}
        plan = publish.prepare_plan(base.config, state)
        inventory[plan["apimId"] + "/policies/policy"] = ok(
            {"properties": {"format": "rawxml", "value": global_policy}, "etag": '"current-fixture"'},
            headers={"ETag": '"current-fixture"'})
        identifiers = set(render_common_authentication_fragments(entra_enabled=enabled))
        fragments = {entry["suffix"].removeprefix("/policyFragments/"): entry["value"]
                     for entry in saved["source"]["policies"]
                     if entry["suffix"].removeprefix("/policyFragments/") in identifiers}
        return base, state, plan, inventory, global_policy, fragments

    def test_management_preflight_uses_actual_current_dictionary_in_both_states_and_stays_read_only(self):
        for enabled in (False, True):
            for mode in ("valid", "modified", "missing"):
                base, state, plan, inventory, global_policy, fragments = self.fixture(enabled)
                identifier = "core-entra-authentication-error" if enabled else "core-common-authentication"
                resource_id = plan["apimId"] + "/policyFragments/" + identifier
                if mode == "missing":
                    inventory[resource_id] = ok({}, 404)
                elif mode == "modified":
                    value = inventory[resource_id]["body"]["properties"]["value"]
                    if enabled:
                        document = ET.fromstring(value)
                        document.find(".//set-header[@name='WWW-Authenticate']/value").text = "Changed challenge"
                        value = ET.tostring(document, encoding="unicode")
                    else:
                        self.assertIn("Invalid subscription key", value)
                        value = value.replace("Invalid subscription key", "Unreviewed failure", 1)
                    inventory[resource_id]["body"]["properties"]["value"] = value
                before_config, before_state, before_inventory = (copy.deepcopy(value) for value in
                                                                 (base.config, state, inventory))
                transport = Transport(inventory)
                with self.subTest(entra=enabled, mode=mode):
                    if mode == "valid":
                        with mock.patch.object(publish, "transition_common_authentication_policy",
                                               wraps=publish.transition_common_authentication_policy) as transition:
                            result = publish.verify_common_authentication(plan, transport)
                        self.assertEqual(transition.call_count, 1)
                        self.assertEqual(transition.call_args.kwargs["previous_fragments"], fragments)
                        self.assertEqual(result["previousValue"], global_policy)
                        self.assertEqual(result["previousFragments"], fragments)
                        self.assertEqual(result["previousEntra"], plan["entraAuthentication"] if enabled else None)
                        validate_common_authentication_policy(result["value"], entra=plan["entraAuthentication"])
                        result["previousFragments"]["core-common-authentication"] = "Untrusted result mutation"
                    else:
                        with self.assertRaises((ValueError, publish.DeploymentError)):
                            publish.verify_common_authentication(plan, transport)
                    self.assertEqual(base.config, before_config)
                    self.assertEqual(state, before_state)
                    self.assertEqual(inventory, before_inventory)
                    self.assertTrue(all(method == "GET" for method, *_ in transport.calls))

    def test_partial_publication_retains_prior_api_scope_and_actual_recomputed_dictionary(self):
        class ScopeReadReached(Exception):
            """Stop before unrelated source generation; authentication executes normally."""

        for altered in (False, True):
            base, state, _, inventory, global_policy, fragments = self.fixture()
            settings = copy.deepcopy(state["apiPublicationSourceCheckpoint"]["entraAuthentication"])
            base.config["apiDefinitions"] = base.config["apiDefinitions"][:1]
            plan = publish.prepare_plan(base.config, state)
            self.assertEqual(plan["entraAuthentication"]["apiNames"], ["model"])
            before_config, before_state, before_inventory = (copy.deepcopy(value) for value in
                                                             (base.config, state, inventory))
            transport, calls, strict_results = Transport(inventory), [], []
            transition = publish.transition_common_authentication_policy

            def checked_transition(*args, **kwargs):
                calls.append(copy.deepcopy(kwargs))
                if len(calls) == 2 and altered:
                    value = kwargs["previous_fragments"]["core-common-authentication"]
                    self.assertIn("Invalid subscription key", value)
                    kwargs["previous_fragments"]["core-common-authentication"] = value.replace(
                        "Invalid subscription key", "Unreviewed intermediate failure", 1)
                value, changed = transition(*args, **kwargs)
                validate_common_authentication_policy(value, entra=kwargs["entra"])
                strict_results.append(value)
                return value, changed

            # Replace only foundation checks unrelated to this contract. Both
            # real transitions must use the read dictionary before source work.
            with self.subTest(altered=altered), mock.patch.object(
                    publish, "verify_subscription_products"), mock.patch.object(
                    publish, "verify_credential_login"), mock.patch.object(
                    publish, "verify_websocket_diagnostics"), mock.patch.object(
                    publish, "merge_firewall", return_value=({}, False, '"unchanged"')), mock.patch.object(
                    publish, "transition_common_authentication_policy", side_effect=checked_transition), mock.patch.object(
                    publish.entra_publication, "_source_manifest", side_effect=ScopeReadReached) as source_reader:
                with self.assertRaises(ValueError if altered else ScopeReadReached):
                    publish.execute_plan(base.config, state, plan, base.template, transport, sleep=lambda _: None)
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0]["previous_fragments"], fragments)
                self.assertEqual(calls[1]["previous_fragments"], fragments)
                self.assertEqual(calls[1]["entra"]["apiNames"], ["model", "sample"])
                self.assertEqual(calls[1]["previous_entra"], settings)
                self.assertEqual(len(strict_results), 1 if altered else 2)
                if altered:
                    source_reader.assert_not_called()
                else:
                    self.assertEqual(source_reader.call_args.args[2], {"model", "sample"})
                    self.assertEqual(source_reader.call_args.args[3], global_policy)
                self.assertEqual(base.config, before_config)
                self.assertEqual(state, before_state)
                self.assertEqual(inventory, before_inventory)
                self.assertTrue(all(method == "GET" for method, *_ in transport.calls))


if __name__ == "__main__":
    unittest.main()
