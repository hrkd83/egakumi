"""切替時の閉域と認証の依存検証。外部通信を行わない。"""
from unittest import TestCase, mock
from uuid import UUID

from tests.network.test_fixed_nsg_validation import MemoryTransport, fixture_config
from deployment.helpers.foundry_accounts import ai_account_names
from deployment.helpers.key_vault_naming import apim_vault_name, application_vault_origin
from deployment.helpers.pii_foundation import receipt_account_name
from deployment.helpers.pii_platform import read_pii_environment, verify_pii_platform


class PiiPlatformTests(TestCase):
    def setUp(self):
        self.config = config = fixture_config()
        config["tenantId"] = str(UUID(int=1))
        config["resourceGroupNames"]["id"] = "rg-test-fixture-id"
        config["network"]["subnetPrefixes"]["pii"] = "203.0.113.64/26"
        self.transport = transport = MemoryTransport(config)
        svc = transport.groups["svc"] + "/providers/"
        runtime = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/rg-test-fixture-id"
                   "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-test-fixture-pii")
        transport.add(runtime, "Microsoft.ManagedIdentity/userAssignedIdentities", {
            "tenantId": config["tenantId"], "principalId": str(UUID(int=2)), "clientId": str(UUID(int=3))})
        self.runtime = transport.resources[runtime]
        self.runtime["tags"]["module"] = "id"
        domain = f"synthetic.{config['location']}.azurecontainerapps.io"
        api_vault = f"https://{apim_vault_name(config['resourceStem'])}.vault.azure.net"
        app_vault = application_vault_origin(config['resourceStem'])
        self.host = "ca-test-fixture-pii." + domain
        env_id = svc + "Microsoft.App/managedEnvironments/cae-test-fixture-pii"
        self.environment = transport.resources[env_id]
        self.environment["properties"]["defaultDomain"] = domain
        zone = transport.nw + "privateDnsZones/" + domain
        dns_link = zone + "/virtualNetworkLinks/link-test-fixture-pii"
        transport.add(dns_link, "Microsoft.Network/privateDnsZones/virtualNetworkLinks", {
            "registrationEnabled": False, "virtualNetwork": {"id": transport.vnet_id},
            "virtualNetworkLinkState": "Completed",
        }, location="global")
        transport.add(zone + "/A/*", "Microsoft.Network/privateDnsZones/A", {
            "aRecords": [{"ipv4Address": transport.bindings["ips"]["pii"]}]}, location="global")
        self.link = transport.resources[dns_link]
        self.record = transport.resources[zone + "/A/*"]
        names = ai_account_names(config["resourceStem"])
        self.endpoints = {
            "AZURE_CLIENT_ID": self.runtime["properties"]["clientId"],
            "PII_LANGUAGE_ENDPOINT": f"https://{names['foundryLanguage']}.cognitiveservices.azure.com",
            "PII_LANGUAGE_ORIGIN": f"https://{names['foundryLanguage']}.openai.azure.com",
            "PII_CREATIVE_ORIGIN": f"https://{names['foundryCreative']}.openai.azure.com",
            "PII_FLUX_ORIGIN": f"https://{names['foundryCreative']}.services.ai.azure.com",
            "PII_COSMOS_ENDPOINT": f"https://{receipt_account_name(config['resourceStem'])}.documents.azure.com:443/",
            "PII_COSMOS_DATABASE": "cosmos-test-fixture-masking",
            "PII_COSMOS_CONTAINER": "receipts",
        }
        app_id = svc + "Microsoft.App/containerApps/ca-test-fixture-pii"
        transport.add(app_id, "Microsoft.App/containerApps", {
            "environmentId": env_id, "runningStatus": "Running",
            "latestRevisionName": "ready", "latestReadyRevisionName": "ready",
            "template": {"containers": [{"name": "pii-relay", "env": [
                *({"name": name, "value": value} for name, value in self.endpoints.items()),
                {"name": "PII_INGRESS_KEY", "secretRef": "pii-ingress-key"},
                {"name": "PII_RECEIPT_KEY", "secretRef": "pii-receipt-key"},
            ]}]},
            "configuration": {
                "activeRevisionsMode": "Single",
                "identitySettings": [{"identity": runtime, "lifecycle": "Main"},
                                     {"identity": runtime + "-pull", "lifecycle": "None"}],
                "registries": [{"identity": runtime + "-pull"}],
                "ingress": {"external": True, "allowInsecure": False, "transport": "auto",
                            "fqdn": self.host, "targetPort": 8080,
                            "ipSecurityRestrictions": [{"action": "Allow",
                                "ipAddressRange": config["network"]["subnetPrefixes"]["apim"]}]},
                "secrets": [
                    {"name": "pii-ingress-key", "identity": runtime,
                     "keyVaultUrl": api_vault + "/secrets/core-pii-ingress-key"},
                    {"name": "pii-receipt-key", "identity": runtime,
                     "keyVaultUrl": app_vault + "/secrets/core-pii-receipt-key"},
                ],
            },
        })
        self.app = transport.resources[app_id]
        self.app["identity"] = {"type": "UserAssigned", "userAssignedIdentities": {runtime: {}, runtime + "-pull": {}}}
        for resource in (self.environment, self.app):
            resource["tags"]["module"] = "svc"

    def test_read_targets_before_first_deployment_and_before_switch(self):
        platform = read_pii_environment(self.config, self.transport)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(platform["backendHost"], self.host)
        self.assertEqual(platform["privateIp"], "203.0.113.68")
        self.assertEqual(verify_pii_platform(self.config, self.transport), platform)
        self.assertFalse(self.transport.mutations())
        self.assertFalse(any("/secrets/" in c["path"] for c in self.transport.calls))

    def test_switch_requires_the_selected_internal_environment_and_ready_app(self):
        env, app = self.environment["properties"], self.app["properties"]
        ingress = app["configuration"]["ingress"]
        for target, change in (
                (self.environment["tags"], {"module": "nw"}),
                (env, {"publicNetworkAccess": "Enabled"}), (env, {"staticIp": "192.0.2.8"}),
                (env, {"staticIp": "203.0.113.65"}), (env, {"staticIp": "203.0.113.127"}),
                (env, {"defaultDomain": "example.invalid"}), (env["vnetConfiguration"], {"internal": False}),
                (env["vnetConfiguration"], {"infrastructureSubnetId": self.transport.subnets["broker"]}),
                (app, {"managedEnvironmentId": "other"}), (app, {"latestRevisionName": "pending"}),
                (app["configuration"], {"activeRevisionsMode": "Multiple"}),
                (app, {"runningStatus": "Stopped"}), (ingress, {"fqdn": "other.example.invalid"}),
                (ingress, {"allowInsecure": True}), (ingress, {"ipSecurityRestrictions": []}),
                (ingress["ipSecurityRestrictions"][0], {"ipAddressRange": "192.0.2.0/24"})):
            with self.subTest(change=change), mock.patch.dict(target, change), self.assertRaises(ValueError):
                verify_pii_platform(self.config, self.transport)

    def test_switch_checks_both_vault_references_and_runtime_identity(self):
        settings = self.app["properties"]["configuration"]
        ingress, receipt = settings["secrets"]
        for target, change in (
                (self.app["identity"], {"userAssignedIdentities": {ingress["identity"]: {}}}),
                (settings, {"secrets": [receipt, receipt]}),
                (ingress, {"keyVaultUrl": receipt["keyVaultUrl"]}),
                (receipt, {"keyVaultUrl": "https://other.example.invalid/secrets/core-pii-receipt-key"}),
                (receipt, {"identity": receipt["identity"] + "-pull"})):
            with self.subTest(change=change), mock.patch.dict(target, change), self.assertRaises(ValueError):
                verify_pii_platform(self.config, self.transport)
        self.assertFalse(self.transport.mutations())

    def test_switch_checks_the_linked_vnet_and_internal_address(self):
        wrong = {"ipv4Address": "192.0.2.8"}
        for resource, change in (
                (self.link, {"virtualNetwork": {"id": self.transport.vnet_id + "-other"}}),
                (self.link, {"virtualNetworkLinkState": "InProgress"}),
                (self.record, {"aRecords": [wrong]}),
                (self.record, {"aRecords": [*self.record["properties"]["aRecords"], wrong]})):
            with (self.subTest(change=change), mock.patch.dict(resource["properties"], change),
                  self.assertRaisesRegex(ValueError, "private DNS")):
                verify_pii_platform(self.config, self.transport)

    def test_ready_app_requires_its_live_runtime_identity_and_separate_pull_identity(self):
        props = self.app["properties"]
        settings = props["configuration"]
        runtime, pull = settings["identitySettings"]
        container, = props["template"]["containers"]
        client, = [item for item in container["env"] if item["name"] == "AZURE_CLIENT_ID"]
        for target, change in (
                (self.app["identity"], {"type": "SystemAssigned, UserAssigned"}),
                (runtime, {"lifecycle": "None"}), (pull, {"lifecycle": "Main"}),
                (settings["registries"][0], {"identity": runtime["identity"]}),
                (self.runtime["properties"], {"clientId": str(UUID(int=4))}),
                (client, {"value": str(UUID(int=5))}), (client, {"secretRef": "pii-ingress-key"})):
            with self.subTest(fields=list(change)), mock.patch.dict(target, change), self.assertRaises(ValueError):
                verify_pii_platform(self.config, self.transport)
        self.assertFalse(self.transport.mutations())

    def test_switch_rejects_other_accounts_and_misbound_secrets(self):
        container, = self.app["properties"]["template"]["containers"]
        for item in container["env"]:
            change = {"value": "https://other.example.invalid"} if "value" in item else {"secretRef": "unrelated"}
            with self.subTest(name=item["name"]), mock.patch.dict(item, change), self.assertRaisesRegex(ValueError, "bindings"):
                verify_pii_platform(self.config, self.transport)
        for env in ([], [*container["env"], container["env"][0]]):
            with mock.patch.dict(container, {"env": env}), self.assertRaisesRegex(ValueError, "bindings"):
                verify_pii_platform(self.config, self.transport)
