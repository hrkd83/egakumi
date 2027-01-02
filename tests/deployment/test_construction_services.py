"""合成 ARM 応答で初期構築の IP 許可と撤去を照合する。"""
from copy import deepcopy
from ipaddress import IPv4Network
import unittest
from unittest.mock import patch

from deployment.arm_response import DeploymentError
from deployment.helpers import construction_services as access
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_SUFFIXES, foundry_account_ids
from deployment.helpers.log_privacy import resource_ids

IP = "192.0.2.23"
LANGUAGE = "foundry-language"
AUDIT = "audit-blob"


class ConstructionServicesTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "environmentName": "test", "productName": "sample",
            "resourceStem": "test-sample", "resourceGroupNames": {
                "svc": "rg-example-svc", "monitor": "rg-example-monitor", "maint": "rg-example-maint"},
            "location": "eastus2", "foundryLocations": {**dict.fromkeys(FOUNDRY_ACCOUNT_SUFFIXES, "eastus"),
                                                       "foundryAudio": "japaneast"},
        }
        self.resources = {}
        for key, identifier in foundry_account_ids(self.config).items():
            self.add_resource(identifier, self.config["foundryLocations"][key], audit=False)
        self.add_resource(resource_ids(self.config)["storage"], self.config["location"], audit=True)
        self.changes = []
        self.pending = []
        self.result = 200

    def add_resource(self, identifier, location, *, audit):
        self.resources[identifier] = {
            "id": identifier, "type": identifier.split("/providers/")[1].rsplit("/", 1)[0],
            "location": location, "etag": "synthetic-version", "kind": "StorageV2" if audit else "AIServices",
            "sku": {"name": "Standard_LRS" if audit else "S0"},
            "tags": {"azd-env-name": "test", "azd-product": "sample", "module": "monitor" if audit else "svc"},
            "properties": {
                "provisioningState": "Succeeded", "publicNetworkAccess": "Enabled" if audit else "Disabled",
                "privateEndpointConnections": [{"id": "<PRIVATE_ENDPOINT_CONNECTION_ID>"}],
                "networkAcls": {"defaultAction": "Deny", "bypass": "AzureServices" if audit else "None",
                                "ipRules": [], "virtualNetworkRules": []},
                **({"allowBlobPublicAccess": False, "supportsHttpsTrafficOnly": True, "allowSharedKeyAccess": True}
                   if audit else {"disableLocalAuth": True}),
            },
        }

    def request(self, method, path, body=None, headers=None):
        identifier, version = path.split("?api-version=")
        resource = self.resources[identifier]
        storage = resource["kind"] == "StorageV2"
        audit = resource["tags"].get("module") == "monitor"
        self.assertEqual(version, "2023-05-01" if storage else "2025-06-01")
        if method == "GET":
            result = deepcopy(resource)
            if self.changes and self.pending:
                result["properties"]["provisioningState"] = self.pending.pop(0)
            return {"statusCode": 200, "body": result}
        self.assertEqual(method, "PATCH")
        self.assertEqual(headers, {"If-Match": "synthetic-version"})
        self.assertEqual(set(body), {"properties"})
        self.assertEqual(set(body["properties"]), {"networkAcls"} if audit else {"networkAcls", "publicNetworkAccess"})
        self.changes.append(identifier)
        if self.result in (200, 202):
            resource["properties"].update(body["properties"])
        return {"statusCode": self.result}

    def test_selection_is_limited_to_four_accounts_and_the_platform_archive(self):
        self.assertEqual(access.SERVICES, (LANGUAGE, "foundry-audio", "foundry-creative", "foundry-workflow", AUDIT))
        self.assertEqual({access.resource_id(self.config, name) for name in access.SERVICES}, set(self.resources))
        for name in ("foundry-document", "vault", "sql", "unknown"):
            with self.subTest(service=name), self.assertRaises(ValueError):
                access.open_service(self.config, self, name, IP)
        self.assertFalse(self.changes)

    def test_idempotent_open_close_only_patch_the_requested_account_network(self):
        for service in access.SERVICES:
            with self.subTest(service=service):
                original = deepcopy(self.resources)
                identifier = access.resource_id(self.config, service)
                self.changes.clear()
                self.assertEqual(access.inspect_service(self.config, self, service, None), "closed")
                access.close_service(self.config, self, service, IP)
                self.assertFalse(self.changes)
                access.open_service(self.config, self, service, IP)
                access.open_service(self.config, self, service, IP)
                self.assertEqual(access.inspect_service(self.config, self, service, IP), "open")
                with self.assertRaises(ValueError):
                    access.inspect_service(self.config, self, service, None)
                self.assertEqual(self.changes, [identifier])
                props = self.resources[identifier]["properties"]
                self.assertEqual(props["publicNetworkAccess"], "Enabled")
                self.assertEqual(props["networkAcls"], {
                    "defaultAction": "Deny", "bypass": "AzureServices" if service == AUDIT else "None",
                    "ipRules": [{"value": IP, "action": "Allow"}] if service == AUDIT else [{"value": IP}],
                    "virtualNetworkRules": [],
                })
                props["networkAcls"]["ipRules"] = [{"value": IP + "/32"}]
                with self.assertRaises(ValueError):
                    access.close_service(self.config, self, service, "192.0.2.24")
                access.close_service(self.config, self, service, IP)
                access.close_service(self.config, self, service, IP)
                self.assertEqual(self.changes, [identifier, identifier])
                self.assertEqual(self.resources, original)

    def add_maintenance(self):
        identifier = ("/subscriptions/<AZURE_SUBSCRIPTION_ID>/resourceGroups/rg-example-maint/providers/"
                      "Microsoft.Storage/storageAccounts/sttestsampleops")
        self.assertEqual(access.resource_id(self.config, access.MAINTENANCE), identifier)
        self.add_resource(identifier, self.config["location"], audit=True)
        item = self.resources[identifier]
        item["tags"]["module"] = "maint"
        props = item["properties"]
        props.update(publicNetworkAccess="Disabled", allowSharedKeyAccess=False, minimumTlsVersion="TLS1_2")
        props["networkAcls"]["bypass"] = "None"
        return item

    def test_storage_empty_ipv6_and_existing_scanner_are_preserved(self):
        self.config["tenantId"] = "<ENTRA_TENANT_ID>"
        path = "/subscriptions/<AZURE_SUBSCRIPTION_ID>/providers/Microsoft.Security/dataScanners/scanner-example"
        scanner = {"tenantId": self.config["tenantId"], "resourceId": path}
        audit = self.resources[access.resource_id(self.config, AUDIT)]
        for service, account in ((AUDIT, audit), (access.MAINTENANCE, self.add_maintenance())):
            props = account["properties"]
            props["networkAcls"]["ipv6Rules"] = []
            props["networkAcls"]["resourceAccessRules"] = [scanner]
            self.assertEqual(access.inspect_service(self.config, self, service, None), "closed")
            for operation in (access.open_service, access.close_service):
                operation(self.config, self, service, IP)
                self.assertEqual(props["networkAcls"]["resourceAccessRules"], [scanner])
            self.assertEqual(props["publicNetworkAccess"], "Enabled" if service == AUDIT else "Disabled")
            self.assertEqual(props["networkAcls"]["bypass"], "AzureServices" if service == AUDIT else "None")
            self.assertEqual(props["networkAcls"]["ipRules"], [])
        self.changes.clear()
        for service in (AUDIT, access.MAINTENANCE, LANGUAGE):
            acl = self.resources[access.resource_id(self.config, service)]["properties"]["networkAcls"]
            invalid = [dict(ipv6Rules=[{"value": "2001:db8::1"}]), dict(otherRules=[]),
                       dict(resourceAccessRules=[scanner, scanner]),
                       dict(resourceAccessRules=[dict(scanner, tenantId="<OTHER_TENANT_ID>")]),
                       dict(resourceAccessRules=[dict(scanner, extra="unexpected")])]
            for target in (path.replace("SUBSCRIPTION", "OTHER"), path + "/child", path + "*",
                           path.replace("dataScanners", "other"), path.rsplit("/", 1)[0] + "/"):
                invalid.append(dict(resourceAccessRules=[dict(scanner, resourceId=target)]))
            if service == LANGUAGE:
                invalid.append(dict(resourceAccessRules=[scanner]))
            for change in invalid:
                with self.subTest(service=service, change=change), patch.dict(acl, change), self.assertRaises(ValueError):
                    access.open_service(self.config, self, service, IP)
        self.assertFalse(self.changes)

    def test_storage_scanner_change_in_open_or_close_readback_is_not_success(self):
        self.config["tenantId"] = "<ENTRA_TENANT_ID>"
        scanner = {
            "tenantId": self.config["tenantId"],
            "resourceId": "/subscriptions/<AZURE_SUBSCRIPTION_ID>/providers/Microsoft.Security/dataScanners/scanner-example",
        }
        request = self.request

        def change_rule(method, *args, **kwargs):
            result = request(method, *args, **kwargs)
            if method == "PATCH":
                props["networkAcls"]["resourceAccessRules"] = changed
            return result

        self.add_maintenance()
        for service in (AUDIT, access.MAINTENANCE):
            props = self.resources[access.resource_id(self.config, service)]["properties"]
            for changed in ([], [dict(scanner, resourceId=scanner["resourceId"] + "-other")]):
                for operation in (access.open_service, access.close_service):
                    props["networkAcls"]["resourceAccessRules"] = [scanner]
                    with self.subTest(service=service, operation=operation.__name__, changed=changed), \
                            patch.object(self, "request", side_effect=change_rule), \
                            self.assertRaisesRegex(ValueError, "resource access"):
                        operation(self.config, self, service, IP)

    def test_final_handoff_uses_the_private_account_and_preserves_entra_only_access(self):
        service = access.MAINTENANCE
        self.assertNotIn(service, access.SERVICES)
        item = self.add_maintenance()
        identifier = item["id"]
        props = item["properties"]
        baseline = deepcopy(item)
        for drift in ({"allowSharedKeyAccess": True}, {"minimumTlsVersion": "TLS1_0"}):
            with self.subTest(field=list(drift)), patch.dict(props, drift), self.assertRaises(ValueError):
                access.open_service(self.config, self, service, IP)
        self.assertFalse(self.changes)
        access.open_service(self.config, self, service, IP)
        self.assertEqual(props["publicNetworkAccess"], "Enabled")
        self.assertEqual(props["networkAcls"], {
            "defaultAction": "Deny", "bypass": "None", "virtualNetworkRules": [],
            "ipRules": [{"value": IP, "action": "Allow"}]})
        self.assertFalse(props["allowSharedKeyAccess"])
        access.close_service(self.config, self, service, IP)
        self.assertEqual(self.changes, [identifier, identifier])
        self.assertEqual(item, baseline)

    def test_all_approved_addresses_are_applied_once_and_matched_in_any_order(self):
        self.add_maintenance()
        hosts = [IP, "198.51.100.5", "203.0.113.17"]
        for service in (*access.SERVICES, access.MAINTENANCE):
            with self.subTest(service=service):
                self.changes.clear()
                identifier = access.resource_id(self.config, service)
                baseline = deepcopy(self.resources)
                access.open_service(self.config, self, service, hosts)
                rules = self.resources[identifier]["properties"]["networkAcls"]["ipRules"]
                action = {"action": "Allow"} if service in (AUDIT, access.MAINTENANCE) else {}
                self.assertEqual(rules, [{"value": host, **action} for host in hosts])
                rules.reverse()
                rules[0] = {"value": hosts[-1] + "/32"}
                self.assertEqual(access.inspect_service(self.config, self, service, hosts), "open")
                access.open_service(self.config, self, service, hosts[1:] + hosts[:1])
                self.assertEqual(self.changes, [identifier])
                access.close_service(self.config, self, service, hosts[::-1])
                self.assertEqual(self.changes, [identifier, identifier])
                self.assertEqual(self.resources, baseline)

    def test_one_and_one_hundred_addresses_work_and_invalid_lists_are_rejected(self):
        hosts = [f"192.0.2.{index}" for index in range(1, 101)]
        for invalid in ([], [IP, IP], [IP, None], [IP, {}], [IP, IP + "/32"], [IP, "192.0.2.0/24"],
                        ["192.0.2.0/31", "192.0.2.1"], ["198.51.100.0/25", "198.51.100.64/26"],
                        ["198.51.100.0/24", "198.51.100.0/24"], ["192.0.2.0/28", "192.0.2.0/27"],
                        [IP, "2001:db8::1"], (IP,), hosts + ["192.0.2.101"]):
            for operation in (access.inspect_service, access.open_service, access.close_service):
                with self.subTest(operation=operation, size=len(invalid)), self.assertRaises(ValueError):
                    operation(self.config, self, LANGUAGE, invalid)
        self.assertFalse(self.changes)
        access.open_service(self.config, self, LANGUAGE, [IP])
        access.close_service(self.config, self, LANGUAGE, IP)
        access.open_service(self.config, self, AUDIT, hosts)
        self.assertEqual(access.inspect_service(self.config, self, AUDIT, hosts[::-1]), "open")
        access.close_service(self.config, self, AUDIT, hosts)
        self.assertEqual(len(self.changes), 4)

    def test_mixed_cidrs_preserve_ranges_and_expand_only_the_two_smallest_prefixes(self):
        self.add_maintenance()
        approved = ["192.0.2.0/24", "198.51.100.0/30", "198.51.100.4/31", "198.51.100.6/32", "203.0.113.7"]
        expected = ["192.0.2.0/24", "198.51.100.0/30", "198.51.100.4", "198.51.100.5", "198.51.100.6", "203.0.113.7"]
        self.assertEqual(access.source_networks(approved), [IPv4Network(value) for value in approved])
        self.assertEqual(access.source_networks(IP), [IPv4Network(IP + "/32")])
        for service in (*access.SERVICES, access.MAINTENANCE):
            with self.subTest(service=service):
                self.changes.clear()
                identifier = access.resource_id(self.config, service)
                baseline = deepcopy(self.resources)
                access.open_service(self.config, self, service, approved)
                rules = self.resources[identifier]["properties"]["networkAcls"]["ipRules"]
                action = {"action": "Allow"} if service in (AUDIT, access.MAINTENANCE) else {}
                self.assertEqual(rules, [{"value": value, **action} for value in expected])
                rules[2]["value"] += "/32"
                rules.reverse()
                self.assertEqual(access.inspect_service(self.config, self, service, approved), "open")
                access.open_service(self.config, self, service, approved[::-1])
                access.close_service(self.config, self, service, approved[::-1])
                self.assertEqual(self.changes, [identifier, identifier])
                self.assertEqual(self.resources, baseline)

    def test_one_hundred_pairs_are_verified_as_two_hundred_distinct_rules(self):
        approved = [f"192.0.2.{index}/31" for index in range(0, 200, 2)]
        identifier = access.resource_id(self.config, AUDIT)
        access.open_service(self.config, self, AUDIT, approved)
        rules = self.resources[identifier]["properties"]["networkAcls"]["ipRules"]
        self.assertEqual([rule["value"] for rule in rules], [f"192.0.2.{index}" for index in range(200)])
        access.close_service(self.config, self, AUDIT, approved[::-1])
        self.assertEqual(self.changes, [identifier, identifier])

    def test_foundry_limit_is_checked_after_expansion_before_any_change(self):
        approved = [f"192.0.2.{index}/31" for index in range(0, 100, 2)]
        larger = [*approved, "198.51.100.1"]
        access.validate_selection(("sql", LANGUAGE, AUDIT), approved)
        access.validate_selection(("sql", AUDIT, access.MAINTENANCE), larger)
        with self.assertRaisesRegex(ValueError, "100 IP network rules"):
            access.validate_selection(("sql", LANGUAGE, AUDIT), larger)
        with self.assertRaisesRegex(ValueError, "100 IP network rules"):
            access.open_service(self.config, self, LANGUAGE, larger)
        self.assertFalse(self.changes)
        access.open_service(self.config, self, LANGUAGE, approved)
        identifier = access.resource_id(self.config, LANGUAGE)
        rules = self.resources[identifier]["properties"]["networkAcls"]["ipRules"]
        self.assertEqual(len(rules), 100)
        access.close_service(self.config, self, LANGUAGE, approved[::-1])
        self.assertEqual(self.changes, [identifier, identifier])

    def test_expanded_rules_must_match_before_closure(self):
        approved = ["192.0.2.0/30", "198.51.100.4/31"]
        identifier = access.resource_id(self.config, LANGUAGE)
        props = self.resources[identifier]["properties"]
        props["publicNetworkAccess"] = "Enabled"
        for values in (approved, ["192.0.2.0/30", "198.51.100.4"],
                       ["192.0.2.0/30", "198.51.100.4", "198.51.100.4/32"],
                       ["192.0.2.0/29", "198.51.100.4", "198.51.100.5"],
                       ["192.0.2.0/30/32", "198.51.100.4", "198.51.100.5"]):
            props["networkAcls"]["ipRules"] = [{"value": value} for value in values]
            with self.subTest(values=values), self.assertRaises(ValueError):
                access.close_service(self.config, self, LANGUAGE, approved)
        self.assertFalse(self.changes)

    def test_duplicate_partial_extra_and_foreign_azure_rules_stop_before_writes(self):
        hosts = [IP, "198.51.100.5"]
        first, second = ({"value": host} for host in hosts)
        self.add_maintenance()
        for service in (LANGUAGE, AUDIT, access.MAINTENANCE):
            props = self.resources[access.resource_id(self.config, service)]["properties"]
            props["publicNetworkAccess"] = "Enabled"
            for drift in ([first], [first, first], [first, {"value": IP + "/32"}], [first, second, first],
                          [first, {"value": "203.0.113.17"}], [first, {"value": "198.51.100.0/24"}],
                          [first, {**second, "action": "Deny"}], [first, {**second, "unexpected": True}],
                          [first, None], [first, {"value": 42}]):
                props["networkAcls"]["ipRules"] = drift
                for operation in (access.inspect_service, access.open_service, access.close_service):
                    with self.subTest(service=service, operation=operation, drift=drift), self.assertRaises(ValueError):
                        operation(self.config, self, service, hosts)
        self.assertFalse(self.changes)

    def test_invalid_single_ip_and_foreign_rules_do_not_write(self):
        from ipaddress import IPv4Network
        dotted_mask = IPv4Network("192.0.2.0/24").with_netmask
        for ip in (None, False, "192.0.2.1/24", "192.0.2.0/033", "192.0.2.0/024", dotted_mask,
                   "192.0.2.0/24/32", "192.0.2.1/31", "2001:db8::1", "bad"):
            with self.subTest(ip=ip), self.assertRaises(ValueError):
                access.open_service(self.config, self, LANGUAGE, ip)
        for service in (LANGUAGE, AUDIT):
            props = self.resources[access.resource_id(self.config, service)]["properties"]
            original = props["networkAcls"]
            for drift in ({"defaultAction": "Allow"}, {"bypass": "Logging"},
                          {"virtualNetworkRules": [{"id": "<SUBNET_ID>"}]}, {"resourceAccessRules": [{}]},
                          {"ipRules": [{"value": "192.0.2.0/24"}]},
                          {"ipRules": [{"value": IP}, {"value": "192.0.2.24"}]}):
                props["networkAcls"] = {**original, **drift}
                for operation in (access.open_service, access.close_service):
                    with self.subTest(service=service, field=list(drift)), self.assertRaises(ValueError):
                        operation(self.config, self, service, IP)
        self.assertFalse(self.changes)

    def test_wrong_owner_region_or_authentication_stops_before_write(self):
        for service in (LANGUAGE, AUDIT):
            item = self.resources[access.resource_id(self.config, service)]
            drift = {"allowBlobPublicAccess": True} if service == AUDIT else {"disableLocalAuth": False}
            for changes in ({"tags": {}}, {"location": "unknown"}, {"id": "unexpected"},
                            {"properties": {**item["properties"], **drift}}):
                with self.subTest(service=service, field=list(changes)), patch.dict(item, changes), self.assertRaises(ValueError):
                    access.open_service(self.config, self, service, IP)
        self.assertFalse(self.changes)

    @patch.object(access.time, "sleep")
    def test_async_readback_failure_and_recovery_do_not_resend_updates(self, sleep):
        self.result = 202
        self.pending = ["Updating", "Updating"]
        access.open_service(self.config, self, LANGUAGE, IP)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(len(self.changes), 1)
        self.pending = ["Failed"]
        with self.assertRaises(ValueError):
            access.close_service(self.config, self, LANGUAGE, IP)
        access.close_service(self.config, self, LANGUAGE, IP)
        self.assertEqual(len(self.changes), 2)
        self.result = 412
        with self.assertRaises(DeploymentError):
            access.open_service(self.config, self, LANGUAGE, IP)
        self.assertEqual(len(self.changes), 3)
        self.assertEqual(access.inspect_service(self.config, self, LANGUAGE, None), "closed")
