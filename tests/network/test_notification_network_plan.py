"""第08章の送信経路照合を合成ARMで実行する。実際の通信や変更は行わない。"""
import copy
from pathlib import Path
import unittest
from unittest.mock import patch

from deployment.helpers.notification_network import plan
from operations.common import OperationContext, OperationError
from tests.network.test_fixed_nsg_validation import MemoryTransport, fixture_config


class NetworkPlanTests(unittest.TestCase):
    def setUp(self):
        config = fixture_config()
        self.settings = {"phase": "probe", "domainName": "alerts.example.com", "dataLocation": "Japan"}
        config["monitoring"] = {"notificationSettings": self.settings}
        self.prefix = "192.0.2.128/27"
        config["network"]["subnetPrefixes"]["mail"] = self.prefix
        self.arm = MemoryTransport(config)
        self.foundation = {
            "stem": self.arm.stem, "senderSubnetId": self.arm.subnets["mail"], "mailPrefix": self.prefix,
            "networkGroupName": "rg-test-fixture-nw", "firewallPolicyName": "afwp-test-fixture",
            "targets": {"firewall": self.arm.firewall_id},
        }
        self.ctx = OperationContext(Path("fixture.json"), config, {"outputs": {"notificationPlan": self.foundation}},
                                    None, self.arm)
        scope = self.arm.groups["monitor"] + "/providers/Microsoft.Communication/"
        suffix = "test-fixture-abcdefghijklm"
        service = scope + "communicationServices/acs-" + suffix
        email = scope + "emailServices/email-" + suffix
        domain = email + "/domains/alerts.example.com"
        self.assets = [service, domain, email]
        self.host = "acs-" + suffix + ".japan.communication.azure.com"
        self.arm.add(service, "Microsoft.Communication/communicationServices", {
            "linkedDomains": [domain], "disableLocalAuth": True, "dataLocation": "Japan", "hostName": self.host,
        }, location="global")
        self.acs = self.arm.resources[service]
        self.acs["tags"]["module"] = "monitor"
        self.group = self.arm.nw + "firewallPolicies/afwp-test-fixture/ruleCollectionGroups/rcg-notification-acs"
        self.environment = next(key for key in self.arm.resources
                                if "/managedEnvironments/" in key and key.endswith("-mail"))

    def tearDown(self):
        self.assertEqual(self.arm.mutations(), [])

    def add_rule(self):
        self.arm.add(self.group, "Microsoft.Network/firewallPolicies/ruleCollectionGroups", {
            "priority": 381, "ruleCollections": [{
                "priority": 300, "name": "mail-acs-https", "action": {"type": "Allow"},
                "ruleCollectionType": "FirewallPolicyFilterRuleCollection",
                "rules": [{"name": "allow-notification-acs-email-https", "ruleType": "ApplicationRule",
                           "protocols": [{"protocolType": "Https", "port": 443}], "sourceAddresses": [self.prefix],
                           "terminateTLS": False, "targetFqdns": [self.host], "targetUrls": [], "sourceIpGroups": []}],
            }],
        })
        return self.arm.resources[self.group]["properties"]

    def inspect(self):
        return plan(self.ctx, self.foundation, self.assets)

    def test_probe_before_environment_and_readback_after_incremental_deployment(self):
        del self.arm.resources[self.environment]
        saved = copy.deepcopy(self.ctx.config)
        self.assertEqual(self.inspect(), {"stem": self.arm.stem, "mailPrefix": self.prefix,
                                          "firewallPolicyName": "afwp-test-fixture",
                                          "monitoringGroup": "rg-test-fixture-monitor"})
        self.add_rule()
        self.assertIsNone(self.inspect())
        self.assertEqual(self.ctx.config, saved)
        self.settings["phase"] = "standby"
        with self.assertRaises(OperationError):
            self.inspect()

    def test_reuse_is_read_only_and_other_phases_never_repair_a_missing_rule(self):
        self.host = self.host.replace(".japan.", ".")
        self.acs["properties"]["hostName"] = self.host
        self.settings["senderUsername"] = "monitor"
        with self.assertRaises(OperationError):
            self.inspect()
        self.assets.insert(1, self.assets[-2] + "/senderUsernames/monitor")
        for phase in ("standby", "live"):
            self.settings["phase"] = phase
            with self.subTest(phase=phase), self.assertRaises(OperationError):
                self.inspect()
        self.add_rule()
        for phase in ("probe", "standby", "live"):
            self.settings["phase"] = phase
            with self.subTest(phase=phase):
                self.assertIsNone(self.inspect())
        self.settings["phase"] = "link"
        with self.assertRaises(OperationError):
            self.inspect()

    def test_foundation_drift_and_wrong_subscription_are_rejected(self):
        for key in ("stem", "mailPrefix", "senderSubnetId", "networkGroupName", "firewallPolicyName", "targets"):
            with self.subTest(key=key), patch.dict(self.foundation, {key: "wrong"}), self.assertRaises(OperationError):
                self.inspect()
        foreign = self.foundation["senderSubnetId"].replace(self.ctx.config["subscriptionId"],
                                                             "<OTHER_SUBSCRIPTION_ID>")
        with patch.dict(self.foundation, senderSubnetId=foreign), self.assertRaises(OperationError):
            self.inspect()
        self.assertEqual(self.arm.calls, [])

    def test_live_nsg_and_firewall_route_are_checked_even_before_probe(self):
        route = self.arm.resources[self.arm.nw + "routeTables/rt-test-fixture-mail"]["properties"]
        with patch.dict(route, disableBgpRoutePropagation=False), self.assertRaises(OperationError):
            self.inspect()
        pep = self.arm.resources[self.arm.nsg_id("pep")]["properties"]
        with patch.dict(pep, securityRules=[]), self.assertRaises(OperationError):
            self.inspect()
        mail = next(item["properties"] for item in self.arm.resources[self.arm.vnet_id]["properties"]["subnets"]
                    if item["name"] == "NotificationSenderSubnet")
        with patch.dict(mail, defaultOutboundAccess=True), self.assertRaises(OperationError):
            self.inspect()

    def test_unverified_service_or_host_is_never_authorized(self):
        for change in ({"hostName": "foreign.communication.azure.com"}, {"hostName": self.host + ".invalid"},
                       {"hostName": self.host.replace(".japan.", ".*.")}, {"provisioningState": "Updating"},
                       {"disableLocalAuth": False}, {"dataLocation": "elsewhere"}, {"linkedDomains": []}):
            with self.subTest(change=change), patch.dict(self.acs["properties"], change), self.assertRaises(OperationError):
                self.inspect()
        with patch.dict(self.acs["tags"], module="svc"), self.assertRaises(OperationError):
            self.inspect()
        self.assets[0] += "-other"
        with self.assertRaises(OperationError):
            self.inspect()

    def test_unknown_response_or_different_permit_stops_without_overwriting(self):
        original = self.ctx.request
        with patch.object(self.ctx, "request") as request:
            request.side_effect = lambda method, path, version: ({"statusCode": 403} if path == self.group
                                                                 else original(method, path, version))
            with self.assertRaises(OperationError):
                self.inspect()
        group = self.add_rule()
        collection, = group["ruleCollections"]
        rule, = collection["rules"]
        for target, changes in (
                (self.arm.resources[self.group], [{"id": self.group + "-other"}, {"type": "incorrect"}]),
                (group, [{"priority": 380}, {"provisioningState": "Updating"}, {"ruleCollections": []}]),
                (collection, [{"priority": 301}, {"action": {"type": "Deny"}}, {"rules": [rule, rule]}]),
                (rule, [{"terminateTLS": True}, {"targetFqdns": [self.host, "example.com"]},
                        {"sourceAddresses": ["*"]}, {"protocols": [{"protocolType": "Http", "port": 80}]},
                        {"sourceIpGroups": ["other"]}, {"targetUrls": ["*"]}, {"extra": True}])):
            for change in changes:
                with self.subTest(change=change), patch.dict(target, change), self.assertRaises(OperationError):
                    self.inspect()
