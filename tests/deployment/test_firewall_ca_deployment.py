"""Verify Firewall CA deployment responses and rehearsal configuration."""

from pathlib import Path
import unittest
from unittest.mock import Mock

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

    def respond(self, **fields):
        deployment = {"properties": {"provisioningState": "Succeeded", **fields}}
        self.transport.request.return_value = {"statusCode": 200, "body": deployment}
        self.run.return_value = deployment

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
