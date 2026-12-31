"""環境IP入力・標準DNSの所有元と、生成ARMまでの値の伝達を検証する。

合成した企業用CIDRでローカルのloader・正規化・Bicepを通す。Azureの
到達性やNSG/Firewallの実際の適用結果を、ここで合格と扱うことはしない。
"""
from tests.support.bicep_helpers import compile_bicep

import copy
from ipaddress import collapse_addresses, ip_network
import json
from pathlib import Path
import tempfile
import unittest

from tests.support.arm_helpers import ArmExpression
from tests.support.configuration_fixtures import bind_credential_fixture_id, fixture, profile_options
from tests.support.schema_helpers import local_schema_validator
from tests import REPOSITORY


CORE = REPOSITORY
from deployment.helpers.configuration import (ConfigurationError, build_bicep_configuration,
                           load_configuration_source, normalize_configuration)
from deployment.lifecycle import parameters as arm_parameters


NETWORK_INPUTS = {
    "firewallRootRotationEnabled": False,
    # 5つ目の空間にはFirewall CA、ビルド、PII用の区画と未割当の範囲がある。
    "addressSpaces": ["10.40.0.0/24", "10.40.1.0/24", "10.40.2.0/24", "10.40.3.0/24", "10.40.4.0/24"],
    "subnetPrefixes": {"agw": "10.40.0.0/24", "pep": "10.40.1.0/24",
                       "firewall": "10.40.2.0/26", "apim": "10.40.2.64/26",
                       "management": "10.40.2.128/26", "bastion": "10.40.2.192/26",
                       "portal": "10.40.3.0/26", "broker": "10.40.3.64/26",
                       "acme": "10.40.3.128/27", "relay": "10.40.3.192/26",
                       "index": "10.40.3.160/27", "inspection": "10.40.4.0/27", "build": "10.40.4.32/27",
                       "pii": "10.40.4.64/26"},
}
FIREWALL_INPUTS = {
    "snatPrivateRanges": ["IANAPrivateRanges"],
    "idpsPrivateRanges": [], "bypassTrafficSettings": [],
}


def public_documents(name="prod"):
    """公開例だけを読み、実在する組織や秘密ファイルを使わない。"""
    options = profile_options(name)
    parameters = json.loads((CORE / f"params/{name}.example.json").read_text(encoding="utf-8"))
    parameters.pop("constructionAccess")
    bind_credential_fixture_id(parameters)
    parameters["subscriptionId"] = "11111111-1111-4111-8111-111111111111"
    parameters["tenantId"] = "99999999-9999-4999-8999-999999999999"
    parameters["tenantId"] = parameters["tenantId"]
    parameters["services"]["apimInstanceId"] = "abc123"
    parameters["credentialProviders"]["graphDelegated"]["clientId"] = "66666666-6666-4666-8666-666666666666"
    dns = fixture()["certificate"]
    for key in ("azureDnsSubscriptionId", "azureDnsManagedIdentityResourceId", "azureDnsValidationZoneResourceId", "azureDnsChallengeAliases"):
        parameters["certificate"][key] = dns[key]
    options["services"]["modelDeployments"] = []
    parameters["certificate"].pop("domainNames", None)
    return options, parameters


def custom_documents():
    options, parameters = public_documents()
    network = copy.deepcopy(NETWORK_INPUTS)
    network["addressSpaces"] = [item.replace("10.40.", "10.70.") for item in network["addressSpaces"]]
    network["subnetPrefixes"] = {key: value.replace("10.40.", "10.70.")
                                  for key, value in network["subnetPrefixes"].items()}
    parameters["network"] = network
    options["network"]["firewall"].update(sku="Premium", idpsMode="Alert")
    return options, parameters


def load_documents(options, parameters):
    with tempfile.TemporaryDirectory(prefix="core-ip-inputs-") as folder:
        directory = Path(folder)
        (directory / "config.json").write_text(json.dumps(options))
        path = directory / "params.json"
        split = {**parameters, "configFile": "config.json"}
        split.pop("capacity", None)
        path.write_text(json.dumps(split))
        return load_configuration_source(path)


class ParameterIpOwnershipTests(unittest.TestCase):
    def test_pii_network_is_explicit_and_route_switches_are_independent_of_provisioning(self):
        options, params = custom_documents()
        def config():
            return normalize_configuration(load_documents(options, params))
        baseline = config()
        self.assertFalse(baseline['gateway']['piiRelayEnabled'])
        self.assertFalse(baseline['gateway']['responsesWebSocketEnabled'])
        dedicated = ip_network(params['network']['subnetPrefixes']['pii'])
        overlap = ip_network(params['network']['subnetPrefixes']['inspection']).supernet()
        for invalid in (str(next(dedicated.subnets())), str(dedicated.supernet()), str(overlap), '192.0.2.0/26'):
            params['network']['subnetPrefixes']['pii'] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigurationError, 'subnetPrefixes'):
                config()
        del params['network']['subnetPrefixes']['pii']
        self.assertNotIn('pii', config()['network']['subnetPrefixes'])
        params['gateway']['piiRelayEnabled'] = True
        with self.assertRaisesRegex(ConfigurationError, 'piiRelayEnabled'):
            config()
        params['network']['subnetPrefixes']['pii'] = str(dedicated)
        self.assertTrue(config()['gateway']['piiRelayEnabled'])
        params['gateway'].update(piiRelayEnabled=False, responsesWebSocketEnabled=True)
        self.assertTrue(config()['gateway']['responsesWebSocketEnabled'])
        del params['network']['subnetPrefixes']['pii']
        with self.assertRaisesRegex(ConfigurationError, 'responsesWebSocketEnabled'):
            config()
        params['network']['subnetPrefixes']['pii'] = str(dedicated)
        params['gateway']['piiRelayEnabled'] = True
        self.assertTrue(config()['gateway']['responsesWebSocketEnabled'])
        params['gateway']['responsesWebSocketEnabled'] = 'true'
        with self.assertRaisesRegex(ConfigurationError, 'responsesWebSocketEnabled'):
            config()

    def test_apim_monitor_namespace_is_a_single_environment_owned_label(self):
        key = "apimMonitorEventHubNamespace"
        options, params = custom_documents()
        options["network"][key] = "synthetic-monitor"
        with self.assertRaisesRegex(ConfigurationError, "params.network"):
            load_documents(options, params)
        options["network"].pop(key)
        for value in ("", None, ["synthetic-monitor"], "*", "monit", "a" * 51, "1monitor", "Monitor",
                      "-monitor", "monitor-", "synthetic-monitor\n", "test.example.com",
                      "https://test.example.com", "*.example.com", "synthetic:443", "synthetic/path"):
            params["network"][key] = value
            with self.subTest(value=value), self.assertRaisesRegex(ConfigurationError, key):
                normalize_configuration(load_documents(options, params))

    def test_public_samples_keep_environment_addresses_and_root_rotation_as_network_inputs(self):
        """独立した合成IP計画を期待値にし、固定NSG/DNS/NTP設定の再導入を検出する。"""
        for name, octet in (("prod", 40), ("stg", 41), ("dev", 42)):
            options, parameters = public_documents(name)
            network = copy.deepcopy(parameters["network"])
            with self.subTest(name=name):
                expected = json.loads(json.dumps(NETWORK_INPUTS).replace("10.40.", f"10.{octet}."))
                self.assertEqual(network, expected)
                self.assertNotIn("firewall", parameters["network"])
                self.assertNotIn("auditAllowedIpAddresses", parameters["monitoring"])
                self.assertFalse(set(options["network"]) & set(parameters["network"]))
                self.assertFalse(set(options["network"]["firewall"]) & set(FIREWALL_INPUTS))
                self.assertNotIn("dnsServers", options["network"]["firewall"])
                self.assertNotIn("auditAllowedIpAddresses", options["monitoring"])

    def test_config_cannot_override_environment_network_inputs(self):
        """paramsが正しくても、configへの二重記載は黙って上書きしない。"""
        paths = [("network", key) for key in NETWORK_INPUTS]
        for path in paths:
            for value in (None, [], ["192.0.2.99/32"]):
                options, parameters = custom_documents()
                target = options
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                with self.subTest(path=path, value=value), self.assertRaisesRegex(ConfigurationError, "params"):
                    load_documents(options, parameters)

    def test_parameter_network_rejects_unknown_and_platform_only_fields(self):
        cases = [("network", "addressSpace"), ("network", "bgpRoutePropagation"),
                 ("network", "generatedIdpsPrivateRanges"),
                 ("network", "firewall", "sku"), ("network", "firewall", "dnsServer"),
                 ("monitoring", "auditAllowdIpAddresses")]
        for path in cases:
            options, parameters = custom_documents()
            target = parameters
            for key in path[:-1]:
                target = target.setdefault(key, {})
            target[path[-1]] = []
            with self.subTest(path=path), self.assertRaises(ConfigurationError):
                load_documents(options, parameters)

    def test_required_cidr_inputs_do_not_fall_back_to_platform_defaults(self):
        # loaderの部分JSON読込は互換のため許す。完全設定の正規化では必ず止まる。
        for missing in ("network", "addressSpaces", "subnetPrefixes"):
            options, parameters = custom_documents()
            if missing == "network":
                del parameters[missing]
            else:
                del parameters["network"][missing]
            with self.subTest(missing=missing), self.assertRaises(ConfigurationError):
                normalize_configuration(load_documents(options, parameters))

    def test_custom_cidrs_and_fixed_firewall_ranges_reach_bicep_input(self):
        options, parameters = custom_documents()
        normalized = normalize_configuration(load_documents(options, parameters))
        result = arm_parameters(normalized, "core")["parameters"]["configuration"]["value"]
        for key in NETWORK_INPUTS:
            self.assertEqual(result["network"][key], parameters["network"][key])
        firewall = result["network"]["firewall"]
        self.assertEqual(firewall["snatPrivateRanges"], ["IANAPrivateRanges", *parameters["network"]["addressSpaces"]])
        self.assertNotIn("idpsPrivateRanges", firewall)
        self.assertNotIn("generatedIdpsPrivateRanges", normalized["network"])
        self.assertEqual(firewall["bypassTrafficSettings"], [])
        for key in ("sku", "idpsMode", "zones"):
            self.assertEqual(firewall[key], options["network"]["firewall"][key])
        self.assertNotIn("dnsServers", firewall)
        self.assertIn("graph.microsoft.com", result["generatedApimServiceFqdns"])
        self.assertEqual(result["monitoring"]["auditAllowedIpAddresses"], [])

    def test_generated_idps_ranges_subtract_only_the_gateway(self):
        options, parameters = custom_documents()
        network = parameters["network"]
        extra_internal_space = "192.0.2.0/24"
        original_gateway = network["subnetPrefixes"]["agw"]
        network["addressSpaces"].append(extra_internal_space)
        original = list(collapse_addresses(map(ip_network, (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", *network["addressSpaces"],
        ))))
        for gateway in (original_gateway, extra_internal_space):
            with self.subTest(gateway=gateway):
                network["subnetPrefixes"]["agw"] = gateway
                normalized = normalize_configuration(load_documents(options, parameters))
                result = arm_parameters(normalized, "core")["parameters"]["configuration"]["value"]
                actual = list(map(ip_network, result["network"]["generatedIdpsPrivateRanges"]))
                app_gateway = ip_network(gateway)
                self.assertTrue(all(not block.overlaps(app_gateway) for block in actual))
                self.assertTrue(all(any(block.subnet_of(old) for old in original) for block in actual))
                self.assertEqual(actual, list(collapse_addresses(actual)))
                self.assertEqual(sum(block.num_addresses for block in actual) + app_gateway.num_addresses,
                                 sum(block.num_addresses for block in original))
                for kind in ("apim", "portal", "broker"):
                    subnet = ip_network(network["subnetPrefixes"][kind])
                    self.assertTrue(any(subnet.subnet_of(block) for block in actual), kind)

    def test_fixed_audit_and_firewall_public_inputs_are_rejected_even_when_empty(self):
        paths = [("network", "firewall", key) for key in FIREWALL_INPUTS]
        paths += [("monitoring", "auditAllowedIpAddresses"), ("monitoring", "auditReaders"), ("authorization",)]
        for path in paths:
            for owner in ("parameters", "config"):
                for value in (None, [], ["PRIVATE-INPUT-SENTINEL"]):
                    options, parameters = custom_documents()
                    target = parameters if owner == "parameters" else options
                    for key in path[:-1]:
                        target = target.setdefault(key, {})
                    target[path[-1]] = value
                    with self.subTest(path=path, owner=owner, value=value), self.assertRaisesRegex(
                            ConfigurationError, "retired initial input") as caught:
                        load_documents(options, parameters)
                    self.assertNotIn("PRIVATE-INPUT-SENTINEL", str(caught.exception))

    def test_firewall_dns_input_is_rejected_in_both_public_owners(self):
        for owner in ("parameters", "config"):
            for value in (None, [], ["168.63.129.16"], ["192.0.2.53"]):
                options, parameters = custom_documents()
                target = parameters if owner == "parameters" else options
                target["network"].setdefault("firewall", {})["dnsServers"] = copy.deepcopy(value)
                with self.subTest(owner=owner, value=value), self.assertRaisesRegex(
                        ConfigurationError, r"network.*unsupported field.*(?:firewall|dnsServers)"):
                    load_documents(options, parameters)

    def test_combined_internal_json_keeps_the_environment_subnets(self):
        options, parameters = custom_documents()
        merged = load_documents(options, parameters)
        with tempfile.TemporaryDirectory(prefix="core-ip-combined-") as folder:
            path = Path(folder) / "internal.json"
            path.write_text(json.dumps(merged))
            normalized = normalize_configuration(load_configuration_source(path))
        self.assertEqual(normalized["network"]["subnetPrefixes"], parameters["network"]["subnetPrefixes"])

    def test_combined_internal_json_does_not_bypass_network_validation(self):
        options, parameters = custom_documents()
        current = load_documents(options, parameters)
        cases = (("network", "unspecifiedSubnetSetting"), ("firewall", "dnsServers"))
        for section, key in cases:
            with self.subTest(section=section, key=key), tempfile.TemporaryDirectory(prefix="core-ip-validate-") as folder:
                combined = copy.deepcopy(current)
                target = combined["network"]["firewall"] if section == "firewall" else combined["network"]
                target[key] = []
                path = Path(folder) / "internal.json"
                path.write_text(json.dumps(combined))
                with self.assertRaisesRegex(ConfigurationError, r"network.*unsupported field"):
                    normalize_configuration(load_configuration_source(path))

    def test_custom_ranges_are_validated_before_any_template_is_emitted(self):
        cases = [
            ("spaces-overlap", lambda n: n["addressSpaces"].append("10.70.0.0/25")),
            ("subnets-overlap", lambda n: n["subnetPrefixes"].update(management="10.70.2.64/26")),
            ("outside-vnet", lambda n: n["subnetPrefixes"].update(management="10.71.2.128/26")),
            ("too-small", lambda n: n["subnetPrefixes"].update(agw="10.70.0.0/25")),
            ("host-bits", lambda n: n["addressSpaces"].__setitem__(0, "10.70.0.1/24")),
            ("ipv6", lambda n: n["addressSpaces"].__setitem__(0, "2001:db8::/64")),
        ]
        for label, change in cases:
            options, parameters = custom_documents()
            change(parameters["network"])
            with self.subTest(label=label), self.assertRaises(ConfigurationError):
                normalize_configuration(load_documents(options, parameters))

    def test_schema_requires_network_and_rejects_ip_settings_in_config(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is available in the integration venv")
        schemas = {kind: json.loads((CORE / path).read_text(encoding="utf-8")) for kind, path in (
            ("params", "params/params.schema.json"), ("config", "infra/config/options.schema.json"))}
        options, parameters = custom_documents()
        for schema in schemas.values():
            jsonschema.Draft202012Validator.check_schema(schema)
        params_validator = local_schema_validator(schemas["params"])
        options_validator = local_schema_validator(schemas["config"])
        self.assertTrue(params_validator.is_valid(parameters), list(params_validator.iter_errors(parameters)))
        self.assertTrue(options_validator.is_valid(options), list(options_validator.iter_errors(options)))
        for path in ("params/params.schema.json", "infra/config/configuration.schema.json"):
            document = json.loads((CORE / path).read_text(encoding="utf-8"))
            candidate = copy.deepcopy(parameters) if path.startswith("params/") else load_documents(options, parameters)
            candidate["gateway"].update(responsesWebSocketEnabled=True, piiRelayEnabled=False)
            schema = local_schema_validator(document)
            with self.subTest(schema=path):
                self.assertTrue(schema.is_valid(candidate), list(schema.iter_errors(candidate)))
                for subnet in ("relay", "pii"):
                    invalid = copy.deepcopy(candidate)
                    del invalid["network"]["subnetPrefixes"][subnet]
                    self.assertFalse(schema.is_valid(invalid))
            field = document["properties"]["network"]["properties"]["apimMonitorEventHubNamespace"]
            validator = jsonschema.Draft202012Validator(field)
            for value in ("aaaaa1", "a" * 50, "synthetic-monitor"):
                self.assertTrue(validator.is_valid(value))
            for value in (None, "", "a" * 51, "*", "synthetic-monitor\n", "test.example.com", "a-label-"):
                self.assertFalse(validator.is_valid(value))
        for missing in ("network", "addressSpaces", "subnetPrefixes"):
            value = copy.deepcopy(parameters)
            del (value if missing == "network" else value["network"])[missing]
            with self.subTest(missing=missing):
                self.assertFalse(params_validator.is_valid(value))
        for group, fields in (("network", NETWORK_INPUTS), ("firewall", FIREWALL_INPUTS),
                              ("monitoring", {"auditAllowedIpAddresses": []})):
            for key in fields:
                value = copy.deepcopy(options)
                target = value["network"]["firewall"] if group == "firewall" else value[group]
                target[key] = copy.deepcopy(fields[key])
                with self.subTest(group=group, key=key):
                    self.assertFalse(options_validator.is_valid(value))
        for owner, document, validator in (("params", parameters, params_validator),
                                            ("config", options, options_validator)):
            for path in [("network", "firewall", key) for key in FIREWALL_INPUTS] + [("monitoring", "auditAllowedIpAddresses")]:
                value = copy.deepcopy(document)
                target = value
                for key in path[:-1]:
                    target = target.setdefault(key, {})
                target[path[-1]] = []
                with self.subTest(owner=owner, fixed=".".join(path)):
                    self.assertFalse(validator.is_valid(value))
            value = copy.deepcopy(document)
            value["network"].setdefault("firewall", {})["dnsServers"] = []
            with self.subTest(owner=owner, key="firewall.dnsServers"):
                self.assertFalse(validator.is_valid(value))


class NetworkArmExpression(ArmExpression):
    """既存のARM読取器を、実ネットワーク式の配列・UDF展開だけ拡張する。"""
    def __init__(self, expression, template, cache=None):
        super().__init__(expression)
        self.template = template
        self.cache = {} if cache is None else cache

    def resolve(self, value, parameters):
        if isinstance(value, dict):
            return {key: self.resolve(item, parameters) for key, item in value.items()}
        if isinstance(value, list):
            return [self.resolve(item, parameters) for item in value]
        if isinstance(value, str) and value.startswith("[") and value.endswith("]"):
            return NetworkArmExpression(value, self.template, self.cache).evaluate(parameters, 0)
        return value

    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[0] != "call":
            return super().evaluate(parameters, index, tree, bindings)
        _, name, arguments = tree
        if name == "endsWith":
            value, suffix = [self.evaluate(parameters, index, item, bindings) for item in arguments]
            return value.endswith(suffix)
        if name == "parameters":
            key = self.evaluate(parameters, index, arguments[0], bindings)
            default = self.template.get("parameters", {}).get(key, {})
            if key not in parameters and "defaultValue" in default:
                return self.resolve(default["defaultValue"], parameters)
        if name == "variables":
            key = self.evaluate(parameters, index, arguments[0], bindings)
            if key not in self.cache:
                self.cache[key] = self.resolve(self.template["variables"][key], parameters)
            return self.cache[key]
        if name.startswith("__bicep."):
            namespace, member = name.split(".", 1)
            function = next(item for item in self.template["functions"] if item["namespace"] == namespace)["members"][member]
            values = [self.evaluate(parameters, index, item, bindings) for item in arguments]
            supplied = dict(zip((item["name"] for item in function["parameters"]), values))
            return self.resolve(function["output"]["value"], supplied)
        if name == "null":
            return None
        if name == "resourceId":
            return "/mock/" + "/".join(str(self.evaluate(parameters, index, item, bindings)) for item in arguments)
        if name == "resourceInfo":
            symbol = self.evaluate(parameters, index, arguments[0], bindings)
            resource = self.template["resources"][symbol]
            return {"id": f"/mock/{resource['type']}/{self.resolve(resource['name'], parameters)}"}
        if name == "sub":
            left, right = (self.evaluate(parameters, index, value, bindings) for value in arguments)
            return left - right
        extra = {"length", "empty", "concat", "range", "map", "flatten", "union", "shallowMerge", "true", "false", "and", "string", "environment", "contains", "toLower", "replace"}
        if name not in extra:
            return super().evaluate(parameters, index, tree, bindings)
        values = [self.evaluate(parameters, index, item, bindings) for item in arguments]
        if name == "length": return len(values[0])
        if name == "empty": return not values[0]
        if name == "concat": return [item for group in values for item in group]
        if name == "range": return list(range(values[0], values[0] + values[1]))
        if name == "map": return [values[1](item) for item in values[0]]
        if name == "flatten": return [item for group in values[0] for item in group]
        if name == "true": return True
        if name == "false": return False
        if name == "and": return all(values)
        if name == "contains": return values[1] in values[0]
        if name == "toLower": return values[0].lower()
        if name == "replace": return values[0].replace(values[1], values[2])
        if name == "string": return str(values[0])
        # 公開Azureクラウドの既知suffixを合成する。実環境やAzure APIは読まない。
        if name == "environment": return {"suffixes": {"storage": "core.windows.net"}}
        if name == "shallowMerge": values = values[0]
        if name in ("union", "shallowMerge"):
            if isinstance(values[0], dict):
                return {key: value for group in values for key, value in group.items()}
            result = []
            for group in values:
                for item in group:
                    if item not in result: result.append(item)
            return result
        raise AssertionError("Unsupported network ARM function: " + name)


class ParameterIpCompiledNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {
            'network': compile_bicep('infra/modules/network/network.bicep'),
            'network-bindings': compile_bicep('infra/modules/network/network-bindings.bicep'),
            'portal-network-bindings': compile_bicep('infra/modules/network/portal-network-bindings.bicep'),
            'application-gateway': compile_bicep('infra/modules/ingress/application-gateway.bicep'),
        }

    def configuration(self):
        options, parameters = custom_documents()
        return build_bicep_configuration(normalize_configuration(load_documents(options, parameters)))

    def resolver(self, module, config):
        template = self.templates[module]
        subnets = config["network"]["subnetPrefixes"]
        management = ip_network(subnets["management"])
        audit = ip_network(subnets["relay"])
        private_endpoints = ip_network(subnets["pep"])
        parameters = {"config": config["network"], "location": config["location"], "resourcePrefix": "test-fixture", "subnetPrefixes": config["network"]["subnetPrefixes"],
            "bastionEnabled": config["management"]["accessMode"] == "bastion",
            "firewallTlsInspection": {"managedIdentityResourceId": "/synthetic/uami",
                                      "intermediateCaName": "fixture-ca",
                                      "intermediateCaSecretId": "https://fixture.example.com/secrets/ca"},
            "generatedApimServiceFqdns": config["generatedApimServiceFqdns"],
            "gatewayPublicHostName": config["gateway"]["publicHostName"],
            "portalPublicHostName": config["portal"]["publicHostName"],
            "foundryPrivateIps": ["10.70.1.4"], "keyVaultPrivateIps": ["10.70.1.5"],
            "apimKeyVaultPrivateIps": [str(private_endpoints[17])],
            "auditPlatformBlobPrivateIps": ["10.70.1.12"], "auditFoundryBlobPrivateIps": ["10.70.1.14"],
            "maintenanceBlobPrivateIps": [str(private_endpoints[20])],
            "auditPrivateIp": str(audit[4]), "eventHubPrivateIps": [str(private_endpoints[16])],
            "managementPrivateIp": str(management.network_address + 4), "firewallPublicIpAddress": "192.0.2.10",
            "apimPrivateIp": "10.70.2.68", "appGatewayPublicIpAddress": "198.51.100.10",
            "existingNetworkSecurityGroupNames": [],
            "nsgNames": {key: "nsg-test-fixture-" + suffix
                         for key, suffix in (("agw", "agw"), ("apim", "apim"), ("pep", "pep"),
                                             ("management", "management"), ("portal", "portal"), ("broker", "broker"),
                                             ("relay", "relay"), ("index", "index"))}}
        return NetworkArmExpression("[createObject()]", template), parameters

    def test_custom_vnet_address_spaces_and_subnets_are_in_compiled_arm(self):
        config = self.configuration()
        expression, parameters = self.resolver("network", config)
        template = self.templates["network"]
        properties = template["resources"]["vnet"]["properties"]
        address_spaces = expression.resolve(properties["addressSpace"], parameters)["addressPrefixes"]
        self.assertEqual(address_spaces, config["network"]["addressSpaces"])
        self.assertEqual(expression.resolve(properties["dhcpOptions"], parameters), {"dnsServers": []})
        declared = expression.resolve(properties["subnets"], parameters)
        subnets = {subnet["name"]: subnet["properties"] for subnet in declared}
        expected = (
            ("agw", "AppGatewaySubnet", "agw"),
            ("firewall", "AzureFirewallSubnet", None),
            ("apim", "ApiManagementSubnet", "apim"),
            ("pep", "PrivateEndpointSubnet", "pep"),
            ("management", "ManagementSubnet", "management"),
            ("portal", "PortalSubnet", "portal"),
            ("broker", "CredentialBrokerSubnet", "broker"),
            ("pii", "PiiMaskingSubnet", "pii"),
            ("acme", "CertificateJobSubnet", "acme"),
            ("relay", "AuditRelaySubnet", "relay"),
            ("index", "AuditIndexSubnet", "index"),
            ("inspection", "FirewallCaJobSubnet", "inspection"),
            ("bastion", "AzureBastionSubnet", "bastion"),
            ("build", "BuildWorkerSubnet", "build"),
        )
        self.assertEqual(len(declared), len(expected))
        self.assertEqual(set(subnets), {name for _, name, _ in expected})
        subnet_ids = expression.resolve(template["outputs"]["subnetIds"]["value"], parameters)
        subnet_id_prefix = "/mock/Microsoft.Network/virtualNetworks/subnets/vnet-test-fixture/"
        expected_ids = {role: subnet_id_prefix + name for role, name, _ in expected}
        expected_ids["bastion"] = "/mock/Microsoft.Network/virtualNetworks/vnet-test-fixture/subnets/AzureBastionSubnet"
        self.assertEqual(subnet_ids, expected_ids)
        firewall_ip_configuration = template["resources"]["firewall"]["properties"]["ipConfigurations"][0]
        firewall_subnet = firewall_ip_configuration["properties"]["subnet"]["id"]
        self.assertEqual(expression.resolve(firewall_subnet, parameters), subnet_ids["firewall"])
        for role, name, suffix in expected:
            with self.subTest(role=role):
                subnet = subnets[name]
                self.assertEqual(subnet["addressPrefix"], config["network"]["subnetPrefixes"][role])
                if suffix is None:
                    self.assertNotIn("networkSecurityGroup", subnet)
                else:
                    self.assertEqual(subnet["networkSecurityGroup"]["id"],
                                     "/mock/Microsoft.Network/networkSecurityGroups/nsg-test-fixture-" + suffix)
                if role in ("firewall", "pep", "bastion"):
                    self.assertNotIn("routeTable", subnet)
                else:
                    self.assertEqual(subnet["routeTable"]["id"],
                                     "/mock/Microsoft.Network/routeTables/rt-test-fixture-" + suffix)
                if role in ("portal", "broker", "acme", "relay", "index", "inspection", "pii"):
                    self.assertEqual(subnet["delegations"][0]["properties"]["serviceName"],
                                     "Microsoft.App/environments")
        self.assertEqual(subnets["PrivateEndpointSubnet"]["privateEndpointNetworkPolicies"],
                         "NetworkSecurityGroupEnabled")
        # 第5区画の後半は将来の拡張に残す。
        _, reserved = ip_network(address_spaces[4]).subnets()
        self.assertEqual(reserved.prefixlen, 25)
        self.assertFalse(any(reserved.overlaps(ip_network(subnet["addressPrefix"]))
                             for subnet in subnets.values()))

    def test_firewall_and_its_public_ip_default_to_azure_zone_allocation(self):
        config = self.configuration()
        resources = self.templates["network"]["resources"]
        for supplied, expected in (([], None), (["2"], ["2"])):
            with self.subTest(zones=supplied):
                config["network"]["firewall"]["zones"] = supplied
                expression, parameters = self.resolver("network", config)
                firewall = resources["firewall"]
                self.assertIn("firewallPublicIp", firewall["dependsOn"])
                for name in ("firewall", "firewallPublicIp"):
                    self.assertEqual(expression.resolve(resources[name]["zones"], parameters), expected)

    def test_gateway_and_its_public_ip_use_azure_zone_allocation_unless_selected(self):
        config = self.configuration()
        network = self.templates["network"]["resources"]
        gateway_template = self.templates["application-gateway"]
        gateway, = (resource for resource in gateway_template["resources"]
                    if resource["type"] == "Microsoft.Network/applicationGateways")
        gateway_expression = NetworkArmExpression("[createObject()]", gateway_template)
        selected_zones = ["1", "2"]
        for zones, expected in (([], None), (selected_zones, selected_zones)):
            with self.subTest(zones=zones):
                config["network"]["appGatewayZones"] = zones
                network_expression, parameters = self.resolver("network", config)
                self.assertEqual(network_expression.resolve(network["appGatewayPublicIp"]["zones"], parameters),
                                 expected)
                self.assertEqual(gateway_expression.resolve(gateway["zones"], {"zones": zones}), expected)

    def test_portal_delegation_links_the_subnet_to_the_firewall_egress_route(self):
        config = self.configuration()
        expression, parameters = self.resolver("network", config)
        resources = self.templates["network"]["resources"]
        subnets = expression.resolve(resources["vnet"]["properties"]["subnets"], parameters)
        self.assertEqual(len(subnets), len(config["network"]["subnetPrefixes"]))
        portal = next(item["properties"] for item in subnets if item["name"] == "PortalSubnet")
        self.assertEqual(portal["addressPrefix"], config["network"]["subnetPrefixes"]["portal"])
        self.assertEqual(portal["delegations"][0]["properties"]["serviceName"], "Microsoft.App/environments")
        self.assertIs(portal["defaultOutboundAccess"], False)
        self.assertEqual(portal["routeTable"]["id"], "/mock/Microsoft.Network/routeTables/rt-test-fixture-portal")
        self.assertIs(resources["portalRouteTable"]["properties"]["disableBgpRoutePropagation"], True)

        routes = resources["portalRoutes"]
        self.assertIn("firewall", routes["dependsOn"])
        self.assertIn("portalRouteTable", routes["dependsOn"])
        self.assertEqual(expression.resolve(routes["properties"]["addressPrefix"], parameters), "0.0.0.0/0")
        self.assertEqual(routes["properties"]["nextHopType"], "VirtualAppliance")
        self.assertEqual(routes["properties"]["nextHopIpAddress"],
                         "[reference('firewall').ipConfigurations[0].properties.privateIPAddress]")

    def test_custom_cidrs_and_allocated_ips_feed_static_and_dynamic_nsg_rules(self):
        config = self.configuration()
        expression, parameters = self.resolver("network", config)
        static = expression.resolve("[variables('staticNsgRules')]", parameters)
        rules = {(entry["nsgIndex"], entry["rule"]["name"]): entry["rule"]["properties"] for entry in static}
        for name, priority, port in (("allow-client-http-ingress", 121, "80"),
                                     ("allow-client-https-ingress", 122, "443")):
            with self.subTest(rule=name):
                rule = rules[0, name]
                self.assertEqual(rule["sourceAddressPrefix"], "0.0.0.0/0")
                self.assertEqual(rule["destinationAddressPrefix"], "10.70.0.0/24")
                self.assertEqual((rule["priority"], rule["destinationPortRange"]), (priority, port))
        self.assertEqual(rules[1, "allow-relay-https-ingress"]["sourceAddressPrefix"], config["network"]["subnetPrefixes"]["relay"])
        self.assertEqual(rules[1, "allow-relay-https-ingress"]["destinationAddressPrefix"], "10.70.2.64/26")
        self.assertNotIn((3, "allow-time-sync-egress"), rules)
        self.assertEqual(rules[1, "allow-time-sync-egress"]["sourceAddressPrefix"], "10.70.2.64/26")
        self.assertEqual(rules[1, "allow-time-sync-egress"]["destinationAddressPrefix"], "Internet")
        self.assertEqual(rules[1, "allow-time-sync-egress"]["priority"], 328)
        self.assertEqual(rules[4, "allow-firewall-https-ingress"]["destinationAddressPrefix"], config["network"]["subnetPrefixes"]["portal"])
        expression, parameters = self.resolver("network-bindings", config)
        entries = expression.resolve("[variables('dynamicRules')]", parameters)
        dynamic = {(entry["nsgIndex"], entry["rule"]["name"]): entry["rule"]["properties"] for entry in entries}
        self.assertEqual(dynamic[0, "allow-firewall-public-https-ingress"]["sourceAddressPrefix"], "192.0.2.10/32")
        self.assertEqual(dynamic[0, "allow-firewall-public-https-ingress"]["priority"], 120)
        self.assertEqual(dynamic[0, "allow-relay-https-egress"]["destinationAddressPrefix"], parameters["auditPrivateIp"] + "/32")
        self.assertEqual(dynamic[6, "allow-apim-https-egress"]["sourceAddressPrefix"], config["network"]["subnetPrefixes"]["relay"])
        self.assertEqual(dynamic[6, "allow-apim-https-egress"]["destinationAddressPrefix"], "10.70.2.68/32")
        self.assertEqual(dynamic[4, "allow-agw-https-egress"]["destinationAddressPrefix"], "198.51.100.10/32")

    def test_app_gateway_firewall_uses_only_the_two_https_backend_names(self):
        template = self.templates["portal-network-bindings"]
        collection = template["resources"]["ingressRules"]["properties"]["ruleCollections"]
        audit_host, portal_host = "relay.example.com", "portal-backend.example.com"
        gateway_subnet = "192.0.2.0/24"
        parameters = {"agwPrefix": gateway_subnet, "auditBackendHost": audit_host, "portalBackendHost": portal_host}
        resolved, = NetworkArmExpression("[createObject()]", template).resolve(collection, parameters)
        self.assertEqual(resolved["action"], {"type": "Allow"})
        self.assertEqual(resolved["rules"], [
            {"name": name, "ruleType": "ApplicationRule", "sourceAddresses": [gateway_subnet],
             "protocols": [{"protocolType": "Https", "port": 443}], "targetFqdns": [host], "terminateTLS": True}
            for name, host in (("allow-agw-relay-https", audit_host), ("allow-agw-portal-https", portal_host))
        ])

    def test_platform_certificate_update_and_diagnostics_egress_match_the_required_scope(self):
        config = self.configuration()
        expression, supplied = self.resolver("network", config)
        properties = self.templates["network"]["resources"]["egressRules"]["properties"]
        collections = expression.resolve(properties, supplied)["ruleCollections"]
        https = [{"protocolType": "Https", "port": 443}]
        http_and_https = [{"protocolType": "Http", "port": 80}, *https]
        certificate_hosts = [
            "mscrl.microsoft.com", "crl.microsoft.com", "oneocsp.microsoft.com",
            "cacerts.digicert.com", "crl3.digicert.com", "csp.digicert.com", "issuer.pki.azure.com",
        ]
        cases = (
            ("allow-apim-egress", "apim", 200, {
                "allow-apim-certificate-validation": (certificate_hosts, http_and_https),
                "allow-apim-windows-update": ([
                    "*.update.microsoft.com", "*.ctldl.windowsupdate.com", "ctldl.windowsupdate.com",
                    "download.windowsupdate.com", "*.windowsupdate.com", "*.delivery.mp.microsoft.com",
                ], http_and_https),
                "allow-apim-microsoft-redirect": (["go.microsoft.com"], http_and_https),
                "allow-apim-monitor-ingestion": (["gcs.prod.warm.ingestion.monitoring.azure.com"], https),
                "allow-apim-platform-diagnostics": ([
                    "azurewatsonanalysis-prod.core.windows.net", "*.data.microsoft.com",
                    "azureprofiler.trafficmanager.net", "shavamanifestazurecdnprod1.azureedge.net",
                    "shavamanifestcdnprod1.azureedge.net",
                ], https),
                "allow-apim-windows-defender": (["wdcp.microsoft.com", "wdcpalt.microsoft.com"], https),
                "allow-apim-portal-diagnostics": (["dc.services.visualstudio.com"], https),
            }),
            ("allow-management-egress", "management", 210, {
                "allow-management-certificate-validation": (certificate_hosts, http_and_https),
                "allow-management-azure-cli-installer": (["aka.ms", "azcliprod.blob.core.windows.net"], https),
            }),
            ("allow-build-egress", "build", 220, {
                "allow-build-ubuntu-packages": ([
                    "azure.archive.ubuntu.com", "archive.ubuntu.com", "security.ubuntu.com", "packages.microsoft.com",
                ], http_and_https),
            }),
        )
        for collection_name, subnet, priority, rules in cases:
            collection, = [entry for entry in collections if entry["name"] == collection_name]
            with self.subTest(collection=collection_name):
                self.assertEqual(collection["priority"], priority)
                self.assertEqual(collection["action"], {"type": "Allow"})
            for name, (hosts, protocols) in rules.items():
                with self.subTest(rule=name):
                    rule, = [entry for entry in collection["rules"] if entry["name"] == name]
                    self.assertEqual(rule["ruleType"], "ApplicationRule")
                    self.assertEqual(rule["sourceAddresses"], [config["network"]["subnetPrefixes"][subnet]])
                    self.assertCountEqual(rule["targetFqdns"], hosts)
                    self.assertCountEqual(rule["protocols"], protocols)
                    self.assertIs(rule["terminateTLS"], False)

    def test_apim_monitor_eventhub_is_an_optional_exact_https_rule(self):
        def egress(namespace):
            options, params = custom_documents()
            if namespace is not None:
                params["network"]["apimMonitorEventHubNamespace"] = namespace
            config = build_bicep_configuration(normalize_configuration(load_documents(options, params)))
            expression, supplied = self.resolver("network", config)
            props = self.templates["network"]["resources"]["egressRules"]["properties"]
            return expression.resolve(props, supplied), config["network"]["subnetPrefixes"]["apim"]

        baseline, _ = egress(None)
        for namespace in ("synthetic-monitor", "synthetic-rotated"):
            with self.subTest(namespace=namespace):
                actual, source = egress(namespace)
                apim, = [c for c in actual["ruleCollections"] if c["name"] == "allow-apim-egress"]
                rule, = [r for r in apim["rules"] if r["name"] == "allow-apim-monitor-eventhub"]
                self.assertEqual(rule, {
                    "name": "allow-apim-monitor-eventhub", "ruleType": "ApplicationRule",
                    "sourceAddresses": [source], "protocols": [{"protocolType": "Https", "port": 443}],
                    "targetFqdns": [f"{namespace}.servicebus.windows.net"], "terminateTLS": False,
                })
                apim["rules"].remove(rule)
                self.assertEqual(actual, baseline)

    def test_fixed_dns_and_time_dependencies_are_implemented_without_config_inputs(self):
        options, parameters = custom_documents()
        config = build_bicep_configuration(normalize_configuration(load_documents(options, parameters)))
        expression, supplied = self.resolver("network", config)
        resources = self.templates["network"]["resources"]
        self.assertEqual(expression.resolve(resources["vnet"]["properties"]["dhcpOptions"], supplied),
                         {"dnsServers": []})
        static = expression.resolve("[variables('staticNsgRules')]", supplied)
        self.assertFalse(any("dns" in entry["rule"]["name"] for entry in static))
        firewall = expression.resolve(resources["initialFirewallPolicy"]["properties"], supplied)
        self.assertEqual(firewall["dnsSettings"], {"enableProxy": True, "servers": []})
        collections = expression.resolve(resources["platformRules"]["properties"], supplied)["ruleCollections"]
        rules = {rule["name"]: rule for collection in collections for rule in collection["rules"]}
        self.assertNotIn("allow-management-ntp", rules)
        self.assertEqual(rules["allow-apim-ntp"]["sourceAddresses"], ["10.70.2.64/26"])
        self.assertEqual(rules["allow-apim-ntp"]["destinationPorts"], ["123"])
        self.assertEqual(rules["allow-apim-ntp"]["ipProtocols"], ["UDP"])
        self.assertEqual(rules["allow-apim-ntp"]["destinationAddresses"], ["*"])
        self.assertNotIn("destinationFqdns", rules["allow-apim-ntp"])

    def test_firewall_arm_keeps_config_sku_and_constructed_vnet_ranges_together(self):
        config = self.configuration()
        expression, parameters = self.resolver("network", config)
        resources = self.templates["network"]["resources"]
        firewall = expression.resolve(resources["initialFirewallPolicy"]["properties"], parameters)
        self.assertEqual(firewall["sku"]["tier"], "Premium")
        self.assertEqual(firewall["dnsSettings"]["servers"], [])
        self.assertEqual(firewall["snat"]["privateRanges"], ["IANAPrivateRanges", *config["network"]["addressSpaces"]])
        self.assertEqual(firewall["intrusionDetection"]["configuration"]["privateRanges"],
                         config["network"]["generatedIdpsPrivateRanges"])
        self.assertEqual(firewall["intrusionDetection"]["configuration"]["bypassTrafficSettings"], config["network"]["firewall"]["bypassTrafficSettings"])

    def test_approved_service_rules_match_public_endpoints_and_generated_backends(self):
        fixed_management = {
            "management.azure.com", "cdn.oneget.org", "cdn.powershellgallery.com",
            "*.powershellgallery.com", "go.microsoft.com", "aka.ms",
        }
        for prefix in ("10.70", "10.80"):
            for directory in ("production", "staging"):
                for generated in ([], ["backend.example.com"], ["oneocsp.microsoft.com", "backend.example.com"]):
                    config = self.configuration()
                    config["network"]["subnetPrefixes"] = {
                        key: value.replace("10.70.", prefix + ".")
                        for key, value in config["network"]["subnetPrefixes"].items()}
                    config["certificate"]["directory"] = directory
                    config["generatedApimServiceFqdns"] = generated
                    expression, parameters = self.resolver("network", config)
                    resource = self.templates["network"]["resources"]["egressRules"]
                    self.assertNotIn("condition", resource)
                    self.assertEqual(resource["properties"]["priority"], 400)
                    collections = expression.resolve(resource["properties"], parameters)["ruleCollections"]
                    by_collection = {collection["name"]: collection for collection in collections}
                    with self.subTest(prefix=prefix, directory=directory, generated=generated):
                        apim = by_collection["allow-apim-egress"]
                        management = by_collection["allow-management-egress"]
                        self.assertEqual(apim["priority"], 200)
                        self.assertEqual(management["priority"], 210)
                        for collection in (apim, management):
                            self.assertEqual(collection["action"], {"type": "Allow"})
                            self.assertEqual(collection["ruleCollectionType"], "FirewallPolicyFilterRuleCollection")
                        apim_rule, = [rule for rule in apim["rules"] if rule["name"] == "allow-apim-approved-services"]
                        management_rule, = [rule for rule in management["rules"] if rule["name"] == "allow-management-approved-services"]
                        for rule, source in ((apim_rule, config["network"]["subnetPrefixes"]["apim"]),
                                             (management_rule, config["network"]["subnetPrefixes"]["management"])):
                            self.assertEqual(rule["ruleType"], "ApplicationRule")
                            self.assertEqual(rule["sourceAddresses"], [source])
                            self.assertEqual(rule["protocols"], [{"protocolType": "Https", "port": 443}])
                            self.assertIs(rule["terminateTLS"], False)
                            self.assertNotIn("condition", rule)
                            self.assertTrue(rule["targetFqdns"])
                        expected_apim = {"oneocsp.microsoft.com", *generated}
                        self.assertEqual(set(apim_rule["targetFqdns"]), expected_apim)
                        self.assertEqual(len(apim_rule["targetFqdns"]), len(expected_apim))
                        certificate, = [rule for rule in apim["rules"] if rule["name"] == "allow-apim-certificate-validation"]
                        anchor = (config["network"]["subnetPrefixes"]["apim"], "oneocsp.microsoft.com", "Https", 443, False)
                        certificate_tuples = {(source, host, protocol["protocolType"], protocol["port"], certificate["terminateTLS"])
                                              for source in certificate["sourceAddresses"] for host in certificate["targetFqdns"]
                                              for protocol in certificate["protocols"]}
                        self.assertIn(anchor, certificate_tuples)
                        expected_management = fixed_management | {config["gateway"]["publicHostName"], config["portal"]["publicHostName"]}
                        self.assertEqual(set(management_rule["targetFqdns"]), expected_management)
                        self.assertEqual(len(management_rule["targetFqdns"]), len(expected_management))

    def test_static_and_dynamic_appgw_allow_children_are_unconditional(self):
        """IP確定前後の両段階で、固定規則が子リソースとして更新される。"""
        config = self.configuration()
        for module, collection, resource_name, rule_name in (
            ("network", "staticNsgRules", "staticSecurityRules", "allow-client-http-ingress"),
            ("network", "staticNsgRules", "staticSecurityRules", "allow-client-https-ingress"),
            ("network-bindings", "dynamicRules", "dynamicSecurityRules", "allow-firewall-public-https-ingress"),
        ):
            expression, supplied = self.resolver(module, config)
            entries = expression.resolve("[variables('" + collection + "')]", supplied)
            matches = [(index, entry["rule"]) for index, entry in enumerate(entries)
                       if entry["nsgIndex"] == 0 and entry["rule"]["name"] == rule_name]
            with self.subTest(module=module, rule=rule_name):
                self.assertEqual(len(matches), 1)
                index, rule = matches[0]
                self.assertEqual(rule["properties"]["access"], "Allow")
                child = self.templates[module]["resources"][resource_name]
                self.assertEqual(child["type"], "Microsoft.Network/networkSecurityGroups/securityRules")
                self.assertNotIn("condition", child)
                self.assertEqual(expression.resolve(child["copy"]["count"], supplied), len(entries))
                child_name = NetworkArmExpression(child["name"], self.templates[module]).evaluate(supplied, index)
                self.assertEqual(child_name, "nsg-test-fixture-agw/" + rule_name)


if __name__ == "__main__":
    unittest.main()
