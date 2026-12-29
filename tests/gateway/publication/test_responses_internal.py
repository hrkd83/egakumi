"""合成した主体で内部 Responses API の配備順と、コンパイル後のポリシーを確認する。"""
import base64
import json
import unittest
from uuid import UUID
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from tests.support.arm_helpers import PolicyExpression, compiled_policy_value
from tests.support.bicep_helpers import compile_bicep, template_resources
from tests import REPOSITORY


class InternalExpression(PolicyExpression):
    """接続先ラベルを検証する ARM 式に使う関数を補う。"""

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        node = self.tree if tree is None else tree
        if node[:2] == ("call", "range"):
            start, count = (self.evaluate(parameters, index, arg, bindings) for arg in node[2])
            return list(range(start, start + count))
        if node[:2] == ("call", "toLower"):
            return self.evaluate(parameters, index, node[2][0], bindings).lower()
        return super().evaluate(parameters, index, node, bindings)


def evaluate(template, value, params):
    return InternalExpression("[true()]", template.get("variables", {}),
                              functions=template.get("functions", [])).resolve(value, params)


def settings(policy):
    source = policy.find('./inbound/set-variable[@name="gatewayApiSettingsSource"]').get("value")
    kind, audit, control = base64.b64decode(source, validate=True).decode().split("\n")
    return kind, json.loads(audit), json.loads(control)


class ResponsesInternalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep("apps/api-gateway/responses-internal/main.bicep")
        cls.resources = cls.template["resources"]
        cls.params = {"apimName": "apim-example", "foundryResourceName": "synthetic-models",
                      "auditRelayClientId": str(UUID(int=1)), "auditRelayPrincipalId": str(UUID(int=2))}
        cls.guard, cls.handshake = [
            ET.fromstring(compiled_policy_value(cls.template, cls.params, resource_name=key))
            for key in ("guardPolicy", "handshakePolicy")
        ]

    def test_closed_before_policies_and_connection_is_explicit(self):
        self.assertFalse(self.template["parameters"]["connectFoundry"]["defaultValue"])
        order = ["closeSocket", "guardApi", "guardPolicy", "guardOperation", "handshakePolicy", "connectedSocket"]
        for first, second in zip(order, order[1:]):
            self.assertIn(first, self.resources[second]["dependsOn"])
        close = self.resources["closeSocket"]["properties"]["template"]
        api, = template_resources(close)
        closed = evaluate(close, api, self.params)
        self.assertEqual(closed["name"], "apim-example/core-responses-ws")
        self.assertEqual(closed["properties"]["serviceUrl"], "wss://disabled.invalid/openai/v1/responses")
        targets = [r["type"] for t in (close, self.template) for r in template_resources(t)]
        self.assertFalse(any("/products/" in target for target in targets))
        resource = self.resources["connectedSocket"]
        for enabled, label, expected in (
            (False, "synthetic-models", False), (True, "synthetic-models", True),
            (True, "-invalid", False), (True, "invalid-", False), (True, "other.invalid", False),
            (True, "other/path", False), (True, "extra:443", False), (True, "name?option", False),
        ):
            with self.subTest(enabled=enabled, label=label):
                params = dict(self.params, connectFoundry=enabled, foundryResourceName=label)
                self.assertIs(evaluate(self.template, resource["condition"], params), expected)
        active = evaluate(self.template, resource["properties"], self.params)
        self.assertEqual(active, dict(closed["properties"], serviceUrl=active["serviceUrl"]))
        url = urlsplit(active["serviceUrl"])
        self.assertEqual((url.scheme, url.netloc, url.path, url.query, url.fragment),
                         ("wss", f"{self.params['foundryResourceName']}.openai.azure.com", "/openai/v1/responses", "", ""))
        self.assertEqual(active["path"], "internal/responses-ws")
        self.assertEqual(active["protocols"], ["wss"])
        self.assertTrue(active["subscriptionRequired"])
        policy = self.resources["handshakePolicy"]
        self.assertEqual(evaluate(self.template, policy["name"], self.params),
                         "apim-example/core-responses-ws/onHandshake/policy")

    def test_guard_has_only_an_internal_check_and_no_inference_backend(self):
        api = evaluate(self.template, self.resources["guardApi"], self.params)
        self.assertEqual(api["name"], "apim-example/core-responses-guard")
        self.assertTrue(api["properties"]["subscriptionRequired"])
        self.assertEqual(api["properties"]["protocols"], ["https"])
        self.assertNotIn("serviceUrl", api["properties"])
        operation = evaluate(self.template, self.resources["guardOperation"], self.params)
        self.assertEqual(operation["name"], api["name"] + "/responses-create")
        self.assertEqual(operation["properties"]["method"], "POST")
        self.assertEqual(api["properties"]["path"] + operation["properties"]["urlTemplate"].rstrip("/"),
                         "internal/responses-guard")
        self.assertIsNone(self.guard.find(".//forward-request"))
        self.assertIsNone(self.guard.find("backend/base"))
        self.assertEqual(self.guard.find("backend/return-response/set-status").get("code"), "500")

    def test_relay_proof_is_separate_from_user_and_ingress_authentication(self):
        for policy in (self.guard, self.handshake):
            inbound = policy.find("inbound")
            self.assertIn('X-Core-L7-Ingress', inbound.find("choose/when").get("condition"))
            self.assertIn('proof.Length != 1', inbound.find("choose/when").get("condition"))
            auth = inbound.find("validate-azure-ad-token")
            self.assertIn("X-Core-Responses-Relay", auth.get("token-value"))
            self.assertEqual(auth.get("tenant-id"), "{{core-entra-tenant-id}}")
            self.assertEqual(auth.findtext("audiences/audience"), "{{core-entra-api-audience}}")
            self.assertEqual(auth.findtext("client-application-ids/application-id"), self.params["auditRelayClientId"])
            self.assertEqual(auth.findtext('required-claims/claim[@name="oid"]/value'), self.params["auditRelayPrincipalId"])
            delete = inbound.find('set-header[@name="X-Core-Responses-Relay"][@exists-action="delete"]')
            decision = inbound.find('include-fragment[@fragment-id="core-api-authentication-result"]')
            nodes = list(inbound)
            self.assertLess(nodes.index(auth), nodes.index(delete))
            verified = inbound.find('set-variable[@name="gatewayResponsesRelayVerified"]')
            self.assertEqual(verified.get("value"), "@(true)")
            self.assertLess(nodes.index(delete), nodes.index(verified))
            self.assertLess(nodes.index(verified), nodes.index(inbound.find("base")))
            self.assertLess(nodes.index(inbound.find("base")), nodes.index(decision))
            clauses = " ".join(when.get("condition") for when in inbound.iter("when"))
            self.assertIn('decision["method"] != "user"', clauses)
            for limit in ("tokensPerMinute", "tokenQuota"):
                self.assertIn(f'limits["{limit}"]?.Type != JTokenType.Null', clauses)

    def test_product_is_dedicated_and_inherits_the_service_policy(self):
        template = compile_bicep("apps/api-gateway/responses-internal/product.bicep")
        resources = {r["type"].rsplit("/", 1)[-1]: r for r in template_resources(template)}
        product = evaluate(template, resources["products"], self.params)
        self.assertEqual(product["name"], "apim-example/core-responses-relay-users")
        self.assertFalse(product["properties"]["subscriptionRequired"])
        self.assertEqual(product["properties"]["state"], "notPublished")
        policy = ET.fromstring(resources["policies"]["properties"]["value"])
        for section in ("inbound", "backend", "outbound", "on-error"):
            self.assertEqual([e.tag for e in policy.find(section)], ["base"])
        membership = resources["apis"]
        self.assertIn("policy", str(membership["dependsOn"]))
        self.assertEqual(evaluate(template, membership["copy"]["count"], self.params), 2)
        expression = InternalExpression(membership["name"], template.get("variables", {}))
        self.assertEqual({expression.evaluate(self.params, index) for index in range(2)},
                         {product["name"] + "/" + api for api in ("core-responses-ws", "core-responses-guard")})

    def test_every_create_uses_the_stateless_contract_rate_and_mask(self):
        kind, audit, control = settings(self.guard)
        self.assertEqual((kind, audit["measurementRole"], audit["llmOperationIds"]), ("http", "facade", []))
        self.assertEqual(control["operationConstraints"]["responses-create"], {
            "kind": "statelessResponses", "bodyFormat": "json", "maxRequestBytes": 32 * 1024 * 1024,
        })
        self.assertEqual(control["inputContracts"], {"responses-create": {}})
        self.assertEqual(control["piiMaskingOperations"], {"responses-create": "responses"})
        fragments = [part.get("fragment-id") for part in self.guard.find("inbound").iter("include-fragment")]
        required = ("core-entra-user-profile", "core-api-operation-constraint", "core-api-input-validation",
                    "core-model-limits", "core-api-target-validation", "core-audit-body-model",
                    "core-audit-context", "core-rate-limit", "core-pii-masking", "core-gateway-telemetry")
        indices = [fragments.index(part) for part in required]
        self.assertEqual(indices, sorted(indices))
        self.assertEqual(fragments.count("core-rate-limit"), 1)
        statuses = [node.get("value") for node in self.guard.findall('.//set-variable[@name="gatewayAuditStatus"]')]
        check, = [value for value in statuses if "gatewayPiiMaskStatus" in value]
        self.assertIn("status == 204", check)
        self.assertIn("status != 200", check)
        self.assertIn("ExpirationTime", check)
        success, = [node for node in self.guard.iter("return-response") if node.find("set-body") is not None]
        self.assertEqual(success.find("set-status").get("code"), "200")
        self.assertEqual(success.findtext('set-header[@name="X-Core-Responses-Checked"]/value'), "1")
        self.assertIn("context.RequestId", success.findtext('set-header[@name="apim-request-id"]/value'))
        self.assertIn("guardCheckedBody", success.findtext("set-body"))

    def test_handshake_keeps_user_credentials_out_of_foundry(self):
        kind, audit, _ = settings(self.handshake)
        self.assertEqual((kind, audit["measurementRole"]), ("websocket", "execution"))
        inbound = self.handshake.find("inbound")
        managed = inbound.find("authentication-managed-identity")
        inference = REPOSITORY / "apps/api-gateway/apis/openai-inference-v1.json"
        self.assertEqual(managed.get("resource"), json.loads(inference.read_text(encoding="utf-8"))["backendAudience"])
        for key in ("Authorization", "Cookie", "api-key", "X-Core-L7-Ingress", "X-Core-Responses-Relay"):
            delete = inbound.find(f'set-header[@name="{key}"][@exists-action="delete"]')
            self.assertLess(list(inbound).index(delete), list(inbound).index(managed))
        self.assertIsNone(inbound.find('.//include-fragment[@fragment-id="core-rate-limit"]'))
        self.assertIsNotNone(self.handshake.find("backend/forward-request"))
