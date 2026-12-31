"""基盤の同名診断設定の保持と、書き込み前の転送範囲の検査を合成応答で確認する。"""
import copy
from pathlib import Path
import unittest
from unittest import mock

from tests.support.configuration_fixtures import fixture
from deployment.helpers.configuration import normalize_configuration, build_bicep_configuration
from deployment.helpers import diagnostics
from deployment.helpers.log_privacy import ARCHIVE_CONTAINERS, foundry_audit_collectors
from deployment import lifecycle

def configuration():
    """実ファイルの秘密を開かず、公開fixtureを通常の検証・構築変換へ通す。"""
    return build_bicep_configuration(normalize_configuration(fixture(), base_directory=Path("infra/config")))


class Directory:
    """診断metadataだけの固定GET応答を返し、未知の書込を拒否する。"""
    def __init__(self, config, existing=True):
        self.calls, self.values = [], {}
        desired = diagnostics.canonical_settings(config, "core", True)
        for key, item in desired.items():
            if existing and key != "activity":
                self.values[item["ownerId"].casefold()] = {"id": item["ownerId"], "type": item["ownerType"], "location": item["location"], "tags": {
                    "azd-product": config["productName"], "azd-env-name": config["environmentName"]}}
                if item["ownerId"] != item["parentId"]:
                    self.values[item["parentId"].casefold()] = {"id": item["parentId"], "type": item["parentType"]}
            if existing:
                self.values[item["id"].casefold()] = {"id": item["id"], "name": item["id"].rsplit("/", 1)[-1], "type": "Microsoft.Insights/diagnosticSettings", "properties": copy.deepcopy(item["properties"])}
        self.status = {}

    def request(self, method, path, body=None, headers=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        assert method == "GET", "No cloud mutation is permitted in diagnostic controls"
        identifier = path.split("?", 1)[0].casefold()
        assert not identifier.endswith("/diagnosticsettings"), "Only the named diagnostics are in scope"
        status = self.status.get(identifier, 200 if identifier in self.values else 404)
        return {"statusCode": status, "body": ({"error": {"code": "ResourceNotFound"}} if status == 404 else copy.deepcopy(self.values.get(identifier)))}


class FirewallCaDirectory(Directory):
    """作成済みの親と、別名の共通基盤診断設定を持つ合成ディレクトリ。"""

    def __init__(self, config):
        super().__init__(config)
        self.settings = {item["id"].casefold(): item for item in diagnostics.canonical_settings(config, "firewall-ca").values()}
        self.policy_settings = {}
        tags = {"azd-product": config["productName"], "azd-env-name": config["environmentName"]}
        for item in self.settings.values():
            self.values[item["ownerId"].casefold()] = {"id": item["ownerId"], "type": item["ownerType"],
                                                      "location": item["location"], "tags": copy.deepcopy(tags)}
            policy_id = item["id"].rsplit("/", 1)[0] + "/setByPolicy-LogAnalytics"
            policy = self.setting(policy_id, {
                "workspaceId": item["properties"]["workspaceId"] + "-central",
                "logs": [{"categoryGroup": "allLogs", "enabled": True}],
            })
            self.values[policy_id.casefold()] = copy.deepcopy(policy)
            self.policy_settings[policy_id.casefold()] = policy

    @staticmethod
    def setting(identifier, properties):
        return {"id": identifier, "name": identifier.rsplit("/", 1)[-1],
                "type": "Microsoft.Insights/diagnosticSettings", "properties": copy.deepcopy(properties)}

    def request(self, method, path, body=None, headers=None):
        if method != "PUT":
            return super().request(method, path, body, headers)
        self.calls.append((method, path, copy.deepcopy(body)))
        identifier = path.split("?", 1)[0].casefold()
        item = self.settings[identifier]
        self.values[identifier] = self.setting(item["id"], body["properties"])
        return {"statusCode": 201, "body": copy.deepcopy(self.values[identifier])}


class DiagnosticPreservationTests(unittest.TestCase):
    def setUp(self):
        self.config = configuration()
        self.workspace = diagnostics.canonical_settings(self.config, "core")["law"]["parentId"]

    def test_audit_diagnostics_follow_each_environment_in_its_own_group(self):
        self.config["network"]["subnetPrefixes"].update(relay="192.0.2.0/27", index="192.0.2.32/27")
        settings = diagnostics.canonical_settings(self.config, "core")
        for key, suffix, group in (("audit-aca", "-audit", "svc"), ("audit-index-aca", "-audit-index", "monitor")):
            target = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/{self.config['resourceGroupNames'][group]}"
                      f"/providers/Microsoft.App/managedEnvironments/cae-{self.config['resourceStem']}{suffix}")
            self.assertEqual(settings[key]["ownerId"], target)
            self.assertEqual(settings[key]["id"], target + "/providers/Microsoft.Insights/diagnosticSettings/gateway-audit")

    def test_maintenance_blob_operations_are_recorded_in_the_platform_archive_and_workspace(self):
        settings = diagnostics.canonical_settings(self.config, "core")
        blob = settings["maintenance-blob-logs"]
        account = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/{self.config['resourceGroupNames']['maint']}"
                   f"/providers/Microsoft.Storage/storageAccounts/st{self.config['resourceStem'].replace('-', '')}ops")
        self.assertEqual(blob["ownerId"], account)
        self.assertEqual(blob["parentId"], account + "/blobServices/default")
        self.assertEqual(blob["properties"]["workspaceId"], self.workspace)
        self.assertEqual(blob["properties"]["storageAccountId"], settings["blob-collectPlatform"]["ownerId"])
        self.assertEqual(blob["properties"]["logAnalyticsDestinationType"], "Dedicated")
        self.assertEqual({log["category"] for log in blob["properties"]["logs"] if log["enabled"]},
                         {"StorageRead", "StorageWrite", "StorageDelete"})
        self.assertNotIn("maintenance-blob-logs", diagnostics.canonical_settings(self.config, "monitoring"))

    def test_foundry_diagnostics_follow_their_dedicated_audit_collector(self):
        self.config.update(location="japaneast", documentIntelligenceLocation="eastus2")
        self.config["foundryLocations"].update(foundryLanguage="japaneast", foundryCreative="japaneast",
                                               foundryAudio="westus3", foundryWorkflow="eastus2")
        settings = diagnostics.canonical_settings(self.config, "core")
        transport = Directory(self.config)
        prepared = diagnostics.prepare_settings(self.config, transport, "core")
        compact = self.config["resourceStem"].replace("-", "")
        collectors = foundry_audit_collectors(self.config)
        self.assertEqual({row["key"]: row["name"] for row in collectors}, {
            "collectFoundry-language-japaneast": f"st{compact}lb98f7",
            "collectFoundry-audio-westus3": f"st{compact}a607ea",
            "collectFoundry-creative-japaneast": f"st{compact}cb98f7",
            "collectFoundry-workflow-eastus2": f"st{compact}w4a05c",
        })
        self.assertEqual({row["role"]: row["endpointSuffix"] for row in collectors}, {
            "language": "audit-foundry-language-b98f7-blob",
            "audio": "audit-foundry-audio-607ea-blob",
            "creative": "audit-foundry-creative-b98f7-blob",
            "workflow": "audit-foundry-workflow-4a05c-blob",
        })
        for collector in collectors:
            for kind in ("logs", "usage", "project-logs"):
                key = f"foundry-{collector['role']}-{kind}"
                with self.subTest(key=key):
                    self.assertEqual(settings[key]["location"], collector["location"])
                    self.assertEqual(prepared[key]["storageAccountId"], settings["blob-" + collector["key"]]["ownerId"])
        document_archive = settings["blob-collectDocumentIntelligence"]["ownerId"]
        self.assertTrue(document_archive.endswith(f"/st{compact}d4a05c"))
        self.assertEqual(prepared["document-audit"]["storageAccountId"], document_archive)
        self.assertNotIn("blob-collectFoundry", settings)
        self.assertEqual(prepared["apim-logs"]["workspaceId"], self.workspace)
        self.assertEqual(prepared["nsg-pep"]["storageAccountId"], settings["blob-collectPlatform"]["ownerId"])
        extra = settings["blob-collectFoundry-audio-westus3"]
        transport.values[extra["id"].casefold()]["properties"]["storageAccountId"] = extra["ownerId"]
        with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "recursive-archive-route"):
            diagnostics.prepare_settings(self.config, transport, "monitoring")

    def test_existing_foundry_diagnostics_switch_from_the_same_region_shared_archive(self):
        self.config["foundryLocations"]["foundryAudio"] = self.config["documentIntelligenceLocation"]
        settings = diagnostics.canonical_settings(self.config, "core")
        transport = Directory(self.config)
        document_archive = settings["blob-collectDocumentIntelligence"]["ownerId"]
        compact = self.config["resourceStem"].replace("-", "")
        old_archive = document_archive.rsplit("/", 1)[0] + f"/st{compact}fndry"
        transport.values[old_archive.casefold()] = {**transport.values[document_archive.casefold()], "id": old_archive}
        moved = ("foundry-audio-logs", "foundry-audio-usage", "foundry-audio-project-logs", "document-audit")
        for key in moved:
            transport.values[settings[key]["id"].casefold()]["properties"]["storageAccountId"] = old_archive
        prepared = diagnostics.prepare_settings(self.config, transport, "core")
        for key in moved:
            self.assertEqual(prepared[key], settings[key]["properties"])
        self.assertEqual(prepared["document-audit"]["storageAccountId"], document_archive)

    def test_inspected_urls_move_from_existing_storage_delivery_to_dedicated_workspace(self):
        settings = diagnostics.canonical_settings(self.config, "core")
        transport = Directory(self.config)
        previous = transport.values[settings["fw-logs"]["id"].casefold()]["properties"]
        for entry in previous["logs"]:
            entry["enabled"] = True
        del transport.values[settings["fw-url-logs"]["id"].casefold()]
        desired = diagnostics.prepare_settings(self.config, transport, "core")
        direct = desired["fw-logs"]
        self.assertEqual(direct["storageAccountId"], previous["storageAccountId"])
        self.assertEqual({entry["category"] for entry in direct["logs"] if entry["enabled"]}, {"AZFWNetworkRule", "AZFWIdpsSignature"})
        transformed = desired["fw-url-logs"]
        self.assertEqual({entry["category"] for entry in transformed["logs"] if entry["enabled"]}, {"AZFWApplicationRule", "AZFWThreatIntel"})
        self.assertEqual(transformed["workspaceId"], self.workspace)
        self.assertEqual(transformed["logAnalyticsDestinationType"], "Dedicated")
        self.assertFalse((diagnostics.SINKS - {"workspaceId"}) & transformed.keys())
        self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_independent_policy_diagnostics_are_untouched_during_prepare(self):
        settings = diagnostics.canonical_settings(self.config, "core")
        transport = Directory(self.config)
        policies = {}
        for key in ("law", "fw-logs", "agw-logs", "apim-logs", "pip-agw"):
            policy = copy.deepcopy(transport.values[settings[key]["id"].casefold()])
            policy.update(id=policy["id"].rsplit("/", 1)[0] + "/central-policy", name="central-policy")
            policy["properties"]["logs"] = [
                {"categoryGroup": "audit", "enabled": False},
                {"categoryGroup": "allLogs", "enabled": True},
            ]
            policy["properties"]["workspaceId"] = self.workspace + "-central"
            identifier = policy["id"].casefold()
            policies[identifier] = policy
            transport.values[identifier] = copy.deepcopy(policy)
        for phase in ("monitoring", "core"):
            with self.subTest(phase=phase):
                desired = diagnostics.canonical_settings(self.config, phase)
                self.assertEqual(diagnostics.prepare_settings(self.config, transport, phase),
                                 {key: setting["properties"] for key, setting in desired.items()})
        read_ids = {call[1].split("?", 1)[0].casefold() for call in transport.calls}
        self.assertIn(settings["law"]["id"].casefold(), read_ids)
        self.assertTrue(policies.keys().isdisjoint(read_ids))
        self.assertEqual({identifier: transport.values[identifier] for identifier in policies}, policies)

    def test_all_owned_public_ip_metrics_target_the_environment_workspace(self):
        for access_mode in ("bastion", "private"):
            with self.subTest(access_mode=access_mode):
                self.config["management"]["accessMode"] = access_mode
                expected = {"pip-afw", "pip-agw", "pip-apim", "pip-firewall-ca"}
                if access_mode == "bastion":
                    expected.add("pip-bastion")
                core = diagnostics.canonical_settings(self.config, "core")
                self.assertEqual({key for key in core if key.startswith("pip-")}, expected)
                for key in expected:
                    setting = core[key]
                    self.assertEqual(setting["parentType"], "Microsoft.Network/publicIPAddresses")
                    self.assertEqual(setting["properties"], {"workspaceId": self.workspace,
                                     "metrics": [{"category": "AllMetrics", "enabled": True}]})
                self.assertTrue(expected.isdisjoint(diagnostics.canonical_settings(self.config, "monitoring")))

    def test_firewall_ca_diagnostics_route_only_to_the_environment_workspace(self):
        stem = self.config["resourceStem"]
        groups = self.config["resourceGroupNames"]
        expected = {
            "nsg-inspection": (groups["nw"], "Microsoft.Network/networkSecurityGroups", f"nsg-{stem}-inspection",
                                 ("NetworkSecurityGroupEvent", "NetworkSecurityGroupRuleCounter")),
            "root-ca-vault-logs": (groups["svc"], "Microsoft.KeyVault/vaults", f"kv-{stem}-rca", ("AuditEvent",)),
            "intermediate-ca-vault-logs": (groups["svc"], "Microsoft.KeyVault/vaults", f"kv-{stem}-ica", ("AuditEvent",)),
        }
        settings = diagnostics.canonical_settings(self.config, "firewall-ca")
        self.assertEqual(settings.keys(), expected.keys())
        for key, (group, provider, name, categories) in expected.items():
            with self.subTest(key=key):
                parent = f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/{group}/providers/{provider}/{name}"
                item = settings[key]
                self.assertEqual(item["parentId"], parent)
                self.assertEqual(item["id"], f"{parent}/providers/Microsoft.Insights/diagnosticSettings/core-audit")
                self.assertEqual(item["properties"], {"workspaceId": self.workspace,
                                 "logs": [{"category": category, "enabled": True} for category in categories]})

    def test_firewall_ca_diagnostics_create_and_verify_only_their_own_settings(self):
        transport = FirewallCaDirectory(self.config)
        diagnostics.ensure_firewall_ca_logs(self.config, transport)
        writes = {path.split("?", 1)[0].casefold(): body for method, path, body in transport.calls if method == "PUT"}
        self.assertEqual(writes, {identifier: {"properties": item["properties"]} for identifier, item in transport.settings.items()})
        for identifier in writes:
            operations = [method for method, path, _ in transport.calls if path.split("?", 1)[0].casefold() == identifier]
            self.assertEqual(operations, ["GET", "PUT", "GET"])
        expected_reads = {item["ownerId"].casefold() for item in transport.settings.values()}
        expected_reads.update(transport.settings)
        expected_reads.add(self.workspace.casefold())
        self.assertEqual({path.split("?", 1)[0].casefold() for method, path, _ in transport.calls if method == "GET"}, expected_reads)
        transport.calls.clear()
        diagnostics.ensure_firewall_ca_logs(self.config, transport)
        self.assertTrue(all(method == "GET" for method, _, _ in transport.calls))
        read_ids = {path.split("?", 1)[0].casefold() for _, path, _ in transport.calls}
        self.assertEqual(read_ids, expected_reads)
        self.assertEqual({identifier: transport.values[identifier] for identifier in transport.policy_settings}, transport.policy_settings)

    def test_firewall_ca_diagnostics_refuse_conflict_or_wrong_owner_before_writes(self):
        for conflict in ("setting", "owner"):
            with self.subTest(conflict=conflict):
                transport = FirewallCaDirectory(self.config)
                item = list(transport.settings.values())[-1]
                if conflict == "setting":
                    properties = {**item["properties"], "workspaceId": self.workspace + "-central"}
                    transport.values[item["id"].casefold()] = transport.setting(item["id"], properties)
                else:
                    transport.values[item["ownerId"].casefold()]["tags"]["azd-product"] = "another-product"
                with self.assertRaises(diagnostics.DiagnosticPreservationError):
                    diagnostics.ensure_firewall_ca_logs(self.config, transport)
                self.assertTrue(all(method == "GET" for method, _, _ in transport.calls))

    def test_owned_workspace_audit_route_cannot_send_raw_logs_to_another_sink(self):
        settings = diagnostics.canonical_settings(self.config, "monitoring")
        transport = Directory(self.config)
        owned = transport.values[settings["law"]["id"].casefold()]["properties"]
        owned["storageAccountId"] = settings["blob-collectPlatform"]["ownerId"] + "other"
        with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "raw-log-route"):
            diagnostics.prepare_settings(self.config, transport, "monitoring")

    def test_managed_firewall_routes_require_every_url_category_to_be_transformed(self):
        settings = diagnostics.canonical_settings(self.config, "core")
        for name in ("fw-logs", "fw-url-logs"):
            with self.subTest(name=name):
                transport = Directory(self.config)
                props = transport.values[settings[name]["id"].casefold()]["properties"]
                props["logs"].append({"category": "AZFWApplicationRuleAggregation", "enabled": True})
                with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "raw-firewall-url-route"):
                    diagnostics.prepare_settings(self.config, transport, "monitoring")
                self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_private_categories_move_off_managed_raw_archive(self):
        self.config["gateway"]["skuName"] = "WAF_v2"
        settings = diagnostics.canonical_settings(self.config, "core")
        archive = settings["blob-collectPlatform"]["ownerId"]
        transport = Directory(self.config)
        for key in ("agw-logs", "law"):
            props = transport.values[settings[key]["id"].casefold()]["properties"]
            props["storageAccountId"] = archive
        previous_apim = transport.values[settings["apim-websocket"]["id"].casefold()]["properties"]
        for entry in previous_apim["logs"]:
            entry["enabled"] = True
        result = diagnostics.prepare_settings(self.config, transport, "core")
        for key in ("agw-logs", "law", "apim-logs"):
            self.assertNotIn("storageAccountId", result[key])
        self.assertEqual({entry["category"] for entry in result["apim-websocket"]["logs"] if entry["enabled"]}, {"WebSocketConnectionLogs"})

    def test_audit_receivers_do_not_route_logs_back_to_their_own_accounts(self):
        settings = diagnostics.canonical_settings(self.config, "core")
        for key in ("blob-collectPlatform", "blob-collectDocumentIntelligence"):
            with self.subTest(key=key):
                transport = Directory(self.config)
                item = settings[key]
                transport.values[item["id"].casefold()]["properties"]["storageAccountId"] = item["ownerId"]
                with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "recursive-archive-route"):
                    diagnostics.prepare_settings(self.config, transport, "core")

    def test_native_audit_blobs_are_in_the_owned_regional_retention_catalog(self):
        settings = diagnostics.canonical_settings(self.config, "core")
        self.assertTrue({"acr-logs", "sql-logs", "nsg-acme", "certificate-blob-logs", "foundry-language-project-logs"} <= settings.keys())
        self.assertTrue(settings["sql-logs"]["parentId"].endswith("/databases/master"))
        primary = settings["foundry-language-logs"]
        self.assertTrue(primary["parentId"].endswith(f"/aif-{self.config['resourceStem']}-language"))
        for suffix in ("-language", "-audio", "-creative", "-workflow"):
            account = primary["parentId"].removesuffix("-language") + suffix
            region = self.config["documentIntelligenceLocation"]
            archive = settings[f"blob-collectFoundry{suffix}-{region}"]["ownerId"]
            for kind in ("logs", "usage"):
                target = settings[f"foundry{suffix}-{kind}"]
                self.assertEqual(target["parentId"], account)
                self.assertEqual(target["location"], region)
                self.assertEqual(target["properties"], {**settings[f"foundry-language-{kind}"]["properties"],
                                                        "storageAccountId": archive})
            project = settings[f"foundry{suffix}-project-logs"]
            self.assertEqual(project["parentId"], f"{account}/projects/proj-{self.config['resourceStem']}{suffix}")
            self.assertEqual(project["ownerId"], account)
            self.assertEqual(project["properties"]["logs"], [{"category": "Audit", "enabled": True}])
        document = settings["document-audit"]
        accounts = primary["parentId"].rsplit("/", 1)[0]
        self.assertEqual(document["parentId"], f"{accounts}/di-{self.config['resourceStem']}")
        self.assertEqual(document["properties"]["logs"], [{"category": "Audit", "enabled": True}])
        document_metrics = settings["document-metrics"]
        self.assertEqual(document_metrics["parentId"], document["parentId"])
        self.assertEqual(document_metrics["properties"]["metrics"], [{"category": "AllMetrics", "enabled": True}])
        self.assertNotIn("storageAccountId", document_metrics["properties"])
        self.assertNotIn("document-usage", settings)
        collectors = {settings[f"blob-{name}"]["ownerId"]: name for name in ("collectPlatform", "collectDocumentIntelligence")}
        collectors.update({settings[f"blob-{row['key']}"]["ownerId"]: "collectFoundry" for row in foundry_audit_collectors(self.config)})
        for key, setting in settings.items():
            destination = setting["properties"].get("storageAccountId")
            if destination and key != "activity":
                enabled = {entry["category"].lower() for entry in setting["properties"]["logs"] if entry["enabled"]}
                self.assertLessEqual({f"insights-logs-{name}" for name in enabled}, ARCHIVE_CONTAINERS[collectors[destination]])

    def test_vm_patch_logs_use_categories_advertised_by_the_deployed_vm(self):
        stem = self.config["resourceStem"]
        vm = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/{self.config['resourceGroupNames']['maint']}"
              f"/providers/Microsoft.Compute/virtualMachines/vm-{stem}-management")
        outputs = {"managementVm": {"id": vm}}
        categories = vm + "/providers/Microsoft.Insights/diagnosticSettingsCategories?api-version=" + diagnostics.API
        setting = vm + "/providers/Microsoft.Insights/diagnosticSettings/core-patch-logs"
        path = setting + "?api-version=" + diagnostics.API
        transport = mock.Mock()
        self.config["management"].update(patchAssessmentMode="ImageDefault", patchMode="ImageDefault")
        diagnostics.ensure_management_patch_logs(self.config, outputs, transport)
        transport.request.assert_not_called()

        self.config["management"]["patchAssessmentMode"] = "AutomaticByPlatform"
        self.assertNotIn("management-patch-logs", diagnostics.canonical_settings(self.config, "core"))
        available = [{"name": "AllMetrics", "properties": {"categoryType": "Metrics"}}]
        category_response = {"statusCode": 200, "body": {"value": available}}
        transport.request.return_value = category_response
        diagnostics.ensure_management_patch_logs(self.config, outputs, transport)
        transport.request.assert_called_once_with("GET", categories)

        transport.reset_mock()
        available.append({"name": "SoftwareUpdates", "properties": {"categoryType": "Logs"}})
        properties = {"workspaceId": self.workspace, "logs": [{"category": "SoftwareUpdates", "enabled": True}]}
        transport.request.side_effect = [category_response, {"statusCode": 404, "body": {"error": {"code": "ResourceNotFound"}}},
                                         {"statusCode": 201}, {"statusCode": 200, "body": {"id": setting, "properties": properties}}]
        diagnostics.ensure_management_patch_logs(self.config, outputs, transport)
        self.assertEqual(transport.request.call_args_list, [mock.call("GET", categories), mock.call("GET", path),
                         mock.call("PUT", path, body={"properties": properties}), mock.call("GET", path)])

    def test_metrics_only_additional_storage_survives_same_name_properties(self):
        setting = diagnostics.canonical_settings(self.config, "core")["agw-metrics"]
        transport = Directory(self.config)
        old = transport.values[setting["id"].casefold()]["properties"]
        old["storageAccountId"] = diagnostics.canonical_settings(self.config, "core")["blob-collectPlatform"]["ownerId"]
        result = diagnostics.prepare_settings(self.config, transport, "core")
        self.assertEqual(result["agw-metrics"], old)
        self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_extra_enabled_disabled_retention_and_timegrain_are_not_replaced_by_array_union(self):
        base = {"workspaceId": self.workspace, "logs": [{"category": "Audit", "enabled": True, "retentionPolicy": {"enabled": False, "days": 0}}, {"category": "Other", "enabled": True}, {"category": "Disabled", "enabled": False}],
                "metrics": [{"category": "Capacity", "enabled": False, "timeGrain": "PT1M"}]}
        result = diagnostics.merge_properties(base, {"workspaceId": self.workspace, "logs": [{"category": "Audit", "enabled": True}]})
        self.assertEqual(result, base)
        self.assertEqual(len(result["logs"]), 3)

    def test_explicit_primary_workspace_wins_without_inventing_another_setting(self):
        desired = {"workspaceId": self.workspace, "logs": [{"category": "Audit", "enabled": True}]}
        before = {**copy.deepcopy(desired), "workspaceId": self.workspace + "-previous"}
        self.assertEqual(diagnostics.merge_properties(before, desired), desired)

    def test_new_cross_product_is_rejected_even_when_individual_fields_are_valid(self):
        before = {"workspaceId": self.workspace, "storageAccountId": self.workspace.replace("Microsoft.OperationalInsights/workspaces/log-", "Microsoft.Storage/storageAccounts/st"), "logs": [{"category": "Audit", "enabled": True}]}
        desired = {"workspaceId": self.workspace, "logs": [{"category": "Audit", "enabled": True}, {"category": "NewLog", "enabled": True}]}
        with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "routing-cross-product"):
            diagnostics.merge_properties(before, desired)

    def test_enabled_alllogs_remains_a_group_and_disabled_conflicts_are_rejected(self):
        before = {"workspaceId": self.workspace, "logs": [{"categoryGroup": "allLogs", "enabled": True}]}
        desired = {"workspaceId": self.workspace, "logs": [{"category": "Audit", "enabled": True}]}
        self.assertEqual(diagnostics.merge_properties(before, desired), before)
        before["logs"][0]["enabled"] = False
        with self.assertRaises(diagnostics.DiagnosticPreservationError): diagnostics.merge_properties(before, desired)

    def test_unknown_fields_duplicate_and_group_mixtures_fail_closed(self):
        for properties in ({"futureSink": "private"}, {"logs": [{"category": "Audit", "enabled": "true"}]},
                           {"logs": [{"category": "Audit", "enabled": True}] * 2},
                           {"logs": [{"categoryGroup": "allLogs", "enabled": True}, {"category": "Audit", "enabled": True}]},
                           {"logs": [{"categoryGroup": "audit", "enabled": True}]}):
            with self.subTest(properties=properties):
                with self.assertRaises(diagnostics.DiagnosticPreservationError): diagnostics.merge_properties(properties, {"workspaceId": self.workspace})

    def test_403_unknown_owner_and_missing_schema_are_not_fresh404(self):
        selected = diagnostics.canonical_settings(self.config, "core")["agw-metrics"]
        for kind in ("403", "owner", "schema"):
            transport = Directory(self.config)
            if kind == "403": transport.status[selected["id"].casefold()] = 403
            elif kind == "owner": transport.values[selected["ownerId"].casefold()]["tags"]["azd-env-name"] = "other"
            else: transport.values[selected["id"].casefold()]["properties"] = []
            with self.assertRaises(diagnostics.DiagnosticPreservationError): diagnostics.prepare_settings(self.config, transport, "monitoring")
            self.assertFalse(any(call[0] != "GET" for call in transport.calls))

    def test_fresh_parent_and_setting404_use_normal_canonical_creation(self):
        actual = diagnostics.prepare_settings(self.config, Directory(self.config, existing=False), "monitoring")
        expected = {key: item["properties"] for key, item in diagnostics.canonical_settings(self.config, "monitoring").items()}
        self.assertEqual(actual, expected)

    def test_confirmed_parent404_skips_child_diagnostic_and_registration404_stops(self):
        transport = Directory(self.config, existing=False)
        diagnostics.prepare_settings(self.config, transport, "monitoring")
        setting_reads = [call for call in transport.calls if "/diagnosticSettings/" in call[1]]
        self.assertEqual(len(setting_reads), 1)  # Subscription exists; all resource parents are confirmed absent.
        class Unregistered(Directory):
            def request(self, method, path, body=None, headers=None):
                return {"statusCode": 404, "body": {"error": {"code": "MissingSubscriptionRegistration"}}}
        with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "unconfirmed-404"):
            diagnostics.prepare_settings(self.config, Unregistered(self.config, existing=False), "monitoring")

    def test_primary_replacement_requires_old_primary_owner_and_keeps_explicit_desired(self):
        selected = diagnostics.canonical_settings(self.config, "core")["agw-metrics"]
        for known in (True, False):
            transport = Directory(self.config)
            previous = self.workspace + "-previous"
            metadata = copy.deepcopy(transport.values[self.workspace.casefold()])
            metadata["id"] = previous
            if not known: metadata["tags"]["azd-env-name"] = "foreign"
            transport.values[previous.casefold()] = metadata
            transport.values[selected["id"].casefold()]["properties"]["workspaceId"] = previous
            if known:
                self.assertEqual(diagnostics.prepare_settings(self.config, transport, "core")["agw-metrics"]["workspaceId"], self.workspace)
            else:
                with self.assertRaises(diagnostics.DiagnosticPreservationError): diagnostics.prepare_settings(self.config, transport, "core")

    def test_default_workspace_mode_echo_matches_null_and_omission(self):
        expected = {"workspaceId": self.workspace, "metrics": [{"category": "AllMetrics", "enabled": True}]}
        for mode in (None, "AzureDiagnostics"):
            observed = {**copy.deepcopy(expected), "logAnalyticsDestinationType": mode}
            original = copy.deepcopy(observed)
            self.assertEqual(diagnostics.normalized_properties(observed), expected)
            self.assertEqual(diagnostics._pairs(diagnostics.normalized_properties(observed)), diagnostics._pairs(expected))
            self.assertEqual(observed, original)

    def test_default_mode_echo_preserves_existing_additional_metrics_sink(self):
        desired = {"workspaceId": self.workspace, "metrics": [{"category": "AllMetrics", "enabled": True}]}
        before = {**copy.deepcopy(desired), "logAnalyticsDestinationType": "AzureDiagnostics",
                  "storageAccountId": diagnostics.canonical_settings(self.config, "core")["blob-collectPlatform"]["ownerId"]}
        expected = {key: value for key, value in before.items() if key != "logAnalyticsDestinationType"}
        self.assertEqual(diagnostics.merge_properties(before, desired), expected)

    def test_dedicated_mode_remains_distinct_and_unknown_modes_fail_closed(self):
        common = {"workspaceId": self.workspace, "logs": [{"category": "Audit", "enabled": True}]}
        observed = {**copy.deepcopy(common), "logAnalyticsDestinationType": "AzureDiagnostics"}
        desired = {**copy.deepcopy(common), "logAnalyticsDestinationType": "Dedicated"}
        self.assertNotEqual(diagnostics._pairs(diagnostics.normalized_properties(observed)), diagnostics._pairs(desired))
        observed["logs"].append({"category": "Other", "enabled": True})
        with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "routing-cross-product"):
            diagnostics.merge_properties(observed, desired)
        for mode in ("Other", "", False, [], {}):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "workspace-mode"):
                    diagnostics.normalized_properties({**common, "logAnalyticsDestinationType": mode})
        for mode in ("AzureDiagnostics", "Dedicated"):
            with self.assertRaisesRegex(diagnostics.DiagnosticPreservationError, "workspace-mode"):
                diagnostics.normalized_properties({"logAnalyticsDestinationType": mode})

    def test_core_conflict_is_detected_before_monitoring_deployment_put(self):
        transport = Directory(self.config)
        setting = diagnostics.canonical_settings(self.config, "core")["apim-logs"]
        props = transport.values[setting["id"].casefold()]["properties"]
        props["logs"] = [props["logs"][0]]
        props["eventHubAuthorizationRuleId"] = self.workspace.replace("Microsoft.OperationalInsights/workspaces/log-", "Microsoft.EventHub/namespaces/eh-") + "/authorizationRules/audit"
        with mock.patch.object(lifecycle, "run", return_value={}), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), mock.patch.object(lifecycle, "read_workspace_privacy_link", return_value=""):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "routing-cross-product"):
                lifecycle.deploy_monitoring(self.config, preserve_collection=False)
        self.assertFalse(any(call[0] != "GET" for call in transport.calls))


if __name__ == "__main__":
    unittest.main()
