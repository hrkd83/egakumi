"""Verify Firewall CA deployment responses and rehearsal configuration."""

import base64
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

from deployment.arm_response import DeploymentError
from deployment import firewall_ca
from deployment.firewall_ca import FirewallCa, rehearsal_policy, selected_image
from deployment.helpers.subnet_names import subnet_resource_id
from deployment.helpers.waf_names import policy_id


class DeploymentOutputsTests(unittest.TestCase):
    def setUp(self):
        self.transport = Mock()
        self.run = Mock()
        self.ca = FirewallCa(
            {
                "subscriptionId": "<AZURE_SUBSCRIPTION_ID>",
                "resourceStem": "dev-example",
                "resourceGroupNames": {layer: f"rg-dev-example-{layer}" for layer in ("svc", "id", "nw", "monitor")},
                "productName": "example",
                "environmentName": "dev",
            },
            self.transport, self.run, Path("infra"), Mock(), Mock(),
        )
        self.job = self.ca.group_id + "/providers/Microsoft.App/jobs/caj-dev-example-ca-bootstrap"
        self.execution = self.job + "/executions/bootstrap-current"
        self.image = "registry.example.com/firewall-ca@sha256:" + "d" * 64
        self.nonce = "a" * 32

    def respond(self, **fields):
        deployment = {"properties": {"provisioningState": "Succeeded", **fields}}
        self.transport.request.return_value = {"statusCode": 200, "body": deployment}
        self.run.return_value = deployment

    def test_ca_tags_record_bicep_service_ownership_and_specific_purpose(self):
        self.assertEqual(self.ca.tags, {
            "azd-product": "example", "azd-env-name": "dev", "deployment": "bicep", "module": "svc",
            "purpose": "firewall-tls-inspection-ca",
        })

    def test_success_with_or_without_outputs(self):
        for fields, expected in (
            ({}, {}),
            ({"outputs": None}, {}),
            ({"outputs": {"subnet": {"type": "String", "value": "example"}}}, {"subnet": "example"}),
        ):
            with self.subTest(fields=fields):
                self.respond(**fields)
                self.assertEqual(self.ca._deployment("firewall-ca-probe"), expected)
                self.assertEqual(self.ca._deploy("firewall-ca-probe", "probe.bicep"), expected)

    def test_malformed_outputs_are_rejected(self):
        for outputs in ([], {"subnet": {"type": "String"}}):
            with self.subTest(outputs=outputs):
                self.respond(outputs=outputs)
                with self.assertRaisesRegex(DeploymentError, "invalid outputs"):
                    self.ca._deployment("firewall-ca-probe")
                with self.assertRaisesRegex(DeploymentError, "invalid outputs"):
                    self.ca._deploy("firewall-ca-probe", "probe.bicep")

    def execution_result(self, execution, state, nonce, **properties):
        return {"id": execution, "name": execution.rsplit("/", 1)[-1], "properties": {
            "status": state, "template": {"containers": [{"image": self.image, "env": [
                {"name": "EGAKUMI_CA_BOOTSTRAP_NONCE", "value": nonce},
            ]}]}, **properties,
        }}

    def test_bootstrap_reports_a_terminal_failure_without_waiting_for_the_receipt(self):
        for state, reason, expected in (("Failed", "BackoffLimitExceeded", "Failed, BackoffLimitExceeded"),
                                        ("Stopped", "Unexpected sensitive details", "Stopped")):
            with self.subTest(state=state):
                self.transport.request.reset_mock()
                self.transport.request.side_effect = [
                    {"statusCode": 200, "body": {"id": self.execution}},
                    {"statusCode": 200, "body": self.execution_result(self.execution, state, self.nonce, reason=reason)},
                ]
                with patch("deployment.firewall_ca.time.sleep") as sleep:
                    with self.assertRaisesRegex(DeploymentError, rf"execution ended \({expected}\)"):
                        self.ca._run_bootstrap(self.job, self.image, self.nonce)
                    sleep.assert_not_called()
                self.assertEqual(self.transport.request.call_args_list, [
                    call("POST", self.job + "/start?api-version=2025-01-01"),
                    call("GET", self.execution + "?api-version=2025-01-01", body=None),
                ])

    def test_bootstrap_correlates_opaque_start_to_the_nonce_and_checks_the_receipt(self):
        result = self.execution_result(self.execution, "Succeeded", self.nonce)
        previous = self.execution_result(self.job + "/executions/bootstrap-previous", "Failed", "b" * 32)
        value = {"bootstrapNonce": self.nonce, "trust": {}, "active": {}}
        self.transport.request.side_effect = [
            {"statusCode": 202, "headers": {"Location": "https://management.azure.com/operation/opaque"}},
            {"statusCode": 200, "body": {"value": [previous, result]}},
            {"statusCode": 200, "body": result},
            {"statusCode": 200, "body": {"properties": {"provisioningState": "Succeeded", "outputs": {
                "reference": {"type": "object", "value": {"bootstrapNonce": "b" * 32, "trust": {}}},
            }}}},
            {"statusCode": 200, "body": {"properties": {"provisioningState": "Succeeded", "outputs": {
                "reference": {"type": "object", "value": value},
            }}}},
        ]
        with patch("deployment.firewall_ca.time.sleep"):
            self.assertEqual(self.ca._run_bootstrap(self.job, self.image, self.nonce), value)
        calls = self.transport.request.call_args_list
        self.assertEqual(calls[1], call("GET", self.job + "/executions?api-version=2025-01-01"))
        self.assertEqual(calls[2], call("GET", self.execution + "?api-version=2025-01-01", body=None))

    def test_bootstrap_rejects_execution_returned_for_another_attempt(self):
        self.transport.request.side_effect = [
            {"statusCode": 200, "body": {"name": "bootstrap-current"}},
            {"statusCode": 200, "body": self.execution_result(self.execution, "Succeeded", "b" * 32)},
        ]
        with self.assertRaisesRegex(DeploymentError, "did not match the started attempt"):
            self.ca._run_bootstrap(self.job, self.image, self.nonce)

    def enable_approved_rotation(self):
        self.ca.config.setdefault("network", {})["firewallRootRotationEnabled"] = True
        digest = self.image.split("@")[1]
        self.enterContext(patch.object(firewall_ca, "WORKER_IMAGE_DIGEST", digest))
        self.enterContext(patch.object(firewall_ca, "ROOT_ROTATION_DIGESTS", frozenset({digest})))

    def gateway_fixture(self):
        self.ca.config.update(location="example", services={"apimInstanceId": "abc123"})
        subnet = subnet_resource_id(self.ca.config, "agw")
        ip = self.ca.nw + "/providers/Microsoft.Network/publicIPAddresses/pip-agw-dev-example"
        identity = self.ca.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-dev-example-certificate"
        root = self.ca.app_gateway_id + "/trustedRootCertificates/firewall-inspection-root"
        self.data = base64.b64encode(b"synthetic-current").decode()
        context = self.enterContext(patch.object(firewall_ca.ssl, "SSLContext"))
        context.return_value.get_ca_certs.return_value = [b"synthetic-current"]
        self.plan = {"skuName": "WAF_v2", "subnetId": subnet, "publicIpId": ip,
                     "certificateIdentityId": identity, "portalBackendHost": "portal.example.com",
                     "portalBackendIp": "192.0.2.5"}
        self.gateway = {
            "id": self.ca.app_gateway_id, "location": "example", "tags": self.ca.tags,
            "type": "Microsoft.Network/applicationGateways", "identity": {"userAssignedIdentities": {identity: {}}},
            "properties": {
                "provisioningState": "Succeeded", "firewallPolicy": {"id": policy_id(self.ca.config, "g-base")},
                "gatewayIPConfigurations": [{"properties": {"subnet": {"id": subnet}}}],
                "frontendIPConfigurations": [{"properties": {"publicIPAddress": {"id": ip}}}],
                "httpListeners": [{"properties": {"firewallPolicy": {"id": policy_id(self.ca.config, "p-base")}}}],
                "trustedRootCertificates": [{"name": "firewall-inspection-root", "id": root,
                                             "properties": {"data": self.data}}],
                "backendAddressPools": [{"name": "bepool-portal", "properties": {
                    "backendAddresses": [{"ipAddress": self.plan["portalBackendIp"]}],
                }}],
                "backendHttpSettingsCollection": [
                    {"name": "behttp-" + name, "properties": {
                        "hostName": name + ".example.com", "protocol": "Https", "port": 443,
                        "trustedRootCertificates": [{"id": root}],
                    }} for name in ("apim", "portal")
                ],
            },
        }
        self.transport.request.return_value = {"statusCode": 200, "body": self.gateway}

    def test_root_feature_uses_only_explicit_approval_and_pinned_compatible_image(self):
        self.ca.config.update(location="example")
        with patch.object(self.ca, "_deploy") as deploy, patch.object(self.ca, "_shared_arguments", return_value={}):
            self.ca._runtime({}, "synthetic", "runtime", self.image, {})
            self.assertFalse(deploy.call_args.kwargs["rootRotationEnabled"])
            self.assertEqual(deploy.call_args.kwargs["phase"], "runtime")
            self.ca.config["network"] = {"firewallRootRotationEnabled": "true"}
            with self.assertRaisesRegex(DeploymentError, "boolean"):
                selected_image(self.ca.config)
            self.ca.config["network"]["firewallRootRotationEnabled"] = True
            with patch.object(firewall_ca, "ROOT_ROTATION_DIGESTS", frozenset()), self.assertRaisesRegex(
                    DeploymentError, "approved"):
                selected_image(self.ca.config)
            self.enable_approved_rotation()
            self.ca._runtime({}, "synthetic", "runtime", self.image, {}, gateway_waf_policies=["example"])
            self.assertTrue(deploy.call_args.kwargs["rootRotationEnabled"])
            self.assertEqual(deploy.call_args.kwargs["gatewayWafPolicyNames"], ["example"])
            self.ca._runtime({}, "synthetic", "bootstrap", self.image, {})
            self.assertFalse(deploy.call_args.kwargs["rootRotationEnabled"])
            self.assertEqual(deploy.call_args.kwargs["phase"], "bootstrap")
            with self.assertRaisesRegex(DeploymentError, "approved"):
                self.ca._runtime({}, "synthetic", "runtime", self.image + "0", {})

    def test_redeploy_preserves_the_single_current_root_and_blocks_partial_rotation(self):
        self.gateway_fixture()
        self.assertEqual(self.ca.ingress_root("initial", allow_new=False), self.data)
        props = self.gateway["properties"]
        props["trustedRootCertificates"].append({"name": "firewall-inspection-root-next"})
        with self.assertRaisesRegex(DeploymentError, "transition"):
            self.ca.ingress_root("initial", allow_new=True)
        props["trustedRootCertificates"].pop()
        props["backendHttpSettingsCollection"][1]["properties"]["trustedRootCertificates"] = []
        with self.assertRaisesRegex(DeploymentError, "unconfirmed"):
            self.ca.ingress_root("initial", allow_new=False)
        props["provisioningState"] = "Updating"
        with self.assertRaisesRegex(DeploymentError, "readiness"):
            self.ca.ingress_root("initial", allow_new=True)

    def test_redeploy_missing_gateway_is_allowed_only_before_runtime_exists(self):
        self.transport.request.return_value = {"statusCode": 404, "body": {}}
        with patch.object(self.ca, "_deployment", return_value=None):
            self.assertEqual(self.ca.ingress_root("initial"), "initial")
        with patch.object(self.ca, "_deployment", return_value={"image": self.image}):
            with self.assertRaisesRegex(DeploymentError, "readiness"):
                self.ca.ingress_root("initial")
        with patch.object(self.ca, "_deployment", return_value={"rootRotationActive": True}):
            with self.assertRaisesRegex(DeploymentError, "IAM"):
                self.ca.ingress_root("initial")

    def test_gateway_links_include_only_owned_and_attached_resources(self):
        self.gateway_fixture()
        self.assertEqual(self.ca._gateway_waf_policies(self.plan), ["wafpol-g-base-abc123", "wafpol-p-base-abc123"])
        for field in ("certificateIdentityId", "subnetId", "publicIpId", "portalBackendHost", "portalBackendIp"):
            with self.subTest(field=field), self.assertRaisesRegex(DeploymentError, "binding"):
                self.ca._gateway_waf_policies({**self.plan, field: "other"})
        self.gateway["properties"]["httpListeners"][0]["properties"]["firewallPolicy"]["id"] += "-other"
        with self.assertRaisesRegex(DeploymentError, "binding"):
            self.ca._gateway_waf_policies(self.plan)

    def test_only_first_gateway_role_retry_can_preserve_confirmed_failed_gateway(self):
        self.gateway_fixture()
        self.plan["keyVaultCertificateSecretId"] = "https://vault.example.com/secrets/tls/"
        props = self.gateway["properties"]
        props.update(provisioningState="Failed", sslCertificates=[
            {"properties": {"keyVaultSecretId": self.plan["keyVaultCertificateSecretId"]}}])
        self.assertEqual(self.ca.ingress_root(self.data, allow_new=True, initial_role_retry=self.plan), self.data)
        for initial, plan, root in ((False, self.plan, self.data), (True, None, self.data),
                                    (True, self.plan, "other"), (True, {**self.plan, "certificateIdentityId": "other"}, self.data),
                                    (True, {**self.plan, "keyVaultCertificateSecretId": "other"}, self.data)):
            with self.assertRaises(DeploymentError):
                self.ca.ingress_root(root, allow_new=initial, initial_role_retry=plan)
        props["provisioningState"] = "Updating"
        with self.assertRaisesRegex(DeploymentError, "readiness"):
            self.ca.ingress_root(self.data, allow_new=True, initial_role_retry=self.plan)
        props["provisioningState"] = "Failed"
        props["trustedRootCertificates"].append({"name": "unexpected"})
        with self.assertRaisesRegex(DeploymentError, "transition"):
            self.ca.ingress_root(self.data, allow_new=True, initial_role_retry=self.plan)

    def test_only_confirmed_terminal_renewal_can_enter_dedicated_recovery(self):
        resource = self.ca.group_id + "/providers/Microsoft.Resources/deployments/firewall-ca-renewal"
        properties = {"mode": "Incremental", "provisioningState": "Failed", "parameters": {}}
        self.transport.request.return_value = {"statusCode": 200, "body": {"id": resource, "properties": properties}}
        with self.assertRaisesRegex(DeploymentError, "finish-firewall-ca"):
            self.ca._renewal_receipt(self.image, resume=False)
        for status in ("Failed", "Canceled"):
            properties["provisioningState"] = status
            self.assertIsInstance(self.ca._renewal_receipt(self.image, resume=True), firewall_ca._FailedRenewal)
        for status, mode, target in (("Running", "Incremental", resource), ("Failed", "Complete", resource),
                                      ("Failed", "Incremental", resource + "-other")):
            properties.update(provisioningState=status, mode=mode)
            self.transport.request.return_value["body"]["id"] = target
            with self.assertRaisesRegex(DeploymentError, "unresolved"):
                self.ca._renewal_receipt(self.image, resume=True)

    def test_failed_renewal_checks_inputs_before_registry_or_probe_changes(self):
        self.gateway_fixture()
        self.enable_approved_rotation()
        self.ca.config["network"]["subnetPrefixes"] = {"apim": "198.51.100.0/27", "portal": "192.0.2.0/27"}
        self.plan.update(apimHostName="apim.example.com", apimPrivateIp="198.51.100.4")
        trust = {"auditEnabled": False}
        dependencies = {"workerNetworkSecurityGroupResourceId": "fixture-nsg", "workerRouteTableResourceId": "fixture-route",
                        "workerSubnetPrefix": "203.0.113.0/27"}
        saved = {}
        deployments = {"firewall-ca-bootstrap": {"registryLoginServer": "registry.example.com"},
                       "firewall-ca-initial-reference": {"reference": {}},
                       "firewall-ca-renewal": firewall_ca._FailedRenewal(saved)}
        with patch.multiple(
            self.ca, _deployment=Mock(side_effect=deployments.get), _get_group=Mock(return_value=True),
            _registry_properties=Mock(return_value={"loginServer": "registry.example.com"}),
            _verify_shared_services=Mock(), _shared_arguments=Mock(return_value={}), _seed=Mock(),
            _prerequisites=Mock(return_value=dependencies), _verify_initial=Mock(return_value=(trust, None)),
            _live_pin=Mock(), _owned_gateway=Mock(return_value=self.gateway),
            _arm=Mock(return_value={"properties": {"ipConfigurations": [{"properties": {"privateIPAddress": "203.0.113.5"}}]}}),
            _deploy=Mock(), _import=Mock(return_value=self.image),
        ):
            expected = self.ca._runtime_inputs(
                dependencies, "runtime", self.image, trust,
                probe={"url": "https://apim.example.com/status-0123456789abcdef",
                       "ip": self.plan["apimPrivateIp"], "subnetPrefix": "198.51.100.0/27", "expectedBody": None,
                       "portal": {"url": "https://portal.example.com/api/health", "ip": self.plan["portalBackendIp"],
                                  "subnetPrefix": "192.0.2.0/27"}},
                gateway_waf_policies=self.ca._gateway_waf_policies(self.plan))
            saved.update({key: {"value": value} for key, value in expected.items()})
            saved["caTrust"] = {"type": "SecureObject"}
            args = tuple(self.image.split("@", 1)), {"gatewayPlan": self.plan}
            for field, value in (("rootRotationEnabled", False), ("rootRotationEnabled", 1),
                                 ("phase", "bootstrap"), ("firewallResourceId", "other"),
                                 ("ownershipTags", {}), ("appGatewayResourceId", "other"),
                                 ("gatewayWafPolicyNames", []), ("workerImage", "other"),
                                 ("existingAlertRoutes", ["la-fixture-firewall-ca-execution"]),
                                 ("probeTarget", {}), ("caTrust", {"auditEnabled": True})):
                with self.subTest(field=field), patch.dict(saved, {field: {"value": value}}), self.assertRaises(DeploymentError):
                    self.ca.deploy_renewal(*args)
            with patch.dict(saved, clear=True), self.assertRaises(DeploymentError):
                self.ca.deploy_renewal(*args)
            with patch.object(self.ca, "_get_group", return_value=False), self.assertRaises(DeploymentError):
                self.ca.deploy_renewal(*args)
            self.ca._verify_shared_services.assert_not_called()
            self.ca._import.assert_not_called()
            self.ca._deploy.assert_not_called()
            self.ca.deploy_renewal(*args)
            self.ca._import.assert_called_once()
            self.assertEqual(self.ca._deploy.call_args, call("firewall-ca-renewal", "runtime.bicep", **expected))

    def test_ca_monitoring_inputs_are_independent_of_delivery_phase(self):
        self.ca.config.update(location="example")
        with patch.object(self.ca, "_shared_arguments", return_value={}):
            expected = self.ca._runtime_inputs({}, "runtime", self.image, {})
            self.assertEqual(expected["phase"], "runtime")
            self.assertEqual(expected["ownershipTags"], self.ca.tags)
            for phase in ("prepare", "link", "live"):
                with self.subTest(phase=phase):
                    self.ca.config["monitoring"] = {"notificationSettings": {"phase": phase}}
                    self.assertEqual(self.ca._runtime_inputs({}, "runtime", self.image, {}), expected)

    def test_enabled_root_renewal_binds_portal_probe_to_the_owned_private_backend(self):
        self.gateway_fixture()
        self.enable_approved_rotation()
        self.ca.config["network"]["subnetPrefixes"] = {"apim": "198.51.100.0/27", "portal": "192.0.2.0/27"}
        self.plan.update(apimHostName="apim.example.com", apimPrivateIp="198.51.100.6")
        deployments = {"firewall-ca-bootstrap": {"registryLoginServer": "registry.example.com"},
                       "firewall-ca-initial-reference": {"reference": {}}, "firewall-ca-first-job": {"image": self.image}}
        with patch.multiple(
            self.ca, _deployment=Mock(side_effect=deployments.get), _seed=Mock(),
            _verify_shared_services=Mock(return_value={"loginServer": "registry.example.com"}),
            _runtime_image_in_use=Mock(return_value=True),
            _prerequisites=Mock(return_value={"workerNetworkSecurityGroupResourceId": "fixture-nsg",
                                             "workerRouteTableResourceId": "fixture-route",
                                             "workerSubnetPrefix": "203.0.113.0/27"}),
            _verify_initial=Mock(return_value=({"auditEnabled": False}, None)), _live_pin=Mock(),
            _owned_gateway=Mock(return_value=self.gateway),
            _arm=Mock(return_value={"properties": {"ipConfigurations": [{"properties": {"privateIPAddress": "203.0.113.5"}}]}}),
            _deploy=Mock(), _runtime=Mock(),
        ):
            self.ca.deploy_renewal(tuple(self.image.split("@", 1)), {"gatewayPlan": self.plan})
            self.ca._runtime.assert_called_once()
            self.ca._deploy.assert_called_once()
            self.assertEqual(self.ca._deploy.call_args.kwargs["portalProbe"], {"host": "portal.example.com", "ip": "192.0.2.5"})
            self.assertEqual(self.ca._runtime.call_args.kwargs["probe"]["portal"], {
                "url": "https://portal.example.com/api/health", "ip": "192.0.2.5", "subnetPrefix": "192.0.2.0/27",
            })
            self.plan["portalBackendIp"] = "198.51.100.6"
            with self.assertRaisesRegex(DeploymentError, "Portal probe"):
                self.ca.deploy_renewal(tuple(self.image.split("@", 1)), {"gatewayPlan": self.plan})
            self.ca._deploy.assert_called_once()

    def test_renewal_probe_uses_the_relay_or_apim_subnet(self):
        self.ca.config["network"] = {"subnetPrefixes": {
            "relay": "192.0.2.0/27",
            "apim": "198.51.100.0/27",
        }}
        plan = {
            "auditBackendHost": "relay.example.com",
            "auditBackendIp": "192.0.2.5",
            "apimHostName": "apim.example.com",
            "apimPrivateIp": "198.51.100.5",
        }
        deployments = {
            "firewall-ca-bootstrap": {"registryLoginServer": "unrelated.example.com"},
            "firewall-ca-initial-reference": {"reference": {}},
            "firewall-ca-first-job": {"image": self.image},
        }
        for enabled, role, host, ip, path, expected_body in (
            (True, "relay", "relay.example.com", "192.0.2.5", "/__egakumi_audit_health", ""),
            (False, "apim", "apim.example.com", "198.51.100.5", "/status-0123456789abcdef", None),
        ):
            with self.subTest(audit_enabled=enabled):
                runtime = Mock()
                with patch.multiple(
                    self.ca,
                    _deployment=Mock(side_effect=deployments.get),
                    _prerequisites=Mock(return_value={
                        "workerNetworkSecurityGroupResourceId": "fixture-nsg",
                        "workerRouteTableResourceId": "fixture-route-table",
                        "workerSubnetPrefix": "203.0.113.0/27",
                    }),
                    _verify_shared_services=Mock(return_value={"loginServer": "registry.example.com"}),
                    _runtime_image_in_use=Mock(return_value=True),
                    _seed=Mock(),
                    _verify_initial=Mock(return_value=({"auditEnabled": enabled}, None)),
                    _live_pin=Mock(),
                    _arm=Mock(return_value={
                        "properties": {"ipConfigurations": [{"properties": {"privateIPAddress": "203.0.113.4"}}]},
                    }),
                    _deploy=Mock(),
                    _runtime=runtime,
                ):
                    self.ca.deploy_renewal(tuple(self.image.split("@", 1)), {"gatewayPlan": plan})
                    self.assertEqual(runtime.call_args.args[3], self.image)

                self.assertEqual(runtime.call_args.kwargs["probe"], {
                    "url": f"https://{host}{path}",
                    "ip": ip,
                    "subnetPrefix": self.ca.config["network"]["subnetPrefixes"][role],
                    "expectedBody": expected_body,
                })


class CurrentResourcesTests(unittest.TestCase):
    """Synthetic ARM responses for the resources declared by the CA modules."""

    def setUp(self):
        self.resources = {}
        config = {
            "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "resourceStem": "dev-example",
            "resourceGroupNames": {k: "rg-dev-example-" + k for k in ("svc", "id", "nw", "monitor")},
            "location": "example", "productName": "example", "environmentName": "dev",
            "network": {"subnetPrefixes": {"inspection": "192.0.2.0/27", "pep": "198.51.100.0/27"}},
        }
        self.ca = FirewallCa(config, Mock(), Mock(), Path("infra"), Mock(), Mock())
        self.ca.arm.request.side_effect = self.read
        self.ids = self.ca._shared_ids()
        server = self.ids["certificateRegistryId"].rsplit("/", 1)[1] + ".azurecr.io"
        self.registry = {"loginServer": server, "creationDate": "2024-01-01T00:00:00Z",
                         "publicNetworkAccess": "Disabled", "adminUserEnabled": False, "anonymousPullEnabled": False,
                         "networkRuleBypassAllowedForTasks": False, "networkRuleBypassOptions": "None"}
        self.image = self.registry["loginServer"] + "/firewall-ca@sha256:" + "e" * 64

    def read(self, method, path, *, body=None):
        self.assertEqual(method, "GET")
        self.assertIsNone(body)
        return self.resources[path.split("?")[0]]

    def resource(self, identifier, module, **props):
        item = {"id": identifier, "type": identifier.split("/providers/")[1].rsplit("/", 1)[0],
                "location": "example", "tags": {**self.ca.tags, "module": module},
                "properties": {"provisioningState": "Succeeded", **props}}
        self.resources[identifier] = {"statusCode": 200, "body": item}
        return item

    def network(self):
        ca, config = self.ca, self.ca.config
        net = ca.nw + "/providers/Microsoft.Network/"
        subnet = subnet_resource_id(config, "inspection")
        pep = subnet_resource_id(config, "pep")
        self.resource(subnet.rsplit("/subnets/", 1)[0], "nw")
        self.resource(net + "privateDnsZones/privatelink.vaultcore.azure.net", "nw")["location"] = "global"
        route = self.resource(net + "routeTables/rt-dev-example-inspection", "nw")
        group = self.resource(net + "networkSecurityGroups/nsg-dev-example-inspection", "nw")
        self.resource(subnet, "nw", addressPrefix=config["network"]["subnetPrefixes"]["inspection"],
                      routeTable={"id": route["id"]}, networkSecurityGroup={"id": group["id"]})
        self.resource(pep, "nw", addressPrefix=config["network"]["subnetPrefixes"]["pep"])
        for suffix, kind, target in (("acr", "registry", "certificateRegistryId"),
                                     ("certificate-blob", "blob", "certificateStorageAccountId")):
            self.resource(net + "privateEndpoints/pep-dev-example-" + suffix, "nw", subnet={"id": pep},
                          privateLinkServiceConnections=[{"properties": {
                              "privateLinkServiceId": self.ids[target], "groupIds": [kind],
                              "privateLinkServiceConnectionState": {"status": "Approved"},
                          }}])
        self.resource(self.ids["certificateRegistryId"], "svc", **self.registry)
        self.resource(self.ids["certificateStorageAccountId"], "svc", publicNetworkAccess="Disabled",
                      allowSharedKeyAccess=False, allowBlobPublicAccess=False, supportsHttpsTrafficOnly=True,
                      networkAcls={"bypass": "None"})
        self.resource(self.ids["logAnalyticsResourceId"], "monitor")
        self.resource(self.ids["imagePullIdentityId"], "id", principalId="<PULL_IDENTITY_PRINCIPAL>")
        recorded = {"workerSubnetResourceId": subnet, "certificateRegistryId": "unrelated",
                    "logAnalyticsResourceId": "unrelated", "registryPrivateEndpointResourceId": "unrelated"}
        self.ca._deployment = Mock(return_value={"dependencies": recorded})
        return recorded

    def test_rebuilds_owned_dependencies_without_changing_the_receipt(self):
        recorded = self.network()
        dependencies = self.ca._prerequisites()
        self.assertEqual(self.ca._verify_shared_services(dependencies)["loginServer"], self.registry["loginServer"])
        self.assertEqual(dependencies["logAnalyticsResourceId"], self.ids["logAnalyticsResourceId"])
        self.assertEqual(recorded["certificateRegistryId"], "unrelated")
        self.assertIn(dependencies["registryPrivateEndpointResourceId"], self.resources)
        self.ca.run.assert_not_called()

    def test_mismatched_subnet_or_private_service_is_rejected(self):
        recorded = self.network()
        with patch.dict(recorded, workerSubnetResourceId="another"), self.assertRaises(DeploymentError):
            self.ca._prerequisites()
        pe = self.ca.nw + "/providers/Microsoft.Network/privateEndpoints/pep-dev-example-acr"
        props = self.resources[pe]["body"]["properties"]
        link = props["privateLinkServiceConnections"][0]["properties"]
        for values in ({"privateLinkServiceId": "unrelated"}, {"groupIds": ["blob"]},
                       {"privateLinkServiceConnectionState": {"status": "Pending"}}):
            with self.subTest(values=values), patch.dict(link, values), self.assertRaises(DeploymentError):
                self.ca._prerequisites()
        with patch.dict(props, subnet={"id": "another"}), self.assertRaises(DeploymentError):
            self.ca._prerequisites()

    def test_shared_resources_must_belong_to_the_configured_environment(self):
        self.network()
        for key, identifier in self.ids.items():
            item = self.resources[identifier]["body"]
            for field in ("id", "location", "tags", "type"):
                with self.subTest(key=key, field=field), patch.dict(item, {field: "other"}), self.assertRaises(DeploymentError):
                    self.ca._verify_shared_services(self.ids)
        self.ca.run.assert_not_called()

    def jobs(self):
        svc = self.ca.group_id + "/providers/Microsoft.App/"
        pull = self.ids["imagePullIdentityId"]
        for kind in ("scheduler", "issuer", "applier"):
            runner = self.ca.id_group_id + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-dev-example-ca-" + kind
            job_id = svc + "jobs/caj-dev-example-ca-" + kind
            container = {"name": "worker", "image": self.image, "args": ["-B", "/app/firewall_ca_worker.py", kind]}
            job = self.resource(job_id, "svc", environmentId=svc + "managedEnvironments/cae-dev-example-firewall-ca",
                                configuration={"triggerType": "Schedule", "registries": [
                                    {"server": self.registry["loginServer"], "identity": pull}]},
                                template={"containers": [container]})
            job["identity"] = {"userAssignedIdentities": {runner: {}, pull: {}}}
            row = {"id": job_id + "/executions/test-run", "properties": {
                "status": "Succeeded", "startTime": "2024-01-02T00:00:00Z",
                "template": {"containers": [dict(container)]},
            }}
            self.resources[job_id + "/executions"] = {"statusCode": 200, "body": {"value": [row]}}
        return job, row

    def reuse(self):
        return self.ca._runtime_image_in_use(self.ids, self.image, self.registry)

    def test_reuse_requires_all_three_jobs_and_executions_in_the_current_registry_generation(self):
        job, row = self.jobs()
        self.assertTrue(self.reuse())
        with patch.dict(row["properties"], startTime="2023-01-01T00:00:00Z"):
            self.assertFalse(self.reuse())
        with patch.dict(row["properties"], status="Failed"):
            self.assertFalse(self.reuse())
        for obj in (job, row):
            with patch.dict(obj["properties"]["template"]["containers"][0], image="other"):
                self.assertFalse(self.reuse())
        with patch.dict(row, id="unrelated"), self.assertRaises(DeploymentError):
            self.reuse()
        with patch.dict(self.registry, creationDate="invalid"), self.assertRaises(DeploymentError):
            self.reuse()

    def test_job_readback_must_identify_the_owned_pull_and_execution_identities(self):
        job, _ = self.jobs()
        registration = job["properties"]["configuration"]["registries"][0]
        for obj, values in ((registration, {"identity": "other"}), (registration, {"server": "other.example.com"}),
                            (job, {"identity": {}}), (job["properties"], {"environmentId": "other"}),
                            (job["tags"], {"purpose": "unrelated"})):
            with self.subTest(values=values), patch.dict(obj, values), self.assertRaises(DeploymentError):
                self.reuse()

    def test_execution_detail_is_checked_when_the_list_omits_the_image(self):
        _, row = self.jobs()
        item = {"id": row["id"], "properties": dict(row["properties"])}
        self.resources[item["id"]] = {"statusCode": 200, "body": item}
        row["properties"].pop("template")
        self.assertTrue(self.reuse())
        with patch.dict(item, id="another"), self.assertRaises(DeploymentError):
            self.reuse()

    def test_current_registry_and_real_jobs_determine_import_even_with_matching_deployment_image(self):
        self.network()
        _, row = self.jobs()
        ca = self.ca
        ca.config["network"]["subnetPrefixes"]["apim"] = "198.51.100.0/27"
        plan = {"apimHostName": "apim.example.com", "apimPrivateIp": "198.51.100.5"}
        self.resource(ca.firewall_id, "nw", ipConfigurations=[{"properties": {"privateIPAddress": "192.0.2.4"}}])
        self.resource(ca.policy_id, "nw")
        deployments = {
            ca.stem + "-firewall-ca-prerequisites": ca._deployment.return_value,
            "firewall-ca-bootstrap": {"registryLoginServer": "unrelated.example.com"},
            "firewall-ca-initial-reference": {"reference": {}},
            "firewall-ca-first-job": {"image": self.image},
            "firewall-ca-renewal": {"image": self.image},
        }
        ca._deployment.side_effect = lambda name, **kwargs: deployments[name]
        for status, imports in (("Succeeded", 0), ("Failed", 1)):
            with self.subTest(status=status), patch.dict(row["properties"], status=status), patch.multiple(
                ca, _seed=Mock(), _verify_initial=Mock(return_value=({"auditEnabled": False}, None)),
                _live_pin=Mock(), _deploy=Mock(), _import=Mock(return_value=self.image), _runtime=Mock(),
            ):
                ca.deploy_renewal(("source", self.image.split("@")[1]), {"gatewayPlan": plan})
                self.assertEqual(ca._import.call_count, imports)
                self.assertEqual(ca._runtime.call_args.args[3], self.image)

    def test_first_deployment_and_unreadable_job_are_distinct(self):
        job, _ = self.jobs()
        self.resources[job["id"]] = {"statusCode": 404, "body": {"error": {"code": "ResourceNotFound"}}}
        self.assertFalse(self.reuse())
        self.resources[job["id"]] = {"statusCode": 403}
        with self.assertRaises(DeploymentError):
            self.reuse()


class RehearsalDeploymentTests(unittest.TestCase):
    def test_standard_dev_and_stg_use_fixed_intervals(self):
        for profile, days in (("dev", 3), ("stg", 7)):
            with self.subTest(profile=profile):
                trust = {"environmentName": profile, "capacityProfile": profile}
                self.assertEqual(rehearsal_policy(trust), {"intervalDays": days})

    def test_prod_and_nonmatching_environment_never_get_a_rehearsal_policy(self):
        for env, profile in (("prod", "prod"), ("prod", "dev"), ("stg", "dev"), ("dev", None)):
            with self.subTest(env=env, profile=profile):
                self.assertEqual(rehearsal_policy({"environmentName": env, "capacityProfile": profile}), {})
