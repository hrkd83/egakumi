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
    def test_delivery_adds_only_one_subnet_without_moving_any_other_allocations(self):
        options, params = custom_documents()
        for key in ("acme", "inspection", "build"):
            del params["network"]["subnetPrefixes"][key]
        options["monitoring"]["enableLogAlerts"] = True
        notification = params["monitoring"]["notificationSettings"]
        notification["imageDigest"] = "sha256:" + "b" * 64

        def prefixes(phase):
            notification["phase"] = phase
            config = normalize_configuration(load_documents(options, params))
            return config["network"]["subnetPrefixes"]

        original = prefixes("job")
        for phase in ("prepare", "link"):
            self.assertEqual(prefixes(phase), original)
        trial = prefixes("probe")
        self.assertEqual(trial, prefixes("standby"))
        self.assertEqual(trial, prefixes("live"))
        mail = ip_network(trial.pop("mail"))
        self.assertEqual(mail.prefixlen, 27)
        self.assertEqual(trial, original)
        for key in original:
            self.assertFalse(mail.overlaps(ip_network(original[key])))
        params["network"]["subnetPrefixes"]["mail"] = original["acme"]
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            prefixes("probe")

    def test_pinned_prefix_requires_unallocated_space_and_sending_mode(self):
        options, params = custom_documents()
        network = load_documents(options, params)["network"]
        generated = _network(network, bastion=True, notification_sender=True)
        prefix = generated["subnetPrefixes"]["mail"]
        network["subnetPrefixes"]["mail"] = prefix
        self.assertEqual(_network(network, bastion=True, notification_sender=True), generated)
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            _network(network, bastion=True)
        for cidr in (str(ip_network(prefix).supernet()), str(next(ip_network(prefix).subnets())),
                     "192.0.2.0/27", network["subnetPrefixes"]["build"]):
            network["subnetPrefixes"]["mail"] = cidr
            with self.subTest(cidr=cidr), self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
                _network(network, bastion=True, notification_sender=True)
        # Model a full VNet with one address space for each existing allocation.
        del network["subnetPrefixes"]["mail"]
        network["addressSpaces"] = list(network["subnetPrefixes"].values())
        with self.assertRaisesRegex(ConfigurationError, "subnetPrefixes.mail"):
            _network(network, bastion=True, notification_sender=True)


class MailNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = compile_bicep("infra/modules/certificates/certificate-network.bicep")
        cls.entry = root["resources"]["senderNetwork"]
        cls.template = cls.entry["properties"]["template"]
        cls.resources = cls.template["resources"]

    def setUp(self):
        self.reader = MailExpression("[true()]", self.template["variables"], functions=self.template["functions"])
        self.params = {
            "stem": "sample", "monitoringGroup": "rg-sample-monitor", "mailPrefix": "192.0.2.0/27",
            "subscriptionScope": "synthetic", "nsgNames": {"mail": "mail-sample", "pep": "pep-sample"},
            "registryCidrs": ["198.51.100.10/32", "198.51.100.11/32"], "blobCidrs": ["198.51.100.12/32"],
        }
        self.acs = self.reader.resolve(self.resources["acs"]["name"], self.params)
        self.service = {"hostName": self.acs + ".communication.azure.com", "disableLocalAuth": True,
                        "linkedDomains": ["alerts.example.com"]}
        self.params["__references"] = {"acs": self.service}

    def resolve(self, value, index=0):
        return self.reader.resolve(value, self.params, index)

    def test_sender_requires_the_dedicated_host_and_private_network(self):
        self.assertFalse(self.reader.resolve(self.entry["condition"], {"notificationMonitoringGroup": ""}))
        self.assertTrue(self.reader.resolve(self.entry["condition"], {"notificationMonitoringGroup": "rg-sample-monitor"}))
        self.assertEqual(self.resolve(self.resources["acs"]["resourceGroup"]), self.params["monitoringGroup"])
        firewall = self.resources["firewallRules"]["properties"]
        control, platform, email = self.resolve(firewall["ruleCollections"])
        self.assertEqual([rule["destinationAddresses"] for rule in control["rules"]], [["AzureMonitor"], ["AzureActiveDirectory"]])
        for rule in control["rules"] + platform["rules"] + email["rules"]:
            self.assertEqual(rule["sourceAddresses"], [self.params["mailPrefix"]])
        for rule in platform["rules"] + email["rules"]:
            self.assertEqual(rule["protocols"], [{"protocolType": "Https", "port": 443}])
        self.assertFalse(any("communication.azure.com" in fqdn for rule in platform["rules"] for fqdn in rule["targetFqdns"]))
        self.assertEqual(email["rules"][0]["targetFqdns"], [self.service["hostName"]])
        rule, = firewall["ruleCollections"][2]["rules"]
        self.service["hostName"] = self.acs + ".japan.communication.azure.com"
        self.assertEqual(self.resolve(rule["targetFqdns"]), [self.service["hostName"]])
        for changed in ({"disableLocalAuth": False}, {"linkedDomains": []}, {"linkedDomains": ["first", "other"]},
                        {"hostName": self.acs + ".*.communication.azure.com"},
                        {"hostName": self.acs + ".a.b.communication.azure.com"},
                        {"hostName": "other.communication.azure.com"},
                        {"hostName": self.service["hostName"] + ".invalid"}):
            self.params["__references"]["acs"] = {**self.service, **changed}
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
