"""Credential Broker のアプリ登録とマネージド ID の対応を検証する。"""
import copy
import json
import unittest
from unittest import mock
from uuid import UUID

from deployment.helpers import configuration, credential_login, credential_oidc_identity, credential_pools
from tests.support.configuration_fixtures import connection_fixture


class CredentialIdentityTests(unittest.TestCase):
    def setUp(self):
        self.raw = connection_fixture()
        self.config = configuration.normalize_configuration(self.raw)
        self.login = self.config["gateway"]["authentication"]["credentialLogin"]
        self.login_client = self.login["identity"]["clientId"]
        name = f"id-{self.config['resourceStem']}-credential-oidc"
        self.identity = {
            "id": f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/{self.config['resourceGroupNames']['id']}"
                  f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/{name}",
            "name": name,
            "clientId": str(UUID(int=204, version=4)),
            "principalId": str(UUID(int=205, version=4)),
        }
        self.state = {
            **{key: self.config[key] for key in ("subscriptionId", "tenantId", "resourceStem")},
            "outputs": {"gatewayFoundation": {"credentialOidcIdentity": self.identity}},
        }

    def test_dedicated_app_preserves_the_cm_identity_endpoint_and_pool(self):
        provider = self.config["credentialProviders"][0]
        profile = credential_pools.logical_profiles(self.config)[provider["name"]]
        self.assertEqual(profile["clientId"], self.login_client)
        self.assertNotEqual(profile["clientId"], provider["clientId"])
        self.assertEqual(profile["tenantId"], self.config["tenantId"])
        for key in ("identityEndpoint", "identityIdProperty"):
            self.assertEqual(profile[key], provider[key])
        self.assertEqual(profile["pools"], [{"name": provider["name"], "capacity": 8000}])

    def test_multiple_cm_apps_use_the_common_oidc_app(self):
        other = {**self.raw["credentialProviders"][0], "name": "second-oauth",
                 "clientId": str(UUID(int=203, version=4))}
        self.raw["credentialProviders"].append(other)
        self.raw["gateway"]["authentication"]["credentialLogin"]["providerNames"].append(other["name"])
        config = configuration.normalize_configuration(self.raw)
        self.assertEqual({p["clientId"] for p in credential_pools.logical_profiles(config).values()}, {self.login_client})
        self.assertEqual({p["clientId"] for p in credential_pools.physical_providers(config)},
                         {p["clientId"] for p in self.raw["credentialProviders"]})

    def test_cm_and_broker_require_distinct_app_registrations(self):
        self.raw["gateway"]["authentication"]["credentialLogin"]["identity"]["clientId"] = (
            self.raw["credentialProviders"][0]["clientId"])
        with self.assertRaisesRegex(configuration.ConfigurationError, "distinct client ID"):
            configuration.normalize_configuration(self.raw)

    def test_invalid_oidc_registration_is_rejected(self):
        for value in (None, [], {}, {"clientId": "<SYNTHETIC_INVALID_CLIENT_ID>"}, {"clientId": str(UUID(int=0))},
                      {"tenantId": str(UUID(int=206, version=4)), "clientId": self.login_client}):
            with self.subTest(value=value), self.assertRaises(configuration.ConfigurationError):
                self.raw["gateway"]["authentication"]["credentialLogin"]["identity"] = value
                configuration.normalize_configuration(self.raw)

    def test_apim_policy_publishes_the_connection_behavior(self):
        before = copy.deepcopy(self.config)
        login = credential_login.settings(self.config)
        self.assertEqual(login["providerNames"], self.login["providerNames"])
        self.assertNotIn(self.login_client, json.dumps(login))
        self.assertEqual(self.config, before)

    def test_foundation_state_binds_the_exact_dedicated_identity(self):
        expected = {**self.identity, "tenantId": self.config["tenantId"]}
        self.assertEqual(credential_oidc_identity.deployment_settings(self.config, self.state), expected)
        self.assertEqual(credential_oidc_identity.runtime_environment(expected),
                         {"BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID": self.identity["clientId"]})
        for changed in ({"id": self.identity["id"] + "-other"}, {"name": "other"},
                        {"clientId": self.login_client}, {"principalId": str(UUID(int=0))}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "dedicated Credential"):
                self.state["outputs"]["gatewayFoundation"]["credentialOidcIdentity"] = {**self.identity, **changed}
                credential_oidc_identity.deployment_settings(self.config, self.state)

    def test_live_identity_must_match_the_foundation_client_principal_and_tenant(self):
        expected = credential_oidc_identity.deployment_settings(self.config, self.state)
        transport = mock.Mock()
        properties = {key: expected[key] for key in ("clientId", "principalId", "tenantId")}
        live = {"id": expected["id"], "properties": properties}
        transport.request.return_value = {"statusCode": 200, "body": live}
        credential_oidc_identity.verify_identity(expected, transport)
        self.assertEqual(transport.request.call_args.args, ("GET", expected["id"] + "?api-version=2023-01-31", None))
        for key in properties:
            response = {**live, "properties": {**properties, key: str(UUID(int=999, version=4))}}
            transport.request.return_value = {"statusCode": 200, "body": response}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "identity has changed"):
                credential_oidc_identity.verify_identity(expected, transport)


if __name__ == "__main__":
    unittest.main()
