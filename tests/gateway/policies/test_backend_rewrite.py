"""公開APIのURLを、承認済みの下流URLへ書き換える条件を検証する。

Bicepをローカルでコンパイルし、公開要求の任意queryや資格情報を下流URLへ混入させない構造を調べる。実AzureのAPIは呼ばない。
"""

import json
import unittest
import xml.etree.ElementTree as ET

from tests.gateway.policies.test_pii_relay import assert_fixed_image_route
from tests.support.arm_helpers import PolicyExpression, compiled_policy_value
from tests.support.bicep_helpers import compile_bicep
from tests import REPOSITORY


CORE = REPOSITORY


class BackendRewriteDeploymentTests(unittest.TestCase):
    """公開APIのURLを、承認済みの下流URLへ書き換える条件を検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('apps/api-gateway/api-publication.bicep')

    def test_path_model_string_literal_preserves_escaping_and_empty_input(self):
        reader = PolicyExpression("[__bicep.csharpStringLiteral(parameters('text'))]", self.template['variables'],
                                  functions=self.template['functions'])
        for text in ('', '"', 'a\\b', 'first\nsecond', '[]', '経路'):
            with self.subTest(text=text):
                self.assertEqual(json.loads(reader.evaluate({'text': text})), text)

    def test_compiled_operation_policy_keeps_auth_and_fixed_query_contract(self):
        definition = CORE / 'apps/api-gateway/apis/blackforest-images-v1.json'
        api = json.loads(definition.read_text(encoding='utf-8'))
        api.update(apiType='http', backendUrl='https://backend.example.invalid')
        for index, operation in enumerate(api['operations']):
            with self.subTest(operation=operation['name']):
                xml = compiled_policy_value(self.template, {'apiDefinitions': [api]}, index=index, resource_name='operationPolicies')
                policy = ET.fromstring(xml)
                assert_fixed_image_route(self, policy, operation['backendUrlTemplate'],
                                         generation=operation['name'].endswith('-generate'))
                for section in ('outbound', 'backend', 'on-error'):
                    self.assertEqual([node.tag for node in policy.find(section)], ['base'])

    def test_compiled_operation_policy_escapes_attributes_and_preserves_special_branches(self):
        resources = self.template["resources"]
        resources = list(resources.values()) if isinstance(resources, dict) else resources
        operation_policy = next(resource for resource in resources
            if resource["type"] == "Microsoft.ApiManagement/service/apis/operations/policies"
            and resource.get("copy", {}).get("name") == "operationPolicies")
        self.assertIn('__bicep.operationPolicyValue(', operation_policy["properties"]["value"])
        functions = next(item for item in self.template["functions"] if item["namespace"] == "__bicep")
        expression = functions["members"]["operationPolicyValue"]["output"]["value"]
        for kind in ("pii", "realtimeCreate", "realtimeHangup"):
            self.assertIn(".constraint.kind, '" + kind + "'", expression)
        self.assertIn("__bicep.xmlText(parameters('entry').operation.backendUrlTemplate)", expression)
        escaping = functions["members"]["xmlText"]["output"]["value"]
        for pair in ("'&', '&amp;'", "'\"', '&quot;'", "'<', '&lt;'", "'>', '&gt;'"):
            self.assertIn(pair, escaping)


if __name__ == "__main__":
    unittest.main()
