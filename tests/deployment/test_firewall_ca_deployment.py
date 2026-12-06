"""Verify Firewall CA deployment responses and rehearsal configuration."""

from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

from deployment.arm_response import DeploymentError
from deployment.firewall_ca import FirewallCa, rehearsal_policy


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
            "firewall-ca-bootstrap": {"registryLoginServer": "registry.example.com"},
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
                    _verify_shared_services=Mock(),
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

                self.assertEqual(runtime.call_args.kwargs["probe"], {
                    "url": f"https://{host}{path}",
                    "ip": ip,
                    "subnetPrefix": self.ca.config["network"]["subnetPrefixes"][role],
                    "expectedBody": expected_body,
                })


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
