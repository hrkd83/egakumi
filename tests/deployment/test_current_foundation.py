"""通常配備の依存確認は合成 ARM の現在値を利用し、過去の出力を要求しない。"""
import unittest
from ipaddress import ip_network
from uuid import uuid5, NAMESPACE_URL

from deployment import deploy_gateway, deploy_portal
from deployment.arm_response import DeploymentError
from deployment.helpers.current_foundation import application_state
from deployment.helpers.log_privacy import foundry_audit_collectors, audit_storage_account_name
from deployment.helpers.subnet_names import subnet_resource_id
from tests.deployment.test_deploy_gateway import fixture


class CurrentFoundationTests(unittest.TestCase):
    def setUp(self):
        self.config, example = fixture()
        self.domain = example["outputs"]["gatewayFoundation"]["brokerEnvironmentDomain"]
        self.config["network"]["subnetPrefixes"]["relay"] = "192.0.2.0/24"
        self.responses = {}
        self.calls = []
        self.regions = {item["name"]: item["location"] for item in foundry_audit_collectors(self.config)}
        document_region = self.config["documentIntelligenceLocation"]
        self.regions[audit_storage_account_name(self.config["resourceStem"], "collectDocumentIntelligence",
                                                document_region=document_region)] = document_region

    def request(self, method, path):
        self.assertEqual(method, "GET")
        self.calls.append(path)
        rid = path.split("?")[0]
        name = rid.rsplit("/", 1)[-1]
        if name in self.responses:
            return self.responses[name]
        config = self.config
        kind = rid.split("/providers/")[1].rsplit("/", 1)[0]
        if "/secrets/" in rid:
            kind = "Microsoft.KeyVault/vaults/secrets"
        group = next(key for key, value in config["resourceGroupNames"].items() if f"/{value}/" in rid)
        principal = str(uuid5(NAMESPACE_URL, "synthetic-principal/" + name))
        props = {"provisioningState": "Succeeded", "tenantId": config["tenantId"],
                 "httpListeners": [{"name": "listener-https", "properties": {
                     "hostName": config["gateway"]["publicHostName"], "protocol": "Https"}}],
                 "principalId": principal, "clientId": str(uuid5(NAMESPACE_URL, "synthetic-client/" + name)),
                 "customerId": str(uuid5(NAMESPACE_URL, "synthetic-logs")), "ipAddress": "192.0.2.10",
                 "defaultDomain": self.domain, "staticIp": "192.0.2.22",
                 "storageProfile": {"osDisk": {"osType": "Windows"}}, "attributes": {"enabled": True},
                 "vnetConfiguration": {"internal": True, "infrastructureSubnetId": subnet_resource_id(config, "relay")}}
        if name == "cae-" + config["resourceStem"] + "-pii":
            props["vnetConfiguration"]["infrastructureSubnetId"] = subnet_resource_id(config, "pii")
            props.update(publicNetworkAccess="Disabled", defaultDomain=f"synthetic-pii.{config['location']}.azurecontainerapps.io",
                         staticIp=str(ip_network(config["network"]["subnetPrefixes"]["pii"])[4]))
        return {"statusCode": 200, "body": {"id": rid, "name": name, "type": kind, "properties": props,
                "location": self.regions.get(name, config["location"]),
                "identity": {"principalId": principal, "tenantId": config["tenantId"]},
                "tags": {"azd-product": config["productName"], "azd-env-name": config["environmentName"],
                         "module": group, "egakumi-ingress-generation": "synthetic"}}}

    def test_selected_gateway_and_portal_resolve_without_previous_outputs(self):
        config = self.config
        gateway = application_state(config, self, "gateway")
        self.assertEqual(gateway["outputs"]["piiPlatform"]["infrastructureSubnetId"], subnet_resource_id(config, "pii"))
        foundation = deploy_gateway.foundation_inputs(config, gateway)
        self.assertEqual(foundation["brokerEnvironmentDomain"], self.domain)
        self.assertEqual(deploy_gateway.gateway_audit_backend(config, gateway)[1], "192.0.2.22")
        config["portal"]["authentication"] = {"clientId": str(uuid5(NAMESPACE_URL, "synthetic-portal"))}
        portal = application_state(config, self, "portal")
        self.assertEqual(portal["outputs"]["portal"]["expectedEgressIp"], "192.0.2.10")
        deploy_portal.management_client_inventory(config, portal)
        self.assertTrue(all("/providers/Microsoft.Resources/deployments/" not in path for path in self.calls))

    def test_foreign_unavailable_or_changed_resources_stop_before_changes(self):
        cfg = self.config
        application_state(cfg, self, "gateway")
        for selector, patch in (("/applicationGateways/", {"tags": {}}),
                                ("/managedEnvironments/", {"id": "foreign"}),
                                ("/userAssignedIdentities/", {"properties": {"tenantId": str(uuid5(NAMESPACE_URL, "synthetic-tenant"))}}),
                                ("/secrets/", {"properties": {"attributes": {"enabled": False}}}),
                                ("/storageAccounts/", {"location": "another"}),
                                ("/workspaces/", None)):
            path = next(p for p in self.calls if selector in p)
            reply = self.request("GET", path)
            if patch is None:
                reply = {"statusCode": 403}
            else:
                reply["body"].update(patch)
            self.responses[path.split("?")[0].rsplit("/", 1)[1]] = reply
            with self.subTest(resource=selector), self.assertRaises((ValueError, DeploymentError)):
                application_state(cfg, self, "gateway")
            self.responses.clear()
