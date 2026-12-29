"""Azure Monitor の所有と宛先の照合を、合成の ARM 応答で確認する。"""

import unittest

from deployment.arm_response import DeploymentError
from deployment.helpers.configuration import normalize_configuration
from deployment.helpers.monitoring_routes import verify_monitoring_contact, verify_monitoring_ownership
from deployment.helpers.tags import managed_resource_tags
from tests.support.configuration_fixtures import fixture
from tests.support.lifecycle_fixtures import ScriptedTransport


def ok(item):
    return {"statusCode": 200, "body": item}


class MonitoringRoutesTests(unittest.TestCase):
    """登録確認中の宛先と、配備で上書きしてはならない別の経路を区別する。"""

    def setUp(self):
        self.config = normalize_configuration(fixture())
        self.stem = self.config["resourceStem"]
        self.monitor = (f"/subscriptions/{self.config['subscriptionId']}"
                        f"/resourceGroups/{self.config['resourceGroupNames']['monitor']}/providers/Microsoft.Insights")
        self.tags = managed_resource_tags(self.config, "monitor")
        self.target = self.monitor + "/actionGroups/ag-" + self.stem + "-ops"
        self.contact = {
            "id": self.target, "type": "Microsoft.Insights/actionGroups", "tags": self.tags, "location": "Global",
            "properties": {"enabled": True, "emailReceivers": [
                {"name": f"operator-{i}", "emailAddress": address, "useCommonAlertSchema": True, "status": "NotSpecified"}
                for i, address in enumerate(self.config["monitoring"]["operatorEmailAddresses"])
            ]},
        }

    def alert(self, kind, prefix, group=None):
        target = (group or self.target).upper()
        action = {"actionGroupId": target}
        routes = {"metricAlerts": [action], "scheduledQueryRules": {"actionGroups": [target]},
                  "activityLogAlerts": {"actionGroups": [action]}}
        return {"id": f"{self.monitor}/{kind}/{prefix}-{self.stem}-example",
                "type": f"Microsoft.Insights/{kind}", "tags": self.tags, "properties": {"actions": routes[kind]}}

    def test_first_provision_and_current_routes_are_read_only(self):
        missing = {"statusCode": 404, "body": {"error": {"code": "ResourceGroupNotFound"}}}
        initial = ScriptedTransport([missing] * 4)
        verify_monitoring_ownership(self.config, initial)
        self.assertFalse(initial.mutations())
        self.assertFalse(initial.responses)
        current = ScriptedTransport([ok(self.contact)] + [ok({"value": [self.alert(kind, prefix)]})
                                    for kind, prefix in (("metricAlerts", "ma"), ("scheduledQueryRules", "la"),
                                                         ("activityLogAlerts", "ala"))])
        verify_monitoring_ownership(self.config, current)
        self.assertFalse(current.mutations())
        self.assertFalse(current.responses)

    def test_unavailable_rule_inventory_cannot_be_treated_as_an_empty_group(self):
        for status in (403, 404, 429, 500):
            with self.subTest(status=status), self.assertRaises(DeploymentError):
                verify_monitoring_ownership(self.config, ScriptedTransport([ok(self.contact), {"statusCode": status}]))

    def test_readback_checks_common_schema_and_membership_without_waiting_for_confirmation(self):
        transport = ScriptedTransport([ok(self.contact)], expected_get_paths=[self.target + "?api-version=2023-01-01"])
        verify_monitoring_contact(self.config, transport)
        addresses = self.contact["properties"]["emailReceivers"]
        self.assertTrue(addresses)
        for change in ({"enabled": False}, {"emailReceivers": []},
                       {"emailReceivers": [{**addresses[0], "useCommonAlertSchema": False}, *addresses[1:]]}):
            item = {**self.contact, "properties": {**self.contact["properties"], **change}}
            with self.subTest(change=list(change)), self.assertRaises(DeploymentError):
                verify_monitoring_contact(self.config, ScriptedTransport([ok(item)]))

    def test_conflicting_channels_ambiguous_recipients_and_unowned_group_are_protected(self):
        props = self.contact["properties"]
        for change in ({"tags": {}}, {"id": self.target + "-other"}, {"location": "eastus"},
                       {"properties": {**props, "webhookReceivers": [{"name": "external"}]}},
                       {"properties": {**props, "emailReceivers": props["emailReceivers"] * 2}}):
            with self.subTest(change=list(change)), self.assertRaises(DeploymentError):
                verify_monitoring_ownership(self.config, ScriptedTransport([ok({**self.contact, **change})]))

    def test_foreign_route_on_a_later_page_and_untrusted_continuation_stop_preparation(self):
        next_page = self.monitor + "/metricAlerts?api-version=2018-03-01&$skip=1"
        other = self.alert("metricAlerts", "ma", self.target + "-foreign")
        for link, item in ((next_page, other), (next_page, {**self.alert("metricAlerts", "ma"), "tags": {}}),
                           ("https://example.invalid" + next_page, None)):
            responses = [ok(self.contact), ok({"value": [], "nextLink": link})]
            if item:
                responses.append(ok({"value": [item]}))
            transport = ScriptedTransport(responses)
            with self.assertRaises(DeploymentError):
                verify_monitoring_ownership(self.config, transport)
            self.assertFalse(transport.mutations())
            self.assertFalse(transport.responses)

    def test_ca_resume_only_checks_the_ca_log_rules_and_requires_the_group(self):
        with self.assertRaises(DeploymentError):
            verify_monitoring_ownership(self.config, ScriptedTransport([{"statusCode": 404}]), ca_only=True)
        other = self.alert("scheduledQueryRules", "la", self.target + "-foreign")
        ca = {**other, "id": other["id"].removesuffix("example") + "firewall-ca-execution"}
        for items in ([other], [other, ca]):
            transport = ScriptedTransport([ok(self.contact), ok({"value": items})])
            if len(items) == 1:
                verify_monitoring_ownership(self.config, transport, ca_only=True)
            else:
                with self.assertRaises(DeploymentError):
                    verify_monitoring_ownership(self.config, transport, ca_only=True)
            self.assertIn("/scheduledQueryRules?", transport.calls[1]["path"])
            self.assertFalse(transport.mutations())
