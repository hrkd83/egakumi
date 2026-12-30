"""コンパイル済み APIM の実際の経路と本文検査の切替を照合する。"""

import unittest
import xml.etree.ElementTree as ET

from tests.gateway.publication.test_api_protocols import bound_coverage
from tests.support.arm_helpers import compiled_policy_value
from tests.support.bicep_helpers import compile_bicep


def assert_fixed_image_route(case, policy, target, *, generation):
    """画像生成は親 API で中継を選んでいない場合だけ固定 URI を使う。"""
    inbound = policy.find("inbound")
    if generation:
        case.assertEqual([node.tag for node in inbound], ["base", "choose"])
        case.assertEqual([node.tag for node in inbound[1]], ["when"])
        branch = inbound[1][0]
        case.assertEqual(branch.attrib, {"condition": '@(!context.Variables.ContainsKey("gatewayPiiRelaySelected"))'})
        case.assertEqual([node.tag for node in branch], ["rewrite-uri"])
        route = branch[0]
    else:
        case.assertEqual([node.tag for node in inbound], ["base", "rewrite-uri"])
        route = inbound[1]
    case.assertEqual(policy.findall(".//rewrite-uri"), [route])
    case.assertEqual(route.attrib, {"template": target, "copy-unmatched-params": "false"})


class PiiRelayPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep("apps/api-gateway/api-publication.bicep")
        cls.apis = [api for api in bound_coverage()["apiDefinitions"]
                    if any("piiMasking" in op for op in api.get("operations", []))]

    def test_enabled_and_legacy_routes(self):
        selected = set()
        for definition in self.apis:
            api = definition | {"backendUrl": "https://models.example.invalid"}
            params = {"apiDefinitions": [api]}
            legacy = ET.fromstring(compiled_policy_value(self.template, params))
            self.assertIsNotNone(legacy.find("./inbound/include-fragment[@fragment-id='core-pii-masking']"))
            self.assertIsNone(legacy.find(".//set-variable[@name='gatewayPiiRelaySelected']"))
            self.assertIsNone(legacy.find(".//set-backend-service[@backend-id='core-pii-relay']"))
            enabled = params | {"piiRelayHost": "relay.example.invalid"}
            rendered = compiled_policy_value(self.template, enabled)
            policy = ET.fromstring(rendered)
            self.assertNotIn("__PII_", rendered)
            self.assertIsNone(policy.find(".//include-fragment[@fragment-id='core-pii-masking']"))
            control = policy.find("./inbound/set-variable[@name='gatewayPiiMaskStatus']")
            self.assertIn("values.Length != 1", control.get("value"))
            inbound = list(policy.find("inbound"))
            decision = policy.find("./inbound/choose[@id='core-pii-masking-result']")
            routing = policy.find("./inbound/choose/when/set-backend-service[@backend-id='core-pii-relay']/../..")
            self.assertLess(inbound.index(policy.find("./inbound/base")), inbound.index(control))
            self.assertLess(inbound.index(control), inbound.index(decision))
            self.assertLess(inbound.index(decision), inbound.index(routing))
            self.assertEqual([node.tag for node in routing], ["when", "otherwise"])
            branch = routing[0]
            self.assertIn('controls["piiMaskingOperations"]?[context.Operation.Id] != null', branch.get("condition"))
            self.assertEqual([node.tag for node in branch[:3]], ["set-backend-service", "rewrite-uri", "set-variable"])
            self.assertEqual(branch[0].attrib, {"backend-id": "core-pii-relay"})
            self.assertEqual(policy.findall(".//rewrite-uri"), [branch[1]])
            self.assertEqual(branch[1].attrib, {
                "template": '@("/internal/pii/" + context.Operation.Id)', "copy-unmatched-params": "false"})
            self.assertEqual(policy.findall(".//set-variable[@name='gatewayPiiRelaySelected']"), [branch[2]])
            self.assertEqual(branch[2].attrib, {"name": "gatewayPiiRelaySelected", "value": "@(true)"})
            headers = {h.get("name"): h for h in branch.findall("set-header")}
            for name in ("X-Core-Pii-Key", "X-Core-Pii-Caller", "X-Core-Pii-Mask", "X-Core-Pii-Expires"):
                self.assertEqual(headers[name].get("exists-action"), "override")
            self.assertIn("gatewayDecision", headers["X-Core-Pii-Caller"].findtext("value"))
            self.assertIn("gatewayValidatedToken", headers["X-Core-Pii-Expires"].findtext("value"))
            self.assertIn("gatewayPiiMaskStatus", headers["X-Core-Pii-Mask"].findtext("value"))
            self.assertEqual(headers["X-Core-Pii-Key"].findtext("value"), "{{core-pii-ingress-key}}")
            self.assertIsNone(policy.find("./inbound/authentication-managed-identity"))
            self.assertIsNone(branch.find("authentication-managed-identity"))
            self.assertIsNotNone(policy.find("./inbound/choose/otherwise/authentication-managed-identity"))
            for i, op in enumerate(api["operations"]):
                # 事前配備と有効化後の操作は同じ。どちらの親 API と組み合わせてもよい。
                xml = compiled_policy_value(self.template, params, index=i, resource_name="operationPolicies")
                self.assertEqual(xml, compiled_policy_value(
                    self.template, enabled, index=i, resource_name="operationPolicies"), op["name"])
                operation = ET.fromstring(xml)
                self.assertIsNone(operation.find(".//set-backend-service"))
                self.assertNotIn("/internal/pii/", xml)
                if "piiMasking" in op:
                    selected.add(op["name"])
                if op["name"] in ("chat-completions", "responses-create"):
                    self.assertEqual([node.tag for node in operation.find("inbound")], ["base"])
                elif "backendUrlTemplate" in op and "{" not in op["backendUrlTemplate"]:
                    assert_fixed_image_route(self, operation, op["backendUrlTemplate"], generation="piiMasking" in op)
        self.assertEqual(selected, {"chat-completions", "responses-create", "image-generate",
                                    "flux2-flex-generate", "flux2-pro-generate"})
