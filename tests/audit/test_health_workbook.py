"""合成環境で Bicep を展開し、Azure Monitor ブックの接続先と表示条件を検証する。"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from uuid import UUID

from tests import REPOSITORY
from tests.support.bicep_helpers import bicep_executable, compile_bicep, template_resources


MODULE = REPOSITORY / "infra/modules/monitoring/workbook"
FIXTURE = """using './main.bicep'
var sub = '/subscriptions/SUBSCRIPTION_ID'
var enabled = ENABLED
var prefix = '${sub}/resourceGroups/rg-test-demo'
param location = 'japaneast'
param resourceStem = 'test-demo'
param tags = { 'azd-product': 'demo', 'azd-env-name': 'test' }
param workspaceId = '${prefix}-monitor/providers/Microsoft.OperationalInsights/workspaces/log-test-demo'
param appInsightsId = '${prefix}-monitor/providers/Microsoft.Insights/components/appi-test-demo'
param gatewayId = '${prefix}-nw/providers/Microsoft.Network/applicationGateways/agw-test-demo'
param firewallId = '${prefix}-nw/providers/Microsoft.Network/azureFirewalls/afw-test-demo'
param apimId = '${prefix}-svc/providers/Microsoft.ApiManagement/service/apim-test-demo'
param archiveIds = ['${prefix}-monitor/providers/Microsoft.Storage/storageAccounts/sttestdemoplat']
param resourceGroupIds = map(['nw','id','maint','svc','monitor'], k => '${prefix}-${k}')
param piiEnabled = enabled
param wafEnabled = enabled
param audit = enabled ? {
  eventHubNamespaceId: '${prefix}-monitor/providers/Microsoft.EventHub/namespaces/evhns-test-demo-audit'
  environmentId: '${prefix}-svc/providers/Microsoft.App/managedEnvironments/cae-test-demo-audit'
  appName: 'ca-test-demo-audit'
  indexEnvironmentId: '${prefix}-monitor/providers/Microsoft.App/managedEnvironments/cae-test-demo-audit-index'
  indexJobName: 'caj-test-demo-index'
} : {}
"""


def expand(enabled):
    """スナップショットを公開資材に保存せず、実環境の入力も参照しない。"""
    executable = bicep_executable()
    subscription = str(UUID(int=0))
    params = FIXTURE.replace("SUBSCRIPTION_ID", subscription).replace("ENABLED", str(enabled).lower())
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory) / "workbook"
        work.mkdir()
        for source in MODULE.iterdir():
            if source.suffix in {".bicep", ".kql", ".json"}:
                shutil.copyfile(source, work / source.name)
        (work / "test.bicepparam").write_text(params, encoding="utf-8")
        result = subprocess.run(
            [executable, "snapshot", "test.bicepparam", "--mode", "overwrite",
             "--subscription-id", subscription, "--resource-group", "rg-test-demo-monitor",
             "--location", "japaneast"],
            cwd=work, capture_output=True, text=True, encoding="utf-8", timeout=90,
        )
        if result.returncode:
            raise AssertionError(result.stderr)
        snapshot = json.loads((work / "test.snapshot.json").read_text(encoding="utf-8-sig"))
    workbook, = snapshot["predictedResources"]
    return workbook


def flatten(container):
    for item in container["items"]:
        yield item
        if item["type"] == 12:
            yield from flatten(item["content"])


class HealthWorkbookDeploymentTests(unittest.TestCase):
    def test_public_ingress_uses_monitor_group_and_resource_ids(self):
        template = compile_bicep("infra/modules/ingress/public-ingress.bicep")
        module, = [m for m in template_resources(template) if "daily-health" in m["name"]]
        self.assertEqual(module["resourceGroup"], "[parameters('ingressMonitoringPlan').resourceGroup]")
        props = module["properties"]
        workbook, = template_resources(props["template"])
        self.assertEqual(workbook["type"], "Microsoft.Insights/workbooks")
        self.assertEqual(workbook["kind"], "shared")
        self.assertEqual(workbook["tags"], "[parameters('tags')]")
        bindings = {k: v["value"] for k, v in props["parameters"].items()}
        self.assertEqual(set(bindings), set(props["template"]["parameters"]))
        self.assertIn("outputs.applicationGateway.value.id", bindings["gatewayId"])
        self.assertIn(".monitoring.workspaceId", bindings["workspaceId"])
        self.assertIn(".monitoring.appInsightsId", bindings["appInsightsId"])
        self.assertIn(".piiRelayEnabled", bindings["piiEnabled"])
        self.assertIn(".storage.collectorKeys", bindings["archiveIds"])
        self.assertNotIn("secret", json.dumps(bindings).lower())


class HealthWorkbookContentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run([bicep_executable(), "--help"], capture_output=True,
                                text=True, encoding="utf-8", check=True, timeout=30)
        if "snapshot" not in result.stdout:
            raise unittest.SkipTest("Bicep snapshot is required to expand the workbook")
        cls.full = expand(True)
        cls.basic = expand(False)
        cls.body = json.loads(cls.full["properties"]["serializedData"])
        cls.items = {item["name"]: item for item in flatten(cls.body)}
        cls.params = {p["name"]: p for item in cls.items.values() if item["type"] == 9
                      for p in item["content"]["parameters"]}

    def test_stable_name_and_conditional_paths(self):
        UUID(self.full["name"])
        self.assertEqual(self.basic["name"], self.full["name"])
        self.assertEqual(self.full["properties"]["displayName"], "日次点検 - test-demo")
        for resource, enabled in ((self.full, True), (self.basic, False)):
            data = resource["properties"]["serializedData"]
            self.assertNotIn("variables(", data)
            self.assertNotIn("parameters(", data)
            body = json.loads(data)
            self.assertEqual(body["version"], "Notebook/1.0")
            items = {item["name"]: item for item in flatten(body)}
            query = items["topology"]["content"]["query"]
            self.assertIn(f"let WithAudit = {str(enabled).lower()};", query)
            self.assertIn(f"let WithPii = {str(enabled).lower()};", query)
            self.assertIn("Foundry", query)
            self.assertEqual("no-waf" in items, not enabled)
            self.assertEqual("hub-disabled" in items, not enabled)
            self.assertEqual("hub-rates" in items, enabled)
            self.assertEqual("evhns-test-demo-audit" in data, enabled)

    def test_tabs_and_groups_are_reachable(self):
        self.assertEqual(len(self.items), len(list(flatten(self.body))))
        self.assertEqual([link["linkLabel"] for link in self.items["Page"]["content"]["links"]],
                         ["通信状況", "リソース", "外部攻撃・遮断"])
        expected = set()
        actual = set()
        for item in self.items.values():
            if item["type"] == 11:
                for link in item["content"]["links"]:
                    self.assertEqual(link["linkTarget"], "parameter")
                    expected.add((link["cellValue"], link["subTarget"]))
            if item["type"] == 12:
                condition = item["conditionalVisibility"]
                self.assertEqual(condition["comparison"], "isEqualTo")
                actual.add((condition["parameterName"], condition["value"]))
                self.assertTrue(item["content"]["items"])
        kinds = json.loads(self.params["Kind"]["jsonData"])
        expected.update(("Kind", option["value"]) for option in kinds)
        self.assertEqual(actual, expected)

    def test_metrics_and_logs_use_selected_period_and_environment(self):
        workspace, = self.body["fallbackResourceIds"]
        self.assertTrue(workspace.endswith("/workspaces/log-test-demo"))
        chart_ids = set()
        names = set()
        for item in self.items.values():
            content = item["content"]
            if item["type"] == 10:
                self.assertNotIn(content["chartId"], chart_ids)
                chart_ids.add(content["chartId"])
                self.assertEqual(content["timeContextFromParameter"], "TimeRange")
                target, = content["resourceIds"]
                if "resourceParameter" in content:
                    key = content["resourceParameter"]
                    self.assertEqual(target, "{" + key + "}")
                    picker = self.params[key]
                    self.assertEqual(picker["type"], 5)
                    self.assertIn(content["resourceType"], picker["query"])
                    self.assertIn("rg-test-demo-svc", picker["query"])
                else:
                    self.assertIn("/resourceGroups/rg-test-demo-", target)
                for metric in content["metrics"]:
                    self.assertEqual(metric["namespace"], content["resourceType"])
                    self.assertIn(metric["aggregation"], (1, 2, 3, 4, 7))
                    self.assertTrue(metric["metric"].startswith(metric["namespace"] + "-"))
                    names.add(metric["metric"].rsplit("-", 1)[-1])
            if item["type"] == 3 and content["queryType"] == 0:
                self.assertEqual(content["timeContextFromParameter"], "TimeRange")
                self.assertEqual(content["crossComponentResources"], [workspace])
        self.assertTrue({"HealthyHostCount", "SNATPortUtilization", "Replicas", "CpuPercentage",
                         "MemoryPercentage", "sessions_percent", "DataUsageV2", "AzureOpenAIRequests",
                         "CapturedMessages", "CaptureBacklog"}.issubset(names))

    def test_ai_selection_matches_the_metric_set_for_each_account_kind(self):
        for target, kind, dimension in (("Targetai", "AIServices", "ApiName"),
                                        ("Targetdocument", "FormRecognizer", "OperationName")):
            self.assertIn(f'where kind =~ "{kind}"', self.params[target]["query"])
            metrics = {metric["metric"].rsplit("-", 1)[-1]: metric
                       for item in self.items.values() if item["type"] == 10
                       and item["content"].get("resourceParameter") == target
                       for metric in item["content"]["metrics"]}
            self.assertEqual(metrics["TotalCalls"]["splitBy"], [dimension])
            self.assertEqual("ProcessedPages" in metrics, kind == "FormRecognizer")
            self.assertEqual("AzureOpenAIRequests" in metrics, kind == "AIServices")

    def test_alerts_show_fired_and_recently_changed_resolved_conditions(self):
        item = self.items["alerts"]["content"]
        self.assertEqual(item["queryType"], 1)
        self.assertIn("AlertsManagementResources", item["query"])
        self.assertIn("rg-test-demo-monitor", item["query"])
        self.assertIn("Fired", item["query"])
        self.assertIn("Resolved", item["query"])
        self.assertIn("ago(24h)", item["query"])

    def test_hub_rates_use_one_read_and_no_diagnostic_denominator(self):
        endpoint, = [p for p in self.params.values() if p.get("queryType") == 12]
        self.assertTrue(endpoint["isHiddenWhenLocked"])
        request = json.loads(endpoint["query"])
        self.assertEqual(request["method"], "GET")
        self.assertTrue(request["path"].endswith("/evhns-test-demo-audit/providers/Microsoft.Insights/metrics"))
        args = {a["key"]: a["value"] for a in request["urlParams"]}
        self.assertEqual(args["timespan"], "{TimeRange:startISO}/{TimeRange:endISO}")
        self.assertEqual((args["interval"], args["aggregation"]), ("FULL", "Total"))
        query = self.items["hub-rates"]["content"]["query"]
        for name in args["metricnames"].split(","):
            self.assertIn("'" + name.lower() + "'", query)
        self.assertIn("{HubTotals:base64}", query)
        self.assertIn("Denominator > 0 and Hits <= Denominator", query)

    def test_distinct_traffic_and_defense_observation_points(self):
        for name, result in (("http-summary", "HttpSummary"), ("http-peak", "HttpPeaks"),
                             ("http-quality", "HttpQuality"), ("hub-audit", "AuditStatus"),
                             ("waf-trend", "WafTrend"), ("idps-trend", "IdpsTrend"),
                             ("defense-observation", "DefenseObservation"),
                             ("worker-status", "WorkerStatus"), ("firewall-status", "FirewallStatus")):
            query = self.items[name]["content"]["query"].strip()
            self.assertIn("let " + result + " =", query)
            self.assertTrue(query.endswith("\n" + result))
        self.assertIn("by Tx", self.items["waf-trend"]["content"]["query"])
        self.assertIn("ApiManagementWebSocketConnectionLogs", self.items["socket-events"]["content"]["query"])
        self.assertIn("array_length(Paths) == 1", self.items["idps-trend"]["content"]["query"])
        self.assertIn("real(null)", self.items["http-summary"]["content"]["query"])
