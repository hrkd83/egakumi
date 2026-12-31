"""App GatewayのHTTPS転送、APIMの入口設定とNSGを合成入力で検証する。"""
import copy
import unittest

from tests.support.arm_helpers import DiscoveryExpression
from tests.support.bicep_helpers import compile_bicep, template_resources
from tests.network.test_parameter_ip_ownership import NetworkArmExpression
from tests.waf.test_ssml_waf import GatewayExpression


class GatewayHttpsInfrastructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {
            "main": compile_bicep("infra/main.bicep"),
            "gateway": compile_bicep("infra/modules/ingress/application-gateway.bicep"),
            "network": compile_bicep("infra/modules/network/network-bindings.bicep"),
            "coreNetwork": compile_bicep("infra/modules/network/network.bicep"),
            "services": compile_bicep("infra/modules/services/services.bicep"),
            "auditIndex": compile_bicep("infra/modules/audit/index-job.bicep"),
            "auditWorkloads": compile_bicep("infra/modules/audit/workloads.bicep"),
        }

    def main_value(self, value, config):
        return DiscoveryExpression("[true()]", self.templates["main"]["variables"]).resolve(value, {"configuration": config})

    def defaults(self, module):
        return {key: copy.deepcopy(value.get("defaultValue", "fixture"))
                for key, value in self.templates[module]["parameters"].items()}

    def resources(self, module):
        resources = self.templates[module]["resources"]
        return list(resources.values()) if isinstance(resources, dict) else resources

    def gateway_properties(self, **changes):
        template = self.templates["gateway"]
        parameters = self.defaults("gateway")
        parameters.update(resourceStem="test-fixture", wafPolicyIdentifier="abc123", location="japaneast",
                          publicHostName="api.example.com", portalHostName="portal.example.com",
                          apimPrivateIp="192.0.2.11", portalBackendIp="192.0.2.12", auditBackendIp="192.0.2.13",
                          apimHostName="apim.example.com", portalBackendHost="backend.example.com",
                          auditBackendHost="relay.example.com",
                          firewallRootCaData="SYNTHETIC_PUBLIC_ROOT_CA",
                          l7IngressSecret="SYNTHETIC_PRIVATE_INPUT")
        parameters.update(changes)
        gateway = next(item for item in self.resources("gateway") if item["type"] == "Microsoft.Network/applicationGateways")
        return GatewayExpression("[true()]", template["variables"]).resolve(gateway["properties"], parameters)

    def test_application_gateway_has_https_l7_backends(self):
        properties = self.gateway_properties()
        self.assertEqual({item["properties"]["port"] for item in properties["frontendPorts"]}, {80, 443})
        self.assertTrue(all(item["properties"]["protocol"] in ("Http", "Https") for item in properties["httpListeners"]))
        for collection in ("listeners", "backendSettingsCollection", "routingRules"):
            self.assertEqual(properties[collection], [])
        self.assertIs(properties["enableHttp2"], True)
        backends = {item["name"]: item["properties"] for item in properties["backendHttpSettingsCollection"]}
        for name, host in (("behttp-apim", "relay.example.com"), ("behttp-portal", "backend.example.com")):
            self.assertEqual((backends[name]["protocol"], backends[name]["port"]), ("Https", 443))
            self.assertEqual(backends[name]["hostName"], host)
            root, = backends[name]["trustedRootCertificates"]
            self.assertTrue(root["id"].endswith("/trustedRootCertificates/firewall-inspection-root"))

        pools = {item["name"]: item["properties"]["backendAddresses"] for item in properties["backendAddressPools"]}
        self.assertEqual(pools["bepool-apim"], [{"ipAddress": "192.0.2.13"}])
        probes = {item["name"]: item["properties"] for item in properties["probes"]}
        self.assertEqual(probes["probe-apim"]["host"], "relay.example.com")
        self.assertEqual(probes["probe-apim"]["path"], "/__egakumi_audit_health")
        self.assertEqual(probes["probe-apim"]["match"], {"statusCodes": ["200"]})
        self.assertIs(properties["globalConfiguration"]["enableResponseBuffering"], False)

    def test_all_apim_gateway_routes_keep_trusted_rewrite_with_each_waf_mode(self):
        for changes in ({}, {"skuName": "Standard_v2"}):
            with self.subTest(changes=changes):
                properties = self.gateway_properties(**changes)
                rewrite, = properties["rewriteRuleSets"]
                header, = rewrite["properties"]["rewriteRules"][0]["actionSet"]["requestHeaderConfigurations"]
                self.assertEqual(header, {"headerName": "X-Core-L7-Ingress", "headerValue": "SYNTHETIC_PRIVATE_INPUT"})
                rule = next(item["properties"] for item in properties["requestRoutingRules"] if item["name"] == "rule-https-to-apim")
                if rule["ruleType"] == "Basic":
                    self.assertTrue(rule["rewriteRuleSet"]["id"].endswith("/trusted-l7-ingress"))
                else:
                    pathmap = next(item["properties"] for item in properties["urlPathMaps"] if item["name"] == "pathmap-protocols")
                    self.assertTrue(pathmap["defaultRewriteRuleSet"]["id"].endswith("/trusted-l7-ingress"))
                    for path in pathmap["pathRules"]:
                        self.assertEqual(path["properties"]["rewriteRuleSet"], pathmap["defaultRewriteRuleSet"])

    def test_nsg_bindings_allow_https_on_relay_and_private_audit_endpoints(self):
        template = self.templates["network"]
        parameters = self.defaults("network")
        parameters.update(config={}, subnetPrefixes={
                              "agw": "192.0.2.0/26", "apim": "198.51.100.0/26", "management": "203.0.113.0/26",
                              "pep": "192.0.2.128/26", "portal": "198.51.100.128/26", "broker": "203.0.113.128/26",
                              "relay": "203.0.113.192/26", "index": "198.51.100.192/27"},
                          foundryPrivateIps=["192.0.2.132"], keyVaultPrivateIps=["192.0.2.133"],
                          apimKeyVaultPrivateIps=["192.0.2.138"],
                          auditPlatformBlobPrivateIps=["192.0.2.134"], auditFoundryBlobPrivateIps=["192.0.2.135"],
                          maintenanceBlobPrivateIps=["192.0.2.139", "192.0.2.140"],
                          auditPrivateIp="203.0.113.196", eventHubPrivateIps=["192.0.2.136", "192.0.2.137"],
                          firewallPrivateIp="192.0.2.252",
                          managementPrivateIp="203.0.113.4", firewallPublicIpAddress="192.0.2.250", appGatewayPublicIpAddress="192.0.2.251", apimPrivateIp="198.51.100.4")
        resolver = NetworkArmExpression("[true()]", template)
        groups = resolver.resolve("[variables('rulesByNsg')]", parameters)
        maintenance = [(index, rule["properties"]) for index, rules in enumerate(groups) for rule in rules
                       if "192.0.2.139/32" in str(rule["properties"])]
        self.assertEqual([(index, rule["direction"]) for index, rule in maintenance], [(2, "Inbound"), (3, "Outbound")])
        for _, rule in maintenance:
            self.assertEqual(rule["sourceAddressPrefix"], "203.0.113.4/32")
            self.assertEqual(rule["destinationAddressPrefixes"], ["192.0.2.139/32", "192.0.2.140/32"])
            self.assertEqual((rule["protocol"], rule["destinationPortRange"], rule["access"]), ("Tcp", "443", "Allow"))
        for index, name, destination in (
            (0, "allow-relay-https-egress", "203.0.113.196/32"),
            (6, "allow-apim-https-egress", "198.51.100.4/32"),
            (7, "allow-audit-platform-blob-https-egress", "192.0.2.134/32"),
        ):
            rule = next(item["properties"] for item in groups[index] if item["name"] == name)
            self.assertEqual(rule["access"], "Allow")
            self.assertEqual(rule["destinationPortRange"], "443")
            self.assertEqual(rule["destinationAddressPrefix"], destination)
        index_blob, = [item["properties"] for item in groups[2]
                       if item["name"] == "allow-index-audit-platform-blob-https-ingress"]
        self.assertEqual(index_blob["sourceAddressPrefix"], "198.51.100.192/27")
        for index, name in ((6, "allow-event-hubs-https-egress"), (2, "allow-relay-event-hubs-https-ingress")):
            rule = next(item["properties"] for item in groups[index] if item["name"] == name)
            self.assertEqual(rule["sourceAddressPrefix"], "203.0.113.192/26")
            self.assertEqual(rule["destinationAddressPrefixes"], ["192.0.2.136/32", "192.0.2.137/32"])
            self.assertEqual(rule["destinationPortRange"], "443")
        route = next(item for item in self.resources("network") if item["type"] == "Microsoft.Network/routeTables/routes")
        self.assertEqual(resolver.resolve(route["properties"], parameters),
                         {"addressPrefix": "203.0.113.196/32", "nextHopType": "VirtualAppliance",
                          "nextHopIpAddress": "192.0.2.252"})

    def test_apim_server_http2_is_string_false_and_l7_is_always_enabled(self):
        template = self.templates["services"]
        apim = next(item for item in self.resources("services") if item["type"] == "Microsoft.ApiManagement/service")
        parameters = self.defaults("services")
        parameters.update(names={"apim": "apim-test-fixture"},
                          existingApimCustomProperties={"apim-test-fixture": {
                              "KeepSetting": "true", "Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2": "true"}})
        custom = GatewayExpression("[true()]", template.get("variables", {})).resolve(apim["properties"]["customProperties"], parameters)
        self.assertEqual(custom["Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2"], "false")
        self.assertEqual(custom["KeepSetting"], "true")
        config = {"gateway": {"publicHostName": "api.example.com"}, "apiDefinitions": []}
        self.assertIs(self.main_value(self.templates["main"]["variables"]["useIngressSecrets"], config), True)

    def test_relay_and_index_job_use_separate_internal_aca_environments(self):
        cases = (
            ("payload-environment", "svc", "relay", "audit-aca", "auditWorkloads",
             "Microsoft.App/containerApps", "environmentId", "tags"),
            ("payload-index-environment", "monitor", "index", "audit-index-aca", "auditIndex",
             "Microsoft.App/jobs", "indexEnvironmentId", "indexTags"),
        )
        for name, group, subnet, diagnostic_key, workload, kind, reference, tags in cases:
            with self.subTest(module=name):
                module, = [r for r in self.resources("main") if f"-{name}'" in r.get("name", "")]
                self.assertIn(f"rg-{{0}}-{group}", module["resourceGroup"])
                parameters = module["properties"]["parameters"]
                self.assertEqual(parameters["tags"]["value"], f"[variables('moduleTags').{group}]")
                self.assertIn(f".outputs.subnetIds.value.{subnet}", parameters["subnetId"]["value"])
                self.assertIn(diagnostic_key, parameters["diagnosticSettingProperties"]["value"])
                resources = list(template_resources(module["properties"]["template"]))
                env, = [item for item in resources if item["type"] == "Microsoft.App/managedEnvironments"]
                self.assertEqual(env["properties"]["vnetConfiguration"],
                                 {"infrastructureSubnetId": "[parameters('subnetId')]", "internal": True})
                self.assertEqual(env["properties"]["publicNetworkAccess"], "Disabled")
                logs, = [item for item in resources if item["type"] == "Microsoft.Insights/diagnosticSettings"]
                self.assertEqual(logs["name"], "gateway-audit")
                self.assertIn(env["name"][1:-1], logs["scope"])
                self.assertEqual(logs["properties"], "[parameters('diagnosticSettingProperties')]")
                app, = [r for r in self.resources(workload)
                        if r["type"] in ("Microsoft.App/jobs", "Microsoft.App/containerApps")]
                self.assertEqual(app["type"], kind)
                self.assertEqual(app["properties"]["environmentId"], f"[parameters('plan').{reference}]")
                self.assertEqual(app["tags"], f"[parameters('plan').{tags}]")

    def test_both_apim_skus_use_a_static_standard_management_ip_and_keep_the_gateway_internal(self):
        template = self.templates["services"]
        network = self.templates["coreNetwork"]
        apim = next(item for item in self.resources("services") if item["type"] == "Microsoft.ApiManagement/service")
        service_name = "apim-test-fixture"
        network_parameters = {"apimServiceName": service_name, "location": "japaneast", "resourcePrefix": "test-fixture"}
        network_resolver = NetworkArmExpression("[true()]", network)
        ip_name = "pip-apim-test-fixture-management"
        management_ip = next(item for item in self.resources("coreNetwork")
                             if item["type"] == "Microsoft.Network/publicIPAddresses"
                             and network_resolver.resolve(item["name"], network_parameters) == ip_name)
        self.assertFalse(any(item["type"] == "Microsoft.Network/publicIPAddresses"
                             for item in self.resources("services")))
        self.assertNotIn("condition", management_ip)
        self.assertEqual(management_ip["sku"], {"name": "Standard", "tier": "Regional"})
        self.assertEqual(network_resolver.resolve(management_ip["properties"], network_parameters), {
            "publicIPAllocationMethod": "Static", "publicIPAddressVersion": "IPv4",
            "dnsSettings": {"domainNameLabel": service_name},
        })
        self.assertEqual(network_resolver.resolve(network["outputs"]["apimManagementPublicIpId"]["value"], network_parameters),
                         "/mock/Microsoft.Network/publicIPAddresses/" + ip_name)
        resolver = NetworkArmExpression("[true()]", template)
        gateway_resolver = GatewayExpression("[true()]", template.get("variables", {}))
        self.assertEqual(apim["properties"]["virtualNetworkType"], "Internal")
        subnet_id = "/synthetic/subnets/apim"
        network_ip_id = "/synthetic/resourceGroups/rg-test-fixture-nw/providers/Microsoft.Network/publicIPAddresses/" + ip_name
        existing_hostname = {"type": "Proxy", "hostName": "gateway.example.com"}
        for sku in ("Premium", "Developer"):
            parameters = {
                "names": {"apim": service_name}, "apimSkuName": sku,
                "location": "japaneast", "apimSubnetId": subnet_id,
                "apimManagementPublicIpId": network_ip_id,
                "existingApimHostnameConfigurations": {service_name: [existing_hostname]},
            }
            with self.subTest(sku=sku):
                self.assertEqual(resolver.resolve(apim["sku"]["name"], parameters), sku)
                self.assertEqual(resolver.resolve(apim["properties"]["virtualNetworkConfiguration"], parameters),
                                 {"subnetResourceId": subnet_id})
                self.assertEqual(network_resolver.resolve(management_ip["location"], network_parameters),
                                 resolver.resolve(apim["location"], parameters))
                ip_id = resolver.resolve(apim["properties"]["publicIpAddressId"], parameters)
                self.assertEqual(ip_id, network_ip_id)
                self.assertEqual(gateway_resolver.resolve(apim["properties"]["hostnameConfigurations"], parameters),
                                 [existing_hostname])

    def test_main_passes_the_network_management_ip_id_to_the_service_group(self):
        modules = {parameter: item for item in self.resources("main")
                   if item["type"] == "Microsoft.Resources/deployments"
                   for parameter in item["properties"].get("parameters", {})
                   if parameter in ("apimServiceName", "apimManagementPublicIpId")}
        network = modules["apimServiceName"]
        services = modules["apimManagementPublicIpId"]
        self.assertEqual(network["resourceGroup"], "[format('rg-{0}-nw', variables('stem'))]")
        self.assertEqual(services["resourceGroup"], "[format('rg-{0}-svc', variables('stem'))]")
        self.assertEqual(network["properties"]["parameters"]["apimServiceName"]["value"],
                         "[variables('serviceNames').apim]")
        source = services["properties"]["parameters"]["apimManagementPublicIpId"]["value"]
        self.assertIn(network["resourceGroup"][1:-1], source)
        self.assertIn(network["name"][1:-1], source)
        self.assertTrue(source.endswith(".outputs.apimManagementPublicIpId.value]"))

    def test_owner_tickets_still_follow_realtime_and_document_contracts(self):
        document = {"authorization": {"operationConstraints": {"status": {"kind": "documentAnalysisStatus"}}}}
        realtime = {"authorization": {"operationConstraints": {"create": {"kind": "realtimeCreate"}}}}
        for definitions, metadata, expected_realtime, expected_owner in (([], [], False, False), ([], [document], False, True), ([realtime], [], True, True)):
            config = {"gateway": {"publicHostName": "api.example.com"}, "apiDefinitions": definitions, "infrastructureApiDefinitions": metadata}
            variables = self.templates["main"]["variables"]
            with self.subTest(realtime=expected_realtime, owner=expected_owner):
                self.assertIs(self.main_value(variables["realtimeEnabled"], config), expected_realtime)
                self.assertIs(self.main_value(variables["ownerTicketEnabled"], config), expected_owner)
                self.assertIs(self.main_value(variables["useIngressSecrets"], config), True)


if __name__ == "__main__":
    unittest.main()
