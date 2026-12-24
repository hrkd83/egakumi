"""Synthetic network plans and compiled ARM for the isolated ACS sender."""
from ipaddress import ip_network
import unittest

from deployment.helpers.configuration import ConfigurationError, _network, normalize_configuration
from tests.deployment.test_notification_runtime import RuntimeExpression
from tests.network.test_parameter_ip_ownership import custom_documents, load_documents
from tests.support.bicep_helpers import compile_bicep


class MailExpression(RuntimeExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[:2] == ("call", "environment"):
            return {"authentication": {"loginEndpoint": "https://login.microsoftonline.com/"}}
        if tree[0] == "call" and tree[1] in ("range", "lessOrEquals"):
            left, right = [self.evaluate(parameters, index, arg, bindings) for arg in tree[2]]
            if tree[1] == "range":
                return list(range(left, left + right))
            return left <= right
        return super().evaluate(parameters, index, tree, bindings)


class MailPlanTests(unittest.TestCase):
    def test_all_phases_keep_the_pinned_subnet_without_moving_existing_allocations(self):
        options, params = custom_documents()
        for key in ("acme", "inspection", "build"):
            del params["network"]["subnetPrefixes"][key]
        options["monitoring"]["enableLogAlerts"] = True
        settings = params["monitoring"].pop("notificationSettings")
        prefix = params["network"]["subnetPrefixes"].pop("mail")

        def prefixes():
            return normalize_configuration(load_documents(options, params))["network"]["subnetPrefixes"]

        legacy = prefixes()
        params["monitoring"]["notificationSettings"] = settings
        settings["imageDigest"] = "sha256:" + "b" * 64
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            prefixes()
        old = normalize_configuration(load_documents(options, params), teardown=True)
        self.assertEqual(old["network"]["subnetPrefixes"], legacy)
        params["network"]["subnetPrefixes"]["mail"] = prefix
        for phase in ("prepare", "link", "job", "probe", "standby", "live"):
            settings["phase"] = phase
            with self.subTest(phase=phase):
                self.assertEqual(prefixes(), {**legacy, "mail": prefix})
        params["network"]["subnetPrefixes"]["mail"] = legacy["acme"]
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            prefixes()

    def test_pinned_prefix_requires_unused_space_and_notification_settings(self):
        network = load_documents(*custom_documents())["network"]
        prefix = network["subnetPrefixes"]["mail"]
        self.assertEqual(_network(network, bastion=True, notification_network=True)["subnetPrefixes"]["mail"], prefix)
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            _network(network, bastion=True)
        for cidr in (str(ip_network(prefix).supernet()), str(next(ip_network(prefix).subnets())),
                     "*********/27", network["subnetPrefixes"]["build"]):
            network["subnetPrefixes"]["mail"] = cidr
            with self.subTest(cidr=cidr), self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
                _network(network, bastion=True, notification_network=True)
        network["subnetPrefixes"]["mail"] = prefix
        network["addressSpaces"] = [cidr for key, cidr in network["subnetPrefixes"].items() if key != "mail"]
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            _network(network, bastion=True, notification_network=True)


class MailNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = compile_bicep("infra/modules/certificates/certificate-network.bicep")
        cls.entry = root["resources"]["senderNetwork"]
        cls.template = cls.entry["properties"]["template"]
        cls.resources = cls.template["resources"]
        cls.acs_entry = root["resources"]["senderAcs"]
        cls.acs_template = cls.acs_entry["properties"]["template"]

    def setUp(self):
        self.reader = MailExpression("[true()]", self.template["variables"], functions=self.template["functions"])
        self.params = {
            "stem": "sample", "monitoringGroup": "rg-sample-monitor", "mailPrefix": "*********/27",
            "firewallPolicyName": "afwp-sample", "subscriptionScope": "synthetic",
            "nsgNames": {"mail": "mail-sample", "pep": "pep-sample"},
            "registryCidrs": ["*************/32", "*************/32"], "blobCidrs": ["*************/32"],
        }

    def resolve(self, value, index=0):
        return self.reader.resolve(value, self.params, index)

    def test_foundation_requires_only_the_pinned_subnet_and_platform_dependencies(self):
        for present in (True, False):
            values = {"subnetPrefixes": {"mail": self.params["mailPrefix"]} if present else {}}
            self.assertEqual(self.reader.resolve(self.entry["condition"], values), present)
        self.assertIn("senderAcs", self.entry["dependsOn"])
        self.assertEqual(self.resolve(self.resources["firewallRules"]["name"]).split("/")[-1], "rcg-notification-mail")
        firewall = self.resources["firewallRules"]["properties"]
        self.assertEqual(firewall["priority"], 380)
        control, platform = self.resolve(firewall["ruleCollections"])
        self.assertEqual([rule["destinationAddresses"] for rule in control["rules"]], [["AzureMonitor"], ["AzureActiveDirectory"]])
        for rule in control["rules"] + platform["rules"]:
            self.assertEqual(rule["sourceAddresses"], [self.params["mailPrefix"]])
        for rule in platform["rules"]:
            self.assertEqual(rule["protocols"], [{"protocolType": "Https", "port": 443}])
            self.assertFalse(any("communication.azure.com" in fqdn for fqdn in rule["targetFqdns"]))

    def test_linked_acs_rule_is_independent_and_scoped_to_the_dedicated_host(self):
        self.assertFalse(self.reader.resolve(self.acs_entry["condition"], {"notificationMonitoringGroup": ""}))
        self.assertTrue(self.reader.resolve(self.acs_entry["condition"], {"notificationMonitoringGroup": "rg-sample-monitor"}))
        resources = self.acs_template["resources"]
        self.reader = MailExpression("[true()]", self.acs_template["variables"], functions=self.acs_template.get("functions", []))
        self.assertEqual(self.resolve(resources["acs"]["resourceGroup"]), self.params["monitoringGroup"])
        acs = self.resolve(resources["acs"]["name"])
        service = {"hostName": acs + ".communication.azure.com", "disableLocalAuth": True,
                   "linkedDomains": ["alerts.example.com"]}
        self.assertEqual(self.resolve(resources["mailSubnet"]["name"]), "vnet-sample/NotificationSenderSubnet")
        subnet = {"addressPrefix": self.params["mailPrefix"], "defaultOutboundAccess": False}
        self.params["__references"] = {"acs": service, "mailSubnet": subnet}
        firewall = resources["firewallRules"]
        self.assertEqual(self.resolve(firewall["name"]).split("/")[-1], "rcg-notification-acs")
        self.assertEqual(firewall["properties"]["priority"], 381)
        email, = firewall["properties"]["ruleCollections"]
        rule, = email["rules"]
        self.assertEqual(self.resolve(rule["sourceAddresses"]), [self.params["mailPrefix"]])
        self.assertEqual(rule["protocols"], [{"protocolType": "Https", "port": 443}])
        self.assertIs(rule["terminateTLS"], False)
        self.assertEqual(self.resolve(rule["targetFqdns"]), [service["hostName"]])
        service["hostName"] = acs + ".japan.communication.azure.com"
        self.assertEqual(self.resolve(rule["targetFqdns"]), [service["hostName"]])
        for changed in ({"addressPrefix": "***********/27"}, {"defaultOutboundAccess": True}):
            self.params["__references"]["mailSubnet"] = {**subnet, **changed}
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "dedicated notification"):
                self.resolve(rule["targetFqdns"])
        self.params["__references"]["mailSubnet"] = subnet
        for changed in ({"disableLocalAuth": False}, {"linkedDomains": []}, {"linkedDomains": ["first", "other"]},
                        {"hostName": acs + ".*.communication.azure.com"},
                        {"hostName": acs + ".a.b.communication.azure.com"},
                        {"hostName": "other.communication.azure.com"},
                        {"hostName": service["hostName"] + ".invalid"}):
            self.params["__references"]["acs"] = {**service, **changed}
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "dedicated notification"):
                self.resolve(rule["targetFqdns"])

    def test_only_registry_and_blob_have_private_egress_and_matching_inbound(self):
        rule = self.resources["securityRules"]
        rules = {self.resolve(rule["name"], i): self.resolve(rule["properties"], i)
                 for i in range(self.resolve(rule["copy"]["count"]))}
        destinations = self.params["registryCidrs"] + self.params["blobCidrs"]
        for name, direction in (("mail-sample/allow-private-https-egress", "Outbound"),
                                ("pep-sample/allow-mail-private-https-ingress", "Inbound")):
            entry = rules[name]
            self.assertEqual(entry["direction"], direction)
            self.assertEqual(entry["sourceAddressPrefix"], self.params["mailPrefix"])
            self.assertEqual(entry["destinationAddressPrefixes"], destinations)
            self.assertEqual((entry["protocol"], entry["destinationPortRange"]), ("Tcp", "443"))
        for direction in ("ingress", "egress"):
            terminal = rules["mail-sample/deny-any-" + direction]
            self.assertEqual((terminal["priority"], terminal["access"]), (4096, "Deny"))
        self.assertEqual(len({(item["direction"], item["priority"]) for item in rules.values()}), len(rules))
