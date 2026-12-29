"""通常配備の通知先と事前確認を、旧台帳のない合成環境で検証する。"""
import unittest
from unittest.mock import Mock

from deployment import deploy_notification
from deployment.arm_response import DeploymentError
from deployment.helpers import cleanup, notification_alerts, notification_foundation as foundation
from deployment.helpers.configuration import normalize_configuration
from tests import REPOSITORY
from tests.support.configuration_fixtures import fixture, mail_subnet


class CurrentNotificationTests(unittest.TestCase):
    def setUp(self):
        raw = fixture()
        raw["network"]["subnetPrefixes"]["mail"] = mail_subnet()
        raw["monitoring"]["enableLogAlerts"] = True
        raw["monitoring"]["notificationSettings"] = {
            "phase": "live", "domainName": "alerts.example.com", "dataLocation": "Japan"}
        self.config = normalize_configuration(raw, base_directory=REPOSITORY / "infra/config")
        self.transport = Mock()
        self.transport.request.side_effect = self.read

    def read(self, method, path):
        self.assertEqual(method, "GET")
        self.assertNotIn("/deployments/", path)
        target = path.split("?")[0]
        module = next(key for key in ("nw", "svc", "monitor") if target.startswith(
            cleanup._rg_id(self.config, key) + "/providers/"))
        kind = target.split("/providers/")[1].rsplit("/", 1)[0]
        region = self.config["location"]
        if module == "monitor" and kind == "Microsoft.Storage/storageAccounts":
            platform = foundation.log_privacy.resource_ids(self.config)["storage"]
            if target != platform:
                region = self.config["documentIntelligenceLocation"]
        props = {"provisioningState": "Succeeded"}
        if kind == "Microsoft.Network/applicationGateways":
            props["httpListeners"] = [{"name": "listener-https", "properties": {
                "protocol": "Https", "hostName": self.config["gateway"]["publicHostName"]}}]
        return {"statusCode": 200, "body": {"id": target, "name": target.rsplit("/", 1)[-1],
                "tags": foundation.resource_tags(self.config, module), "type": kind, "location": region,
                "properties": props}}

    def test_live_foundation_and_rule_scopes_come_from_current_inputs_and_owned_dependencies(self):
        state = foundation.current_notification(self.config, self.transport)
        self.assertGreater(self.transport.request.call_count, 5)
        ctx = Mock(config=self.config, state=state)
        ctx.service_id.return_value = state["serviceResourceIds"]["apim"]
        plan = deploy_notification._foundation(ctx)
        self.assertTrue(plan["targets"]["apim"].endswith("-abc123"))
        self.assertEqual(plan["targets"]["certificateJobName"], "caj-test-egakumi-tls")
        self.assertEqual(plan["mailPrefix"], mail_subnet())
        rules = {rule.key: rule for rule in notification_alerts._rules(ctx)}
        networks = rules["network-config-changed"].scopes
        self.assertEqual(len(networks), len(set(networks)))
        self.assertTrue(any(item.endswith("/nsg-test-egakumi-mail") for item in networks))
        self.assertTrue(any(item.endswith("/rt-test-egakumi-acme") for item in networks))
        self.assertFalse(any(item.endswith("/rt-test-egakumi-pep") for item in networks))
        self.assertEqual(set(rules["audit-storage-changed"].scopes), {
            plan["targets"]["auditPlatform"], plan["targets"]["auditDocument"], *plan["targets"]["auditFoundry"]})

    def test_link_does_not_require_the_runtime_or_monitoring_checkpoint(self):
        self.config["monitoring"]["notificationSettings"]["phase"] = "link"
        state = foundation.current_notification(self.config, self.transport)
        self.assertEqual(state["resourceStem"], self.config["resourceStem"])
        self.transport.request.assert_not_called()

    def test_missing_or_foreign_live_dependency_stops_deployment(self):
        for case in ("missing", "unreadable", "owner", "location", "inactive", "listener"):
            def read(method, path):
                response = self.read(method, path)
                if case in ("missing", "unreadable"):
                    return {"statusCode": 404 if case == "missing" else 403}
                if case == "owner":
                    response["body"]["tags"]["azd-env-name"] = "other"
                if case == "location":
                    response["body"]["location"] = "elsewhere"
                if case == "inactive":
                    response["body"]["properties"]["provisioningState"] = "Updating"
                if case == "listener":
                    response["body"]["properties"]["httpListeners"] = []
                return response
            self.transport.request.side_effect = read
            with self.subTest(case=case), self.assertRaises((DeploymentError, ValueError)):
                foundation.current_notification(self.config, self.transport)
