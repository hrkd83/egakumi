"""初期資材の固定値と、構築資源からの導出を実コンパイル結果で確認する。

合成入力だけを使うオフライン試験。Azureの受入・疎通は検証しない。
"""
import copy
import json
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep
from tests.waf.test_ssml_waf import GatewayExpression


class MaterialExpression(PolicyExpression):
    """資材の値を読むために必要なARM関数だけを追加する。"""

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] == "call":
            _, name, arguments = tree
            if name == "skip":
                text, count = [self.evaluate(parameters, index, item, bindings) for item in arguments]
                return text[count:]
            if name == "subscription":
                return {"subscriptionId": "<AZURE_SUBSCRIPTION_ID>"}
            if name == "extensionResourceId":
                return "/".join(self.evaluate(parameters, index, item, bindings) for item in arguments)
            if name == "fail":
                raise ValueError(self.evaluate(parameters, index, arguments[0], bindings))
            if name in {"shallowMerge", "toLower", "concat", "resourceId", "subscriptionResourceId"}:
                values = [self.evaluate(parameters, index, item, bindings) for item in arguments]
                if name == "shallowMerge":
                    return {key: value for item in values[0] for key, value in item.items()}
                if name == "toLower":
                    return values[0].lower()
                if name == "concat":
                    return ([item for group in values for item in group]
                            if isinstance(values[0], list) else "".join(values))
                return "/synthetic/" + "/".join(values)
        return super().evaluate(parameters, index, tree, bindings)


def resources(template):
    collection = template["resources"]
    return list(collection.values()) if isinstance(collection, dict) else collection


def expression(template):
    return MaterialExpression("[true()]", template.get("variables", {}),
                              functions=template.get("functions", []))


class FixedParameterMaterialsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {name: compile_bicep(path) for name, path in {
            "network": "infra/modules/network/network.bicep",
            "monitoring": "infra/modules/monitoring/monitoring.bicep",
            "gateway": "infra/modules/ingress/application-gateway.bicep",
            "bindings": "infra/modules/services/service-bindings.bicep",
            "main": "infra/main.bicep",
        }.items()}

    def test_firewall_uses_generated_idps_ranges_and_keeps_snat_ranges(self):
        template = self.templates["network"]
        policy, = [item for item in resources(template)
                   if item["type"] == "Microsoft.Network/firewallPolicies"]
        app_gateway = "192.0.2.0/24"
        spaces = ["10.0.0.0/8", app_gateway, "198.51.100.0/24"]
        generated = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "198.51.100.0/24"]
        parameters = {"firewallTlsInspection": {"managedIdentityResourceId": "/synthetic/uami",
                                               "intermediateCaName": "firewall-inspection-ca-a",
                                               "intermediateCaSecretId": "https://fixture.example.com/secrets/ca"},
                      "config": {"addressSpaces": spaces, "subnetPrefixes": {"agw": app_gateway},
                                 "firewall": {"sku": "Premium", "idpsPrivateRanges": ["0.0.0.0/0"]}}}
        with self.assertRaisesRegex(KeyError, "generatedIdpsPrivateRanges"):
            expression(template).resolve(policy["properties"], parameters)
        parameters["config"]["generatedIdpsPrivateRanges"] = generated
        actual = expression(template).resolve(policy["properties"], parameters)
        self.assertEqual(actual["snat"]["privateRanges"], ["IANAPrivateRanges", *spaces])
        self.assertEqual(actual["intrusionDetection"]["configuration"], {
            "privateRanges": generated,
            "bypassTrafficSettings": [],
        })
        self.assertEqual(actual["dnsSettings"], {"enableProxy": True, "servers": []})

    def test_premium_firewall_uses_reviewed_signatures_and_the_inspection_ca(self):
        template = self.templates["network"]
        policy, = [item for item in resources(template)
                   if item["type"] == "Microsoft.Network/firewallPolicies"]
        overrides = [{"id": "2030000", "mode": "Alert"}]
        ca = {"managedIdentityResourceId": "/synthetic/uami", "intermediateCaName": "firewall-inspection-ca-a",
              "intermediateCaSecretId": "https://fixture.example.com/secrets/ca"}
        parameters = {"firewallTlsInspection": ca, "config": {
            "generatedIdpsPrivateRanges": ["192.0.2.0/24"],
            "firewall": {"signatureOverrides": overrides},
        }}
        actual = expression(template).resolve(policy["properties"], parameters)
        self.assertEqual(actual["sku"]["tier"], "Premium")
        self.assertEqual(actual["intrusionDetection"]["mode"], "Deny")
        self.assertEqual(actual["intrusionDetection"]["configuration"]["signatureOverrides"], overrides)
        self.assertEqual(actual["transportSecurity"]["certificateAuthority"], {
            "name": ca["intermediateCaName"], "keyVaultSecretId": ca["intermediateCaSecretId"],
        })

    def test_firewall_policy_has_one_conditional_parent_and_stable_rule_children(self):
        network = self.templates["network"]
        deployed = network["resources"]
        (parent_symbol, parent), = [(symbol, resource) for symbol, resource in deployed.items()
                                    if resource["type"] == "Microsoft.Network/firewallPolicies"]
        self.assertFalse(parent.get("existing", False))
        reader = expression(network)
        for create in (True, False):
            with self.subTest(create_policy=create):
                parameters = {"resourcePrefix": "dev-example", "firewallTlsInspection": {"createPolicy": create}}
                name = reader.resolve(parent["name"], parameters)
                self.assertIs(reader.resolve(parent["condition"], parameters), create)
                self.assertEqual(reader.resolve(network["outputs"]["firewallPolicyName"]["value"], parameters), name)
                attached = deployed["firewall"]["properties"]["firewallPolicy"]["id"]
                self.assertEqual(reader.resolve(attached, parameters), f"/synthetic/Microsoft.Network/firewallPolicies/{name}")
                for symbol, suffix in (("platformRules", "platform"), ("egressRules", "egress"),
                                       ("auditPlatformRules", "relay-index")):
                    self.assertEqual(reader.resolve(deployed[symbol]["name"], parameters), f"{name}/rcg-{suffix}")
        self.assertIn(parent_symbol, deployed["platformRules"]["dependsOn"])
        self.assertIn("platformRules", deployed["egressRules"]["dependsOn"])
        self.assertIn("egressRules", deployed["auditPlatformRules"]["dependsOn"])
        self.assertIn("egressRules", deployed["firewall"]["dependsOn"])

    def test_audit_storage_accounts_fix_empty_public_ip_rules_and_keep_diagnostic_ingestion(self):
        template = self.templates["monitoring"]
        self.assertNotIn("auditAllowedIpAddresses", template["parameters"])
        account, = [item for item in resources(template)
                    if item["type"] == "Microsoft.Storage/storageAccounts"]
        parameters = {"resourceStem": "synthetic-test", "location": "japaneast", "foundryAuditCollectors": [],
                      "documentIntelligenceLocation": "eastus", "documentIntelligenceAuditStorageName": "stsynthetictestdabcde",
                      "auditStorageSku": "Standard_GRS"}
        reader = expression(template)
        self.assertEqual(reader.resolve(account["copy"]["count"], parameters), 2)
        for index in range(2):
            properties = reader.resolve(account["properties"], parameters, index)
            self.assertEqual(properties["networkAcls"], {
                "defaultAction": "Deny", "bypass": "AzureServices", "ipRules": [],
                "virtualNetworkRules": [],
            })
            self.assertEqual(properties["publicNetworkAccess"], "Enabled")
            self.assertTrue(properties["supportsHttpsTrafficOnly"])
            self.assertFalse(properties["allowBlobPublicAccess"])

    def test_waf_v2_attaches_owned_policy_and_standard_v2_has_no_policy(self):
        template = self.templates["gateway"]
        self.assertNotIn("existingWafPolicyId", template["parameters"])
        gateway, = [item for item in resources(template)
                    if item["type"] == "Microsoft.Network/applicationGateways"]
        policy = next(item for item in resources(template)
                      if item["name"] == "[format('wafpol-g-base-{0}', parameters('wafPolicyIdentifier'))]")
        defaults = {key: copy.deepcopy(value["defaultValue"])
                    for key, value in template["parameters"].items() if "defaultValue" in value}
        for sku in ("WAF_v2", "Standard_v2"):
            parameters = {**defaults, "skuName": sku, "wafPolicyIdentifier": "abc123",
                          "resourceStem": "synthetic-test", "apimPrivateIp": "192.0.2.68",
                          "apimHostName": "synthetic-apim.example.com", "publicHostName": "api.example.com",
                          "portalHostName": "portal.example.com", "portalBackendIp": "192.0.2.200",
                          "portalBackendHost": "synthetic-aca.example.com",
                          "subnetId": "/synthetic-subnet", "publicIpId": "/synthetic-public-ip",
                          "keyVaultCertificateSecretId": "https://synthetic-vault.example.com/secrets/tls",
                          "firewallRootCaData": "synthetic-public-der",
                          "certificateIdentityId": "/synthetic-certificate-mi"}
            reader = expression(template)
            with self.subTest(sku=sku):
                enabled = reader.resolve(policy["condition"], parameters)
                self.assertEqual(enabled, sku == "WAF_v2")
                self.assertEqual(reader.resolve(template["variables"]["createWafPolicy"], parameters), enabled)
                properties = GatewayExpression(gateway["properties"], template["variables"]).evaluate(parameters)
                if sku == "WAF_v2":
                    output = reader.resolve(template["outputs"]["applicationGateway"]["value"]["wafPolicyId"], parameters)
                    self.assertEqual(output, "/synthetic/Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies/wafpol-g-base-abc123")
                    self.assertTrue(properties["firewallPolicy"]["id"].endswith("/wafpol-g-base-abc123"))
                else:
                    self.assertEqual(reader.resolve(template["outputs"]["applicationGateway"]["value"]["wafPolicyId"], parameters), "")
                    self.assertNotIn("firewallPolicy", properties)

    def test_azure_roles_are_scoped_to_the_apim_broker_and_foundry_project_identities(self):
        template = self.templates["bindings"]
        grants = [item for item in resources(template)
                  if item["type"] == "Microsoft.Authorization/roleAssignments"]
        parameters = {"names": {"keyVault": "synthetic-kv", "foundryLanguage": "synthetic-ai"},
                      "principalIds": {"apim": "11111111-1111-4111-8111-111111111111",
                                       "project": "22222222-2222-4222-8222-222222222222",
                                       "piiBroker": "33333333-3333-4333-8333-333333333333"},
                      "speechEnabled": True, "grantApimFoundryModelsAccess": True}
        reader = expression(template)
        actual = [reader.resolve(item["properties"], parameters) for item in grants]
        expected = {
            parameters["principalIds"]["apim"]: {"4633458b-17de-408a-b874-0445c86b69e6",
                                                 "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd",
                                                 "7628b7b8-a8b2-4cdc-b46f-e9b35248918e",
                                                 "f2dc8367-1007-4938-bd23-fe263f013447",
                                                 "a97b65f3-24c7-4388-baec-2e87135dc908"},
            parameters["principalIds"]["project"]: {"53ca6127-db72-4b80-b1b0-d745d6d5456d"},
            parameters["principalIds"]["piiBroker"]: {"7628b7b8-a8b2-4cdc-b46f-e9b35248918e"},
        }
        roles = {}
        for item in actual:
            self.assertEqual(item["principalType"], "ServicePrincipal")
            roles.setdefault(item["principalId"], set()).add(item["roleDefinitionId"].split("/")[-1])
        self.assertEqual(roles, expected)

    def test_notification_targets_use_subscription_and_owning_resource_group(self):
        template = self.templates["main"]
        runtime, = [item for item in resources(template)
                    if item["type"] == "Microsoft.Resources/deployments" and "notification-runtime" in item["name"]]
        targets = runtime["properties"]["parameters"]["targets"]["value"]
        # サブスクリプション配備の resourceId は第1引数をサブスクリプションIDとして扱う。
        for key, group, resource_type, name in (
            ("gateway", "nw", "Microsoft.Network/applicationGateways", "agw-{0}"),
            ("firewallEnvironment", "svc", "Microsoft.App/managedEnvironments", "cae-{0}-firewall-ca"),
        ):
            with self.subTest(target=key):
                self.assertIn(
                    f"'{key}', resourceId(subscription().subscriptionId, "
                    f"format('rg-{{0}}-{group}', variables('stem')), "
                    f"'{resource_type}', format('{name}', variables('stem')))",
                    targets,
                )

    def test_manual_maintenance_exposes_scopes_without_assigning_audit_reader_to_vm(self):
        template = self.templates["main"]
        supplied = template["outputs"]["ingressMonitoringPlan"]["value"]
        self.assertIn("monitoring", supplied)
        self.assertIn("storage", supplied)
        self.assertNotIn(".outputs.managementVm.value.principalId", json.dumps(supplied))
        outputs = template["outputs"]
        self.assertIn(".outputs.roleDefinitionIds.value", outputs["managementMaintenance"]["value"])
        self.assertIn(".outputs.managementVm.value.principalId",
                      json.dumps(outputs["managementClientInventory"]["value"]))

    def test_monitoring_plan_uses_the_deployed_aca_environments_and_workloads(self):
        plan = self.templates["main"]["outputs"]["ingressMonitoringPlan"]["value"]
        audit, tls = plan.split("'certificateMonitoring',", 1)
        audit = audit.split("'payloadAuditMonitoring',", 1)[1]
        for field, source in (("environmentId", "environmentId"), ("appName", "appName"),
                              ("indexEnvironmentId", "indexEnvironmentId"), ("indexJobName", "jobName")):
            with self.subTest(field=field):
                resource, output = audit.split(f"'{field}', ", 1)[1].split(".outputs.", 1)
                self.assertIn("-payload-environment'", resource)
                self.assertEqual(output.split(",", 1)[0], f"plan.value.{source}")
        self.assertRegex(tls, r"'environmentId', reference\(.*?-certificate-environment'.*?\)\.outputs\.id\.value")
        self.assertIn("'jobName', variables('certificateJobName')", tls)

    def test_notification_phases_require_explicit_images_and_keep_settings_secure(self):
        template = self.templates["main"]
        self.assertEqual(template["parameters"]["notificationSettings"]["type"], "secureObject")
        params = {"configuration": {"monitoring": {"enableLogAlerts": True}}, "notificationSettings": {}}
        stage_expr = "[variables('notificationPhase')]"
        with self.assertRaisesRegex(ValueError, "notification phase"):
            expression(template).resolve(stage_expr, {**params, "notificationSettings": {"phase": "unknown"}})
        for stage in ("job", "probe", "standby", "live"):
            for partial in ({}, {"imageDigest": "latest"}, {"imageDigest": "sha256:abc"},
                            {"imageDigest": "sha256:" + "z" * 64}):
                with self.subTest(stage=stage, partial=partial), self.assertRaisesRegex(ValueError, "notification job"):
                    expression(template).resolve(stage_expr, {**params, "notificationSettings": {"phase": stage, **partial}})
        groups = [r for r in resources(self.templates["monitoring"]) if r["type"] == "Microsoft.Insights/actionGroups"]
        self.assertTrue(groups)
        for group in groups:
            self.assertIs(group["properties"]["enabled"], True)
        runtime, = [r for r in resources(template) if "-notification-runtime'" in r.get("name", "")]
        for phase in ("monitoring", "core"):
            for stage in ("", "prepare", "link", "job", "probe", "standby", "live"):
                with self.subTest(phase=phase, stage=stage):
                    settings = {"phase": stage} if stage else {}
                    if stage in ("job", "probe", "standby", "live"):
                        settings["imageDigest"] = "sha256:" + "a" * 64
                    data = {**params, "phase": phase, "notificationSettings": settings}
                    self.assertEqual(expression(template).resolve(stage_expr, data), stage)
                    self.assertIs(expression(template).resolve(runtime["condition"], data),
                                  phase == "core" and bool(stage))
        args = runtime["properties"]["parameters"]
        self.assertEqual(args["settings"]["value"], "[parameters('notificationSettings')]")
        self.assertEqual(args["contact"]["value"], "[parameters('certificateNotificationContact')]")
        self.assertNotIn("parameters('notificationSettings')", json.dumps(template["outputs"]))
        params["configuration"]["monitoring"]["enableLogAlerts"] = False
        for stage in ("job", "probe", "standby", "live"):
            params["notificationSettings"] = {"phase": stage, "imageDigest": "sha256:" + "a" * 64}
            if stage in ("job", "live"):
                with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, "log monitoring"):
                    expression(template).resolve(stage_expr, params)
            else:
                self.assertEqual(expression(template).resolve(stage_expr, params), stage)

    def test_notification_mail_routing_is_scoped_to_delivery_phases(self):
        main = self.templates["main"]
        network, = [r["properties"] for r in resources(main) if "-certificate-network'" in r.get("name", "")]
        runtime, = [r["properties"] for r in resources(main) if "-notification-runtime'" in r.get("name", "")]
        deployment = "/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-dev-example-nw/Microsoft.Resources/deployments/dev-example-network"
        for stage in ("", "prepare", "link", "job", "probe", "standby", "live"):
            with self.subTest(stage=stage):
                mail = stage in ("probe", "standby", "live")
                values = {
                    "configuration": {"environmentName": "dev", "productName": "example", "monitoring": {"enableLogAlerts": True}},
                    "notificationSettings": {"phase": stage, "imageDigest": "sha256:" + "1" * 64} if stage else {},
                    "__references": {deployment: {"outputs": {"subnetIds": {"value": {"mail": "mail-subnet"}}}}} if mail else {},
                }
                self.assertEqual(expression(main).resolve(runtime["parameters"]["senderSubnetId"], values),
                                 {"value": "mail-subnet" if mail else ""})
                self.assertEqual(expression(main).resolve(network["parameters"]["notificationMonitoringGroup"], values),
                                 {"value": "rg-dev-example-monitor" if mail else ""})

    def test_notification_job_checks_only_gateway_and_portal_tls_including_rehearsal(self):
        main = self.templates["main"]
        network, = [r["properties"] for r in resources(main) if "-certificate-network'" in r.get("name", "")]
        module = network["template"]
        policy, = [r for r in resources(module) if r["type"].endswith("/ruleCollectionGroups")]
        application, = [c for c in policy["properties"]["ruleCollections"] if c["name"] == "acme-runtime"]
        domains = ["gateway.example.com", "portal.example.com"]

        def render(values):
            return expression(module).resolve(application["rules"], {
                "notificationTlsHosts": values, "subnetPrefixes": {"acme": "sample-source"},
                "acmeIssuerHost": "issuer.example.com",
            })

        standard = render([])
        for phase in ("", "prepare", "link", "job", "probe", "standby", "live"):
            with self.subTest(phase=phase):
                inputs = {
                    "configuration": {"gateway": {"publicHostName": domains[0]}, "portal": {"publicHostName": domains[1]},
                                      "monitoring": {"enableLogAlerts": True}},
                    "notificationSettings": {"phase": phase, "imageDigest": "sha256:" + "a" * 64} if phase else {},
                }
                hosts = expression(main).resolve(network["parameters"]["notificationTlsHosts"], inputs)["value"]
                expected = standard + ([{
                    "name": "allow-notification-tls-check", "ruleType": "ApplicationRule", "terminateTLS": False,
                    "sourceAddresses": ["sample-source"], "protocols": [{"protocolType": "Https", "port": 443}],
                    "targetFqdns": domains,
                }] if phase in ("job", "live") else [])
                self.assertEqual(render(hosts), expected)
        for invalid in ([domains[0]], [domains[0], domains[0]], ["*.example.com", domains[1]],
                        [domains[0], "https://portal.example.com/path"], [domains[0], "portal.example.com:8888"]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "exact Gateway and Portal"):
                render(invalid)


if __name__ == "__main__":
    unittest.main()
