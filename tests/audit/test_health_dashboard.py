"""架空の監視環境で日次点検ダッシュボードの ARM 資源、配置と表示対象を検証する。"""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from uuid import UUID

from tests import REPOSITORY
from tests.support.bicep_helpers import bicep_executable, compile_bicep, template_resources


MODULE = REPOSITORY / "infra/modules/monitoring/grafana"
SUBSCRIPTION = str(UUID(int=0))
MONITOR_GROUP = "rg-test-demo-monitor"
BOARD_TYPE = "Microsoft.Dashboard/dashboards"
BOARD_NAME = "dash-test-demo-health"
DATASOURCE = "grafana-azure-monitor-datasource"
FIXTURE = """using './main.bicep'
var prefix = '/subscriptions/SUBSCRIPTION_ID/resourceGroups/rg-test-demo'
var svc = '${prefix}-svc/providers'
var nw = '${prefix}-nw/providers'
var monitor = '${prefix}-monitor/providers'
var maint = '${prefix}-maint/providers'
var sql = '${svc}/Microsoft.Sql/servers/sql-test-demo/databases'
var ai = '${svc}/Microsoft.CognitiveServices/accounts'

param location = 'japaneast'
param resourceStem = 'test-demo'
param tags = { 'azd-product': 'demo', 'azd-env-name': 'test', module: 'monitor' }
param gatewayId = '${nw}/Microsoft.Network/applicationGateways/agw-test-demo'
param firewallId = '${nw}/Microsoft.Network/azureFirewalls/afw-test-demo'
param apimId = '${svc}/Microsoft.ApiManagement/service/apim-test-demo'
param workspaceId = '${monitor}/Microsoft.OperationalInsights/workspaces/log-test-demo'
param archives = [
  { id: '${monitor}/Microsoft.Storage/storageAccounts/sttestdemoplat', region: 'japaneast', role: 'collectPlatform' }
  { id: '${monitor}/Microsoft.Storage/storageAccounts/sttestdemodfixture', region: 'japanwest', role: 'collectDocumentIntelligence' }
]
param audit = AUDIT_ENABLED ? {
  appName: 'ca-test-demo-audit'
  indexJobName: 'caj-test-demo-audit-index'
  eventHubNamespaceId: '${monitor}/Microsoft.EventHub/namespaces/evhns-test-demo-audit'
} : {}
param health = {
  piiAvailable: PII_AVAILABLE
  portalId: '${svc}/Microsoft.App/containerApps/ca-test-demo-portal'
  brokerDbId: '${sql}/sqldb-test-demo-credentials'
  portalDbId: '${sql}/sqldb-test-demo-portal'
  vmId: '${maint}/Microsoft.Compute/virtualMachines/vm-test-demo-management'
  cosmosId: '${svc}/Microsoft.DocumentDB/databaseAccounts/cosno-test-demo-pii'
  certificateStorageId: '${svc}/Microsoft.Storage/storageAccounts/sttestdemocert'
  maintenanceStorageId: '${maint}/Microsoft.Storage/storageAccounts/sttestdemoops'
  certificateVaultId: '${svc}/Microsoft.KeyVault/vaults/kv-test-demo-tls'
  registryId: '${svc}/Microsoft.ContainerRegistry/registries/crtestdemoapp'
  services: {
    keyVault: '${svc}/Microsoft.KeyVault/vaults/kv-test-demo-app'
    apimVault: '${svc}/Microsoft.KeyVault/vaults/kv-test-demo-api'
    foundryLanguage: '${ai}/aif-test-demo-language'
    foundryAudio: '${ai}/aif-test-demo-audio'
    foundryCreative: '${ai}/aif-test-demo-creative'
    foundryWorkflow: '${ai}/aif-test-demo-workflow'
    documentIntelligence: '${ai}/di-test-demo'
  }
  regions: {
    foundryLanguage: 'eastus'
    foundryAudio: 'westus'
    foundryCreative: 'eastus2'
    foundryWorkflow: 'westus2'
    documentIntelligence: 'japanwest'
  }
}
"""


def expand(pii, audit):
    """テスト用の入力とスナップショットは一時ディレクトリだけに作る。"""
    params = FIXTURE.replace("SUBSCRIPTION_ID", SUBSCRIPTION)
    params = params.replace("PII_AVAILABLE", str(pii).lower()).replace("AUDIT_ENABLED", str(audit).lower())
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        for source in MODULE.iterdir():
            if source.suffix in {".bicep", ".kql", ".json"}:
                shutil.copyfile(source, work / source.name)
        (work / "test.bicepparam").write_text(params, encoding="utf-8")
        result = subprocess.run(
            [bicep_executable(), "snapshot", "test.bicepparam", "--mode", "overwrite",
             "--subscription-id", SUBSCRIPTION, "--resource-group", MONITOR_GROUP,
             "--location", "japaneast"],
            cwd=work, capture_output=True, text=True, encoding="utf-8", timeout=90,
        )
        if result.returncode:
            raise AssertionError(result.stderr)
        snapshot = json.loads((work / "test.snapshot.json").read_text(encoding="utf-8-sig"))
    return snapshot["predictedResources"]


def flatten(panels):
    for panel in panels:
        yield panel
        yield from flatten(panel.get("panels", []))


def metrics(body):
    for panel in flatten(body["panels"]):
        for target in panel.get("targets", []):
            if target["queryType"] == "Azure Monitor":
                yield target["azureMonitor"]


class HealthDashboardDeploymentTests(unittest.TestCase):
    def test_ingress_deploys_the_dashboard_in_the_monitoring_group(self):
        template = compile_bicep("infra/modules/ingress/public-ingress.bicep")
        module, = [m for m in template_resources(template) if "resource-health" in m["name"]]
        self.assertEqual(module["resourceGroup"], "[parameters('ingressMonitoringPlan').resourceGroup]")
        props = module["properties"]
        resources = template_resources(props["template"])
        self.assertCountEqual([r["type"] for r in resources],
                              [BOARD_TYPE, BOARD_TYPE + "/dashboardDefinitions"])
        inputs = {key: value["value"] for key, value in props["parameters"].items()}
        self.assertEqual(set(inputs), set(props["template"]["parameters"]))
        self.assertEqual(inputs["health"], "[parameters('ingressMonitoringPlan').health]")
        self.assertIn("outputs.applicationGateway.value.id", inputs["gatewayId"])
        self.assertIn(".monitoring.workspaceId", inputs["workspaceId"])
        self.assertIn("payloadAuditMonitoring", inputs["audit"])
        self.assertIn(".storage.collectorKeys", inputs["archives"])
        self.assertIn(".location", inputs["archives"])


class HealthDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        help_text = subprocess.run([bicep_executable(), "--help"], capture_output=True,
                                   text=True, encoding="utf-8", check=True, timeout=30).stdout
        if "snapshot" not in help_text:
            raise unittest.SkipTest("Bicep snapshot is required to expand the dashboard")
        cls.resources = {}
        cls.dashboards = {}
        for pii in (True, False):
            for audit in (True, False):
                resources = expand(pii, audit)
                cls.resources[pii, audit] = resources
                child, = [r for r in resources if r["type"] == BOARD_TYPE + "/dashboardDefinitions"]
                cls.dashboards[pii, audit] = json.loads(child["properties"]["serializedData"])

    def test_board_and_default_definition_share_monitor_scope(self):
        expected_id = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{MONITOR_GROUP}/providers/{BOARD_TYPE}/{BOARD_NAME}"
        for features, resources in self.resources.items():
            with self.subTest(features=features):
                self.assertEqual(len(resources), 2)
                board, = [r for r in resources if r["type"] == BOARD_TYPE]
                self.assertEqual(board["id"], expected_id)
                self.assertEqual(board["name"], BOARD_NAME)
                self.assertEqual(board["location"], "japaneast")
                self.assertEqual(board["tags"]["module"], "monitor")
                child, = [r for r in resources if r["type"] == BOARD_TYPE + "/dashboardDefinitions"]
                self.assertEqual(child["id"], expected_id + "/dashboardDefinitions/default")
                body = self.dashboards[features]
                self.assertEqual(body["title"], board["name"])
                self.assertEqual(body["time"], {"from": "now-24h", "to": "now"})

    def assert_grid(self, panels):
        # 折り畳み行の内部は、展開時に独立して配置される。
        occupied = {}
        for panel in panels:
            pos = panel["gridPos"]
            x, y, w, h = (pos[key] for key in ("x", "y", "w", "h"))
            self.assertTrue(all(type(v) is int for v in (x, y, w, h)), pos)
            self.assertTrue(x >= 0 and y >= 0 and w > 0 and h > 0 and x + w <= 24, pos)
            for row in range(y, y + h):
                for col in range(x, x + w):
                    self.assertNotIn((col, row), occupied,
                                     f"Overlapping panels {occupied.get((col, row))} and {panel['id']}")
                    occupied[col, row] = panel["id"]
            if panel.get("panels"):
                self.assertEqual(panel["type"], "row")
                self.assertTrue(panel["collapsed"])
                self.assert_grid(panel["panels"])

    def test_panel_ids_and_grid_including_collapsed_sections(self):
        for features, body in self.dashboards.items():
            with self.subTest(features=features):
                panels = list(flatten(body["panels"]))
                ids = [p["id"] for p in panels]
                self.assertTrue(all(type(i) is int and i > 0 for i in ids))
                self.assertEqual(len(ids), len(set(ids)))
                self.assertTrue({"row", "timeseries", "stat"} <= {p["type"] for p in body["panels"]})
                self.assertTrue(any(p.get("panels") for p in body["panels"]))
                self.assert_grid(body["panels"])

    def test_panels_query_the_builtin_azure_monitor_source(self):
        for features, body in self.dashboards.items():
            ds, = [v for v in body["templating"]["list"] if v["type"] == "datasource"]
            self.assertEqual(ds["query"], DATASOURCE)
            source = {"type": DATASOURCE, "uid": "$" + ds["name"]}
            for panel in flatten(body["panels"]):
                if panel["type"] == "row":
                    continue
                with self.subTest(features=features, panel=panel["title"]):
                    self.assertTrue(panel["description"].strip())
                    self.assertEqual(panel["datasource"], source)
                    self.assertTrue(panel["targets"])
                    refs = [t["refId"] for t in panel["targets"]]
                    self.assertEqual(len(refs), len(set(refs)))
                    for target in panel["targets"]:
                        self.assertEqual(target["datasource"], source)
                        self.assertEqual(target["subscription"], SUBSCRIPTION)
                        self.assertIn(target["queryType"], {"Azure Monitor", "Azure Log Analytics"})
                        if target["queryType"] == "Azure Monitor":
                            query = target["azureMonitor"]
                            resource, = query["resources"]
                            self.assertEqual(resource["subscription"], SUBSCRIPTION)
                            self.assertEqual(resource["metricNamespace"], query["metricNamespace"])
                            self.assertEqual(resource["region"], query["region"])
                            self.assertTrue(resource["resourceName"])
                            self.assertTrue(query["metricName"])
                            self.assertTrue(query["aggregation"])

    def test_vm_guest_disk_query_uses_the_management_vm_and_its_workspace(self):
        for body in self.dashboards.values():
            queries = [target["azureLogAnalytics"] for panel in flatten(body["panels"])
                       for target in panel.get("targets", []) if target["queryType"] == "Azure Log Analytics"]
            disk, = [item for item in queries if "% Free Space" in item["query"]]
            workspace, = disk["resources"]
            self.assertEqual(workspace, f"/subscriptions/{SUBSCRIPTION}/resourceGroups/{MONITOR_GROUP}"
                             "/providers/Microsoft.OperationalInsights/workspaces/log-test-demo")
            self.assertIn("Perf", disk["query"])
            self.assertIn("$__timeFilter(TimeGenerated)", disk["query"])
            self.assertIn("rg-test-demo-maint/providers/Microsoft.Compute/virtualMachines/"
                          "vm-test-demo-management", disk["query"])

    def metric_targets(self, body, namespace, metric):
        return {(r["resourceGroup"], r["resourceName"], r["region"])
                for query in metrics(body)
                if query["metricNamespace"] == namespace and query["metricName"] == metric
                for r in query["resources"]}

    def test_app_comparison_and_audit_targets_follow_independent_features(self):
        for (pii, audit), body in self.dashboards.items():
            suffixes = ["credentials", "portal"]
            if pii:
                suffixes.append("pii")
            if audit:
                suffixes.append("audit")
            apps = {("rg-test-demo-svc", f"ca-test-demo-{suffix}", "japaneast") for suffix in suffixes}
            for metric in ("CpuPercentage", "MemoryPercentage", "Replicas", "RestartCount"):
                with self.subTest(pii=pii, audit=audit, metric=metric):
                    self.assertEqual(self.metric_targets(body, "Microsoft.App/containerApps", metric), apps)
                    # 全常駐アプリを同じグラフで比較でき、凡例は一意になる。
                    chart, = [p for p in body["panels"] if p["type"] == "timeseries"
                              and p["targets"][0]["azureMonitor"]["metricName"] == metric]
                    aliases = [t["azureMonitor"]["alias"] for t in chart["targets"]]
                    self.assertEqual(len(aliases), len(apps))
                    self.assertEqual(len(set(aliases)), len(apps))
            expected_hubs = {(MONITOR_GROUP, "evhns-test-demo-audit", "japaneast")} if audit else set()
            for metric in ("CaptureBacklog", "ActiveConnections"):
                self.assertEqual(self.metric_targets(body, "Microsoft.EventHub/namespaces", metric), expected_hubs)
            for metric in ("UsageNanoCores", "UsageBytes"):
                jobs = self.metric_targets(body, "Microsoft.App/jobs", metric)
                self.assertIn(("rg-test-demo-svc", "caj-test-demo-tls", "japaneast"), jobs)
                self.assertEqual((MONITOR_GROUP, "caj-test-demo-audit-index", "japaneast") in jobs, audit)

    def test_sql_vm_and_network_metrics_use_the_right_resource(self):
        body = self.dashboards[True, True]
        databases = {("rg-test-demo-svc", f"sql-test-demo/sqldb-test-demo-{role}", "japaneast")
                     for role in ("portal", "credentials")}
        for metric in ("cpu_percent", "storage_percent", "sessions_percent", "workers_percent"):
            self.assertEqual(self.metric_targets(body, "Microsoft.Sql/servers/databases", metric), databases)
        expected = [
            ("Microsoft.Compute/virtualMachines", "maint", "vm-test-demo-management",
             ("Percentage CPU", "Available Memory Percentage", "OS Disk IOPS Consumed Percentage")),
            ("Microsoft.Network/applicationGateways", "nw", "agw-test-demo",
             ("HealthyHostCount", "UnhealthyHostCount", "NewConnectionsPerSecond", "CurrentConnections")),
            ("Microsoft.Network/azureFirewalls", "nw", "afw-test-demo",
             ("FirewallHealth", "SNATPortUtilization")),
            ("Microsoft.Network/natGateways", "nw", "ng-test-demo-firewall-ca", ("TotalConnectionCount",)),
            ("Microsoft.ApiManagement/service", "svc", "apim-test-demo", ("Capacity",)),
            ("Microsoft.DocumentDB/databaseAccounts", "svc", "cosno-test-demo-pii",
             ("TotalRequestUnits", "DataUsageV2")),
        ]
        for namespace, group, name, names in expected:
            for metric in names:
                with self.subTest(namespace=namespace, metric=metric):
                    self.assertEqual(self.metric_targets(body, namespace, metric),
                                     {(f"rg-test-demo-{group}", name, "japaneast")})

    def test_capacity_panels_use_hourly_intervals(self):
        for features, body in self.dashboards.items():
            for name in ("StorageUsed", "UsedCapacity"):
                with self.subTest(features=features, metric=name):
                    self.assertEqual({q["timeGrain"] for q in metrics(body) if q["metricName"] == name},
                                     {"PT1H"})

    def test_storage_and_ai_keep_their_own_regions(self):
        body = self.dashboards[True, True]
        capacity = [q for q in metrics(body) if q["metricName"] == "UsedCapacity"]
        self.assertEqual({q["alias"] for q in capacity}, {"基盤", "文書解析", "証明書", "維持管理"})
        storage = {(MONITOR_GROUP, "sttestdemoplat", "japaneast"),
                   (MONITOR_GROUP, "sttestdemodfixture", "japanwest"),
                   ("rg-test-demo-svc", "sttestdemocert", "japaneast"),
                   ("rg-test-demo-maint", "sttestdemoops", "japaneast")}
        for metric in ("UsedCapacity", "Availability"):
            self.assertEqual(self.metric_targets(body, "Microsoft.Storage/storageAccounts", metric), storage)
        ai = "Microsoft.CognitiveServices/accounts"
        self.assertEqual(self.metric_targets(body, ai, "TotalCalls"), {
            ("rg-test-demo-svc", "aif-test-demo-language", "eastus"),
            ("rg-test-demo-svc", "aif-test-demo-audio", "westus"),
            ("rg-test-demo-svc", "aif-test-demo-creative", "eastus2"),
            ("rg-test-demo-svc", "aif-test-demo-workflow", "westus2"),
        })
        self.assertEqual(self.metric_targets(body, ai, "ProcessedPages"),
                         {("rg-test-demo-svc", "di-test-demo", "japanwest")})
