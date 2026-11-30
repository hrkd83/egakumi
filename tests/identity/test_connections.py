"""APIM Credential Managerの配備定義をローカルで検証する。

Bicepのコンパイル結果からprovider・connection・Access policyの結び付きを調べる。資源の作成と本人による同意を同じ完了条件にしない。
"""

from tests.support.bicep_helpers import compile_bicep

import unittest
from tests import REPOSITORY
from deployment.helpers.credential_provider_federation import CONNECTION_GRANT, PROVIDER_API


CORE = REPOSITORY


class ConnectionDeploymentTests(unittest.TestCase):
    """APIM Credential Managerの配備定義をローカルで検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('apps/api-gateway/deploy/credential-manager.bicep')
        resources = cls.template["resources"]
        cls.resources = list(resources.values()) if isinstance(resources, dict) else resources

    def resource(self, suffix):
        matches = [r for r in self.resources if r["type"] == "Microsoft.ApiManagement/service/" + suffix]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_only_connection_resources_are_created(self):
        created = {r["type"] for r in self.resources if not r.get("existing")}
        self.assertEqual(created, {
            "Microsoft.ApiManagement/service/authorizationProviders/authorizations",
            "Microsoft.ApiManagement/service/authorizationProviders/authorizations/accessPolicies",
        })

    def test_personal_connections_cannot_be_replaced_by_client_credentials(self):
        connection = self.resource("authorizationProviders/authorizations")
        self.assertEqual(connection["apiVersion"], PROVIDER_API)
        self.assertEqual(connection["properties"], {
            "authorizationType": "OAuth2", "oauth2grantType": CONNECTION_GRANT,
        })

    def test_only_apim_system_identity_gets_credential_access(self):
        access = self.resource("authorizationProviders/authorizations/accessPolicies")
        self.assertEqual(access["apiVersion"], "2024-05-01")
        self.assertEqual(access["properties"], {
            "objectId": "[parameters('apimPrincipalId')]", "tenantId": "[parameters('tenantId')]",
        })
        self.assertIn("parameters('apimPrincipalId')", access["name"])
        self.assertIn("dependsOn", access)
        self.assertNotIn("appIds", access["properties"])


if __name__ == "__main__":
    unittest.main()
