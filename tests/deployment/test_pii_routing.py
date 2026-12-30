"""専用 PII 経路の初回、既存 REST からの切替、権限・所有不一致を合成データで検査する。"""
import base64
import copy
import json
import unittest
from unittest.mock import patch
from uuid import UUID

from deployment.helpers import pii_routing as routing
from deployment.helpers.responses_activation import switch_socket
from deployment.arm_response import DeploymentError
from deployment.helpers import apim_authentication as auth
from deployment.helpers.apim_common_authentication import render_common_authentication_fragments


# 閉域向けの名前・IDはすべて独立した合成入力から生成する。通信は下の request で完結する。
CONFIG = {"environmentName": "test", "productName": "sample", "resourceStem": "test-sample",
          "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "location": "test", "tenantId": str(UUID(int=1)),
          "services": {"apimInstanceId": "sample"}, "resourceGroupNames": {"svc": "rg-test-sample-svc"},
          "gateway": {"piiRelayEnabled": True, "responsesWebSocketEnabled": True, "authentication": {
              "subscriptionKeyHeader": "api-key"}},
          "apiDefinitions": [{"name": "openai-inference-v1", "released": True, "subscriptionKeyHeader": "api-key",
                              "operations": [{"name": "responses-create", "method": "POST",
                                              "urlTemplate": "/responses", "piiMasking": "responses"}]}]}
APP = "ca-" + CONFIG["resourceStem"] + "-pii"
DOMAIN = ".".join(("synthetic", CONFIG["location"], "azurecontainerapps.io"))
PLATFORM = {"appName": APP, "defaultDomain": DOMAIN, "backendHost": APP + "." + DOMAIN}
SECRETS = "https://" + routing.apim_vault_name(CONFIG["resourceStem"]) + ".vault.azure.net/secrets/"
APIM = ("/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-test-sample-svc/providers/"
        "Microsoft.ApiManagement/service/apim-test-sample-sample")
HTTP = "/apis/openai-inference-v1"
WS = "/apis/core-responses-ws"
PRODUCT = "/products/core-responses-relay-users"
KEY = "/namedValues/core-pii-ingress-key"
BACKEND = "/backends/core-pii-relay"
POLICY = "/operations/onHandshake/policies/policy"
KEY_PRODUCT = "/products/released-apis"


class CurrentRouting(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(CONFIG)
        self.entries = {}
        self.requests = []
        self.service = {
            "name": "apim-test-sample-sample", "type": "Microsoft.ApiManagement/service", "location": "test",
            "identity": {"type": "SystemAssigned", "principalId": "<ENTRA_OBJECT_ID>"},
            "tags": {"azd-env-name": "test", "azd-product": "sample", "module": "svc"},
            "properties": {"provisioningState": "Succeeded", "virtualNetworkType": "Internal",
                           "gatewayUrl": "https://" + routing.apim_name(CONFIG) + ".azure-api.net"}}

    def request(self, verb, path, headers=None):
        self.assertEqual(verb, "GET")
        self.assertTrue(path.startswith(APIM))
        suffix = path[len(APIM):].split("?")[0]
        self.requests.append(suffix)
        if not suffix:
            body = {"id": APIM, **self.service}
        elif suffix not in self.entries:
            return {"statusCode": 404}
        else:
            item = self.entries[suffix]
            if isinstance(item, str):
                self.assertIn("format=rawxml", path)
                item = {"value": item}
            if isinstance(item, list):
                body = {"value": [{"id": APIM + val} if isinstance(val, str) else val for val in item]}
            else:
                body = {"id": APIM + suffix, "properties": item}
                if suffix == WS:
                    body["type"] = "Microsoft.ApiManagement/service/apis"
        return {"statusCode": 200, "body": body}

    def verify(self, socket=True, after=True):
        return routing.verify_routing(self.config, self, PLATFORM, provision_socket=socket, after=after)

    def rest(self):
        self.entries[BACKEND] = {"protocol": "http", "url": "https://" + PLATFORM["backendHost"],
                                 "tls": {"validateCertificateChain": True, "validateCertificateName": True}}
        self.entries[KEY] = {"displayName": "core-pii-ingress-key", "secret": True, "keyVault": {
            "secretIdentifier": SECRETS + "core-pii-ingress-key",
            "lastStatus": {"code": "Success"}}}

    def publish(self, entra=True, released=True):
        self.rest()
        self.config["apiDefinitions"][0]["released"] = released
        if entra:
            self.config["gateway"]["authentication"]["entra"] = {
                "audience": str(UUID(int=2)), "requiredScope": "Gateway.Invoke",
                "userLimits": {"tokensPerMinute": None, "tokenQuota": None,
                               "requestRate": {"calls": 10, "renewalPeriodSeconds": 60}}}
        options = auth.entra_authentication_settings(self.config)
        self.entries["/policies/policy"] = auth.render_service_policy(entra=options)
        self.entries["/policyFragments/core-trusted-ingress"] = routing.render_trusted_ingress_fragment()
        self.entries["/policyFragments/core-credential-browser-exception"] = routing.render_browser_exception_fragment()
        self.entries["/namedValues/core-l7-ingress-enabled"] = {
            "displayName": "core-l7-ingress-enabled", "secret": False, "value": "true"}
        self.entries["/namedValues/core-l7-ingress-secret"] = {
            "displayName": "core-l7-ingress-secret", "secret": True, "keyVault": {
                "secretIdentifier": SECRETS + "core-l7-ingress-secret",
                "lastStatus": {"code": "Success"}}}
        for name, value in render_common_authentication_fragments(entra_enabled=entra).items():
            self.entries["/policyFragments/" + name] = value
        for name, value in (auth.common_authentication_settings(self.config) |
                            auth.entra_authentication_named_values(options)).items():
            self.entries["/namedValues/" + name] = {"displayName": name, "secret": False, "value": value}
        self.entries[HTTP] = {"path": "models/openai/v1", "subscriptionRequired": True,
                              "subscriptionKeyParameterNames": {"header": "api-key"}}
        self.entries[HTTP + "/operations/responses-create"] = {"method": "POST", "urlTemplate": "/responses"}
        self.entries[HTTP + "/operations/responses-create/policies/policy"] = (
            '<policies><inbound><base /></inbound></policies>')
        metadata = base64.b64encode(b'http\n{}\n{"piiMaskingOperations":{"responses-create":"responses"}}').decode()
        self.entries[HTTP + "/policies/policy"] = (
            f'<policies><inbound><set-variable name="gatewayApiSettingsSource" value="{metadata}" />'
            '<include-fragment id="core-api-settings" fragment-id="core-api-settings" /><base />'
            '<choose><when><set-backend-service backend-id="core-pii-relay" />'
            '<rewrite-uri template="@(&quot;/internal/pii/&quot; + context.Operation.Id)" copy-unmatched-params="false" />'
            '<set-variable name="gatewayPiiRelaySelected" value="@(true)" /></when></choose></inbound></policies>')
        self.entries[HTTP + "/products"] = []
        if entra:
            employee = "/products/core-entra-model-users"
            self.entries[HTTP + "/products"].append(employee)
            self.entries[employee] = {"subscriptionRequired": False, "description": "core-owned-entra-model-users-v1"}
            self.entries[employee + "/policies/policy"] = routing.OPEN_POLICY
        if released:
            self.entries[HTTP + "/products"].append(HTTP + KEY_PRODUCT)
            self.entries[KEY_PRODUCT] = {"subscriptionRequired": True, "displayName": "Released APIs"}
        flags = {"entraEnabled": entra, "released": released}
        self.handshake = routing._handshake(PLATFORM["backendHost"], flags)
        self.assertNotRegex(self.handshake, r"__[A-Z_]+__")
        for node in routing._xml(self.handshake).iter("include-fragment"):
            name = node.get("fragment-id")
            template, = (routing.GATEWAY / "policies/fragments").glob(f"*/{name}/{name}.xml")
            self.entries["/policyFragments/" + name] = routing.render_audit_policy(template.read_text(encoding="utf-8"))
        return flags

    def socket(self, flags):
        self.entries[WS] = {"displayName": "Internal Responses WebSocket", "apiRevision": "1", "type": "websocket",
                            "protocols": ["wss"], "path": "internal/responses-ws", "subscriptionRequired": True,
                            "subscriptionKeyParameterNames": {"header": "api-key", "query": "subscription-key"},
                            "serviceUrl": "wss://" + PLATFORM["backendHost"] + "/internal/responses-ws"}
        self.entries[WS + "/revisions"] = [{"apiRevision": "1", "isCurrent": True, "isOnline": True,
                                            "apiId": WS + ";rev=1"}]
        self.entries[WS + POLICY] = self.handshake
        self.entries[WS + "/products"] = [KEY_PRODUCT] if flags["released"] else []
        if flags["entraEnabled"]:
            self.entries[PRODUCT] = {"displayName": "Internal Responses relay", "state": "notPublished",
                                     "description": "core-owned-responses-relay-v1", "subscriptionRequired": False}
            self.entries[PRODUCT + "/policies/policy"] = routing.OPEN_POLICY
            self.entries[PRODUCT + "/apis"] = [WS]
            self.entries[WS + "/products"].append(PRODUCT)

    def test_rest_can_be_prepared_before_first_api_publication(self):
        self.config["gateway"].update(piiRelayEnabled=False, responsesWebSocketEnabled=False)
        self.config["apiDefinitions"] = []
        self.assertEqual(self.verify(False, False), {"entraEnabled": False, "released": False})
        self.assertNotIn(WS, self.requests)
        with self.assertRaises(ValueError):
            self.verify(False, True)
        self.rest()
        self.verify(False, True)
        with self.assertRaises(ValueError):
            self.verify(True, False)

    def test_never_adopt_unrelated_or_unsafe_relay_dependencies(self):
        self.rest()
        for target, changes in [(self.service["tags"], {"module": "other"}),
                                (self.service["properties"], {"virtualNetworkType": "External"}),
                                (self.entries[KEY], {"secret": False}),
                                (self.entries[KEY]["keyVault"], {"secretIdentifier": "https://other.invalid"}),
                                (self.entries[BACKEND], {"credentials": {"header": "other"}}),
                                (self.entries[BACKEND]["tls"], {"validateCertificateChain": False}),
                                (self.entries[BACKEND], {"url": "https://other.invalid"})]:
            with self.subTest(fields=list(changes)), patch.dict(target, changes), self.assertRaises(ValueError):
                self.verify(False, False)
        with patch.dict(self.entries[KEY]["keyVault"], {"lastStatus": {"code": "Failed"}}):
            with self.assertRaises(ValueError):
                self.verify(False, True)
            with self.assertRaises(ValueError):
                self.verify(True, False)

    def test_first_socket_then_existing_and_postflight(self):
        for entra, released in ((True, True), (True, False), (False, True)):
            with self.subTest(entra=entra, released=released):
                self.setUp()
                self.config["gateway"]["responsesWebSocketEnabled"] = False
                flags = self.publish(entra, released)
                self.assertEqual(self.verify(after=False), flags)
                with self.assertRaises(ValueError):
                    self.verify()
                self.socket(flags)
                self.assertEqual(self.verify(after=False), flags)
                self.assertEqual(self.verify(), flags)
                self.config["gateway"]["responsesWebSocketEnabled"] = True
                self.assertEqual(self.verify(), flags)

    def test_websocket_requires_the_fixed_route_after_publication(self):
        self.socket(self.publish())
        for change in ({"type": "http"}, {"protocols": ["ws", "wss"]}, {"subscriptionRequired": False},
                       {"path": "internal/other"}, {"serviceUrl": "wss://disabled.invalid/internal/responses-ws"}):
            with self.subTest(change=change), patch.dict(self.entries[WS], change), self.assertRaises(ValueError):
                self.verify()

    def test_only_prepared_api_opens_and_stop_needs_no_inference_dependencies(self):
        flags = self.publish()
        self.socket(flags)
        opened = self.entries[WS]["serviceUrl"]
        closed = "wss://disabled.invalid/internal/responses-ws"
        self.entries[WS]["serviceUrl"] = closed
        self.assertEqual(routing.verify_routing(self.config, self, PLATFORM, provision_socket=True,
                                               after=True, closed_required=True), flags)
        history = []
        read = self.request

        def request(method, url, body=None, headers=None):
            if method == "GET":
                return dict(read(method, url, headers=headers), headers={"ETag": '"current"'})
            self.assertEqual(method, "PATCH")
            self.assertEqual(headers, {"If-Match": '"current"'})
            self.assertEqual(url.split("?")[0], APIM + WS)
            history.append(body)
            self.entries[WS]["serviceUrl"] = body["properties"]["serviceUrl"]
            return {"statusCode": 200}

        self.request = request
        switch_socket(self.config, self, open_host=PLATFORM["backendHost"])
        self.assertEqual(history, [])
        switch_socket(self.config, self, open_host=PLATFORM["backendHost"], execute=True)
        self.verify()
        with self.assertRaises(ValueError):
            routing.verify_routing(self.config, self, PLATFORM, provision_socket=True, after=True, closed_required=True)
        del self.entries[BACKEND], self.entries[KEY]
        for _ in range(2):
            switch_socket(self.config, self, execute=True)
        self.assertEqual(history, [{"properties": {"serviceUrl": url}} for url in (opened, closed)])

    def test_target_change_requires_etag_and_conflict_is_not_retried(self):
        self.socket(self.publish())
        with self.assertRaisesRegex(ValueError, "ETag"):
            switch_socket(self.config, self, execute=True)
        writes = []
        read = self.request

        def conflict(method, url, body=None, headers=None):
            if method == "GET":
                return dict(read(method, url, headers=headers), headers={"etag": '"old"'})
            writes.append(method)
            return {"statusCode": 412}

        self.request = conflict
        with self.assertRaises(DeploymentError):
            switch_socket(self.config, self, execute=True)
        self.assertEqual(writes, ["PATCH"])

    def test_patch_in_progress_polls_without_sending_a_second_change(self):
        self.socket(self.publish())
        read, writes = self.request, []

        def accepted(method, url, body=None, headers=None):
            if method == "GET":
                return dict(read(method, url, headers=headers), headers={"etag": '"before"'})
            writes.append(method)
            self.entries[WS].update(body["properties"], provisioningState="Updating")
            return {"statusCode": 202}

        self.request = accepted
        switch_socket(self.config, self, execute=True,
                      sleep=lambda _: self.entries[WS].update(provisioningState="Succeeded"))
        self.assertEqual(writes, ["PATCH"])
        self.assertEqual(self.entries[WS]["serviceUrl"], "wss://disabled.invalid/internal/responses-ws")

    def test_apim_api_type_aliases_must_agree(self):
        flags = self.publish()
        self.socket(flags)
        self.entries[WS]["apiType"] = self.entries[WS].pop("type")
        self.assertEqual(self.verify(), flags)
        self.entries[HTTP].update(type="http", apiType="http")
        self.entries[WS]["type"] = "websocket"
        self.assertEqual(self.verify(), flags)
        for api, kind in ((HTTP, "websocket"), (WS, "http")):
            with self.subTest(api=api), patch.dict(self.entries[api], {"apiType": kind}):
                with self.assertRaises(ValueError):
                    self.verify(after=False)
                del self.entries[api]["type"]
                with self.assertRaises(ValueError):
                    self.verify()
        del self.entries[WS]["type"], self.entries[WS]["apiType"]
        with self.assertRaises(ValueError):
            self.verify()

    def test_prepare_can_resume_only_from_owned_closed_socket(self):
        self.socket(self.publish(False, True))
        self.entries[WS]["serviceUrl"] = "wss://disabled.invalid/internal/responses-ws"
        self.entries[WS + "/products"] = []
        del self.entries[WS + POLICY]
        self.verify(after=False)
        with self.assertRaises(ValueError):
            self.verify()
        self.entries[WS]["displayName"] = "another API"
        with self.assertRaises(ValueError):
            self.verify(after=False)

    def test_compiled_routing_requires_ready_backend_and_consistent_environment_ids(self):
        from tests.deployment.test_pii_relay_bicep import CONFIG as cfg, PLATFORM as aca, SVC, group, resolve
        from tests.support.bicep_helpers import compile_bicep, template_resources

        template = compile_bicep("apps/api-gateway/deploy/pii-routing.bicep")
        resources = list(template_resources(template))
        backend, = [item for item in resources if item["type"].endswith("/backends")]
        module, = [item for item in resources if item["type"] == "Microsoft.Resources/deployments"]
        props = {"configuration": {"ingress": {"fqdn": aca["backendHost"]}},
                 "latestReadyRevisionName": "ready", "latestRevisionName": "ready"}
        refs = {aca["environmentId"]: {"vnetConfiguration": {"internal": True}, "publicNetworkAccess": "Disabled",
                                       "defaultDomain": aca["defaultDomain"]},
                SVC + "Microsoft.App/containerApps/" + aca["appName"]: props}
        params = {"stem": cfg["resourceStem"], "apimInstanceId": "sample", "__group": group("svc"),
                  "__references": refs}
        apim = SVC + "Microsoft.ApiManagement/service/apim-" + cfg["resourceStem"] + "-sample"
        self.assertCountEqual(resolve(template, module["dependsOn"], params), [apim + BACKEND, apim + KEY])
        socket = module["properties"]["template"]["resources"]
        for child, dependency in (("handshakePolicy", "prepare"), ("bearer", "employeePolicy"),
                                  ("bearer", "handshakePolicy"), ("subscription", "handshakePolicy")):
            self.assertIn(dependency, socket[child]["dependsOn"])
        url = backend["properties"]["url"]
        environment = aca["environmentId"]
        for identifiers in ({"environmentId": environment}, {"managedEnvironmentId": environment.upper()},
                            {"environmentId": environment, "managedEnvironmentId": environment.upper()}):
            with self.subTest(identifiers=identifiers), patch.dict(props, identifiers):
                self.assertEqual(resolve(template, url, params), "https://" + aca["backendHost"])
        for changes in ({}, {"managedEnvironmentId": environment, "environmentId": "other"},
                        {"environmentId": environment, "managedEnvironmentId": "other"},
                        {"environmentId": environment, "latestRevisionName": "pending"}):
            with self.subTest(changes=changes), patch.dict(props, changes), self.assertRaises(ValueError):
                resolve(template, url, params)

    def test_compiled_handshake_and_published_policy_fragments_pass_the_same_checks(self):
        from tests.deployment.test_pii_relay_bicep import resolve
        from tests.gateway.publication.test_pii_relay_publication import PiiPublicationTests, publish
        from tests.support.arm_helpers import compiled_policy_value
        from tests.support.bicep_helpers import compile_bicep, template_resources

        socket = compile_bicep("apps/api-gateway/responses-internal/main.bicep")
        publication = compile_bicep("apps/api-gateway/api-publication.bicep")
        fixture = PiiPublicationTests()
        fixture.setUp()
        plan = publish.prepare_plan(fixture.config, fixture.state)
        params = {key: arg["value"] for key, arg in plan["parameters"].items()}
        params["piiRelayHost"] = PLATFORM["backendHost"]
        operations = params["apiDefinitions"][0]["operations"]
        index = next(i for i, op in enumerate(operations) if op["name"] == "responses-create")
        http = compiled_policy_value(publication, params)
        operation = compiled_policy_value(publication, params, index, resource_name="operationPolicies")
        policy, = [item for item in template_resources(socket) if item["type"].endswith("/operations/policies")]
        for entra, released in ((True, True), (True, False), (False, True)):
            with self.subTest(entra=entra, released=released):
                self.setUp()
                flags = self.publish(entra, released)
                self.socket(flags)
                self.entries[HTTP + "/policies/policy"] = http
                self.entries[HTTP + "/operations/responses-create/policies/policy"] = operation
                self.entries[WS + POLICY] = resolve(socket, policy["properties"]["value"], {
                    "backendHost": PLATFORM["backendHost"], **flags})
                expected = {name for name in self.entries if name.startswith("/policyFragments/")}
                for resource in template_resources(publication):
                    if not resource["type"].endswith("/policyFragments"):
                        continue
                    name = resolve(publication, resource["name"], {"names": {"apim": "fixture"}})
                    key = "/policyFragments/" + name.split("/")[-1]
                    if key in expected:
                        self.entries[key] = resolve(publication, resource["properties"]["value"], {
                            "publishApis": True, "apiDefinitions": [], "credentialLogin": {},
                            "entraAuthentication": {"enabled": entra}})
                        expected.remove(key)
                self.assertFalse(expected)
                self.assertEqual(self.verify(), flags)

    def test_reject_other_products_ownership_or_unexpected_policies(self):
        self.socket(self.publish())
        for key, value in ((WS + "/products", [KEY_PRODUCT, PRODUCT, "/products/unrelated"]),
                           (HTTP + "/products", [KEY_PRODUCT]), (PRODUCT + "/apis", [WS, HTTP]),
                           (WS + "/revisions", []), (WS + "/policies/policy", routing.OPEN_POLICY),
                           (WS + POLICY, self.handshake.replace('core-rate-limit', 'other')),
                           (KEY_PRODUCT + "/policies/policy", "<policies><inbound/></policies>"),
                           ("/policyFragments/core-trusted-ingress", "<fragment/>"),
                           ("/namedValues/core-l7-ingress-enabled", {
                               "displayName": "core-l7-ingress-enabled", "secret": False, "value": "TRUE"}),
                           ("/policyFragments/core-rate-limit", "<fragment/>"),
                           ("/policyFragments/core-common-authentication", "<fragment/>"),
                           (HTTP + "/operations/responses-create/policies/policy",
                            '<policies><inbound><base/><rewrite-uri template="/other"/></inbound></policies>'),
                           (PRODUCT + "/policies/policy", "<policies/>")):
            with self.subTest(resource=key), patch.dict(self.entries, {key: value}), self.assertRaises(ValueError):
                self.verify(after=False)

    def test_no_implicit_release_or_quota_bypass(self):
        self.socket(self.publish(True, False))
        self.entries[WS + "/products"].append(KEY_PRODUCT)
        with self.assertRaisesRegex(ValueError, "Product"):
            self.verify(after=False)
        self.entries[WS + "/products"].remove(KEY_PRODUCT)
        self.config["gateway"]["authentication"]["entra"]["userLimits"]["tokenQuota"] = {
            "tokens": 123, "period": "Daily"}
        with self.assertRaisesRegex(ValueError, "token limits"):
            self.verify(after=False)
