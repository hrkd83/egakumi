"""Exercise the dedicated Portal API auth identity for both authorization purposes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import UUID

from deployment.helpers.portal_api_auth import deployment_settings, ensure_initial_key


class ApiStorageKeyTests(unittest.TestCase):
    def setUp(self):
        subscriber = str(UUID(int=111, version=4))
        tenant = str(UUID(int=112, version=4))
        self.identity_scope = (
            "/subscriptions/" + subscriber + "/resourceGroups/rg-synthetic-test-id/"
            "providers/Microsoft.ManagedIdentity/userAssignedIdentities/"
        )
        self.identity = {
            "id": self.identity_scope + "id-synthetic-test-portal-api-auth",
            "clientId": str(UUID(int=114, version=4)),
        }
        self.outputs = {"apiAuthIdentity": self.identity}
        self.config = {
            "tenantId": tenant,
            "resourceStem": "synthetic-test",
            "portal": {
                "apiAuthentication": {"enabled": True, "previousKeyVersions": ["a" * 32]},
            },
            "gateway": {
                "authentication": {
                    "entra": {"audience": "synthetic-api", "requiredScope": "Gateway.Invoke"},
                },
            },
        }

    def test_bearer_trial_uses_the_dedicated_identity_when_enabled(self):
        self.assertEqual(
            deployment_settings(self.config, self.outputs, self.identity_scope),
            {
                "identity": self.identity,
                "scope": "api://synthetic-api/Gateway.Invoke",
                "previousKeyVersions": ["a" * 32],
            },
        )

        self.config["portal"]["apiAuthentication"]["enabled"] = False
        self.assertEqual(deployment_settings(self.config, self.outputs, self.identity_scope), {})

    def test_bearer_trial_rejects_mismatched_foundation_identity_and_gateway_scope(self):
        wrong_identity = {"apiAuthIdentity": {**self.identity, "id": self.identity["id"] + "-other"}}
        with self.assertRaisesRegex(ValueError, "dedicated identity"):
            deployment_settings(self.config, wrong_identity, self.identity_scope)

        self.config["gateway"]["authentication"]["entra"]["requiredScope"] = "Other.Scope"
        with self.assertRaisesRegex(ValueError, "dedicated identity"):
            deployment_settings(self.config, self.outputs, self.identity_scope)

    def test_missing_explicit_storage_key_version_stops_before_any_creation(self):
        self.config.update({
            "subscriptionId": str(UUID(int=111, version=4)),
            "resourceGroupNames": {"svc": "rg-synthetic-test-svc"},
        })
        self.config["portal"]["apiAuthentication"]["keyVersion"] = "b" * 32
        transport = Mock()
        transport.request.return_value = {"statusCode": 404}
        save = Mock()
        with TemporaryDirectory() as directory:
            workspace = SimpleNamespace(checked=lambda path: path, state=Path(directory))
            with self.assertRaisesRegex(ValueError, "configured Portal API storage key version is missing"):
                ensure_initial_key(self.config, workspace, transport, save)
        self.assertEqual([call.args[0] for call in transport.request.call_args_list], ["GET"])
        save.assert_not_called()

    def test_key_creation_records_fixed_provenance_without_custom_tags(self):
        self.config.update({
            "subscriptionId": str(UUID(int=111, version=4)),
            "resourceGroupNames": {"svc": "rg-synthetic-test-svc"},
            "productName": "example", "environmentName": "test", "tags": {"custom-owner": "example"},
        })
        transport = Mock()
        transport.request.side_effect = [{"statusCode": 404}, {"statusCode": 400}]
        with TemporaryDirectory() as directory:
            workspace = SimpleNamespace(checked=lambda path: path, state=Path(directory))
            with self.assertRaisesRegex(ValueError, "creation did not complete"):
                ensure_initial_key(self.config, workspace, transport, Mock())
        tags = transport.request.call_args.kwargs["body"]["tags"]
        self.assertEqual(tags["egakumi-purpose"], "portal-api-auth")
        self.assertEqual({key: tags[key] for key in ("azd-product", "azd-env-name", "deployment", "module")},
                         {"azd-product": "example", "azd-env-name": "test", "deployment": "script", "module": "svc"})
        self.assertNotIn("custom-owner", tags)
