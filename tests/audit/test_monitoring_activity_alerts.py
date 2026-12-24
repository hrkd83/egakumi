"""監査経路の変更通知と、監査・証明書ジョブのログ監視対象を確認する。

実機で拒否されたサブスクリプション範囲の広い条件を再発させないため、
生成するARMのoperationName条件と、共通の終端状態・通知先の配線を検査する。
Azureへのデプロイや、実際の通知到着はこのローカル試験では確認しない。
"""
from collections import Counter
import json
import re
import unittest

from tests import REPOSITORY
from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep


CORE = REPOSITORY


class MonitoringActivityAlertTests(unittest.TestCase):
    """Bicepの構文だけでなく、生成後の監視条件の契約も確認する。"""

    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('infra/modules/monitoring/monitoring-bindings.bicep')
        cls.variables = cls.template["variables"]
        cls.pipeline = next(item for item in cls.variables["copy"]
                            if item["name"] == "pipelineActivityDefinitions")

    def test_pipeline_has_exactly_four_distinct_write_delete_operations(self):
        operations = self.variables["pipelineOperations"]
        self.assertEqual(len(operations), 4)
        self.assertEqual(len({item["key"] for item in operations}), 4)
        self.assertEqual({item["operationName"] for item in operations}, {
            "Microsoft.Insights/diagnosticSettings/write",
            "Microsoft.Insights/diagnosticSettings/delete",
            "Microsoft.OperationalInsights/workspaces/dataexports/write",
            "Microsoft.OperationalInsights/workspaces/dataexports/delete",
        })
        self.assertEqual(self.pipeline["count"], "[length(variables('pipelineOperations'))]")

    def test_subscription_operation_filter_is_a_direct_allof_leaf(self):
        definition = self.pipeline["input"]
        self.assertEqual(definition["scopes"], ["[subscription().id]"])
        self.assertEqual(definition["conditions"],
                         "[concat(variables('terminalAdministrative'), "
                         "createArray(createObject('field', 'operationName', 'equals', "
                         "variables('pipelineOperations')[copyIndex('pipelineActivityDefinitions')].operationName)))]")
        # 監査経路の操作条件をanyOfへ戻したり、失敗だけに狭めたりしない。
        self.assertNotIn("anyOf", definition["conditions"])
        self.assertEqual(self.variables["terminalAdministrative"], [
            {"field": "category", "equals": "Administrative"},
            {"anyOf": [{"field": "status", "equals": "Succeeded"},
                       {"field": "status", "equals": "Failed"}]},
        ])

    def test_generated_rules_retain_global_enabled_action_group_wiring(self):
        alerts = [item for item in self.template["resources"]
                  if item["type"] == "Microsoft.Insights/activityLogAlerts"]
        self.assertEqual(len(alerts), 1)  # ARMのcopyで定義数だけ展開される。
        alert = alerts[0]
        self.assertEqual(alert["copy"]["count"], "[length(variables('activityDefinitions'))]")
        self.assertEqual(alert["location"], "global")
        self.assertIs(alert["properties"]["enabled"], True)
        self.assertEqual(alert["properties"]["condition"]["allOf"],
                         "[variables('activityDefinitions')[copyIndex()].conditions]")
        groups = alert["properties"]["actions"]["actionGroups"]
        self.assertEqual(len(groups), 1)
        self.assertIn("Microsoft.Insights/actionGroups", groups[0]["actionGroupId"])
        self.assertIn("variables('pipelineActivityDefinitions')", self.variables["activityDefinitions"])

    def test_log_alerts_can_be_enabled_before_their_identities_have_query_access(self):
        alerts = next(item for item in self.template["resources"]
                      if item["type"] == "Microsoft.Insights/scheduledQueryRules")
        self.assertEqual(alerts["identity"], {"type": "SystemAssigned"})
        self.assertIn("parameters('enableLogAlerts')", alerts["properties"]["enabled"])
        self.assertIn("'payload-'", alerts["properties"]["enabled"])
        self.assertIs(alerts["properties"]["skipQueryValidation"], True)
        grants = next(item for item in self.template["resources"]
                      if item.get("copy", {}).get("name") == "queryReaderGrants")
        self.assertIn("principalId", grants["properties"])
        self.assertIn("73c42c96-874c-492b-b04d-ab87d138a893", grants["properties"]["roleDefinitionId"])

    def test_gateway_5xx_alert_measures_gateway_diagnostics(self):
        query = self.variables["failureRateQuery"]
        self.assertIn("ApiManagementGatewayLogs", query)
        self.assertIn("parameters('apimId')", query)
        self.assertIn("ResponseCode between (500 .. 599)", query)
        self.assertIn("Requests >= 100 or (Failures >= 3 and 2 * Failures >= Requests)", query)
        rule = next(item for item in self.variables["baseQueryDefinitions"] if item["key"] == "api-failure-rate")
        self.assertEqual(rule["query"], "[variables('failureRateQuery')]")
        self.assertEqual((rule["range"], rule["measure"], rule["threshold"]), ("PT15M", "FailureRate", 5))

    def log_rules(self):
        # 合成入力で作成したARM式を展開する。KQLエンジンによる実データの評価は別途行う。
        parameters = {
            "appGatewayId": "/synthetic/gateway", "apimId": "/synthetic/apim",
            "storage": {"collectPlatform": {"name": "fixtureplatform"},
                        "collectDocumentIntelligence": {"name": "fixturedocument"}},
            "monitoring": {"appInsightsId": "/synthetic/appi"},
            "appInsightsIngestionWarningGb": 80,
            "payloadAuditMonitoring": {
                "environmentId": "/synthetic/relay-env", "appName": "example-audit",
                "indexEnvironmentId": "/synthetic/index-env", "indexJobName": "example-index",
                "eventHubNamespaceId": "/synthetic/events",
            },
            "certificateMonitoring": {
                "environmentId": "/synthetic/tls-env", "jobName": "example-tls", "checkEveryHours": 12,
            },
        }
        reader = PolicyExpression(self.variables["queryDefinitions"], self.variables,
                                  cache={"certificateStaleHours": 26})
        return {row["key"]: row for row in reader.evaluate(parameters)}

    def test_aca_queries_scope_each_workload_in_the_shared_workspace(self):
        queries = {name: row["query"] for name, row in self.log_rules().items()}
        scopes = [
            ("relay-env", "relay", "ContainerAppName", "example-audit",
             ("payload-audit-loss", "payload-audit-gap")),
            ("index-env", "indexer", "JobName", "example-index",
             ("payload-index-stale", "payload-index-failed")),
            ("tls-env", "certificate-worker", "JobName", "example-tls",
             ("certificate-worker-failed", "certificate-worker-stale", "certificate-expiry-near")),
        ]
        for environment, container, field, name, rules in scopes:
            selector = f'| where {field} =~ "{name}"'
            if field == "JobName":
                selector += f' or JobName startswith "{name}-"'
            group = "ContainerGroupName:string, " if container == "indexer" else ""
            expected = [
                "union isfuzzy=true ContainerAppConsoleLogs, (datatable(TimeGenerated:datetime, "
                f"_ResourceId:string, ContainerName:string, {field}:string, {group}Log:string)[])",
                f'| where _ResourceId =~ "/synthetic/{environment}" and ContainerName =~ "{container}"',
                selector,
            ]
            for rule in rules:
                with self.subTest(rule=rule):
                    query = queries[rule]
                    if rule == "payload-audit-gap":
                        query = query.removeprefix("let AuditConsole = (").split(");", 1)[0]
                    self.assertEqual(query.splitlines()[:3], expected)

    def test_anomaly_windows_and_recovery_signals_are_embedded_in_the_monitoring_rules(self):
        rules = self.log_rules()
        for key, period, severity, expected in [
            ("payload-audit-gap", "PT6H", 1, [
                "previousCheck = ago(5m)", "settled = previousCheck - 10m",
                "LastCompletion=max(CompletedAt), FirstSeen=min(SeenAt) by TraceId",
                "LastCompletion <= settled and FirstSeen <= previousCheck",
                "join kind=leftanti receipts on TraceId", "summarize MissingReceipts = count()"]),
            ("apim-gateway-logs-missing", "PT1H", 2, [
                'let ApiResource = "/synthetic/apim"', "cutoff = bin(ago(30m), 5m)",
                "MetricName =~ 'Requests' and Total > 0", "join kind=leftanti arrivals on Slot"]),
            ("payload-capture-stalled", "PT2H", 1, [
                'let CaptureResource = "/synthetic/events"', "Pending > 0 and Saved == 0",
                "StoppedIntervals == 3", "| where SaveStopped"]),
            ("payload-capture-delayed", "PT2H", 3, [
                "endTime - 90m", "WaitingIntervals == 18", "| where BacklogDelayed and not(SaveStopped)"]),
            ("payload-index-stale", "PT30M", 3, [
                "where TimeGenerated > ago(30m)", "arg_max(TimeGenerated, Lag)", "isnull(Lag) or Lag > 1800"]),
            ("payload-index-failed", "PT30M", 2, [
                "record.missingCaptureBlob", "record.unreadableCaptureBlob", "record.invalidAuditRecord",
                "arg_max(TimeGenerated, Failed) by ContainerGroupName", "sort by TimeGenerated asc",
                "Failed and prev(Failed, 1, false)", "RecordErrors > 0", "RepeatedFailures > 0"]),
        ]:
            with self.subTest(key=key):
                rule = rules[key]
                self.assertEqual((rule["range"], rule["severity"], rule["aggregation"], rule["threshold"]),
                                 (period, severity, "Count", 0))
                for clause in expected:
                    self.assertIn(clause, rule["query"])

    def test_delivery_switch_preserves_detection_and_separates_immediate_outages(self):
        self.assertIs(self.template["parameters"]["japaneseNotificationsEnabled"]["defaultValue"], False)
        group = next(item for item in self.template["resources"] if item["type"] == "Microsoft.Insights/actionGroups")
        metrics = {row["key"]: row for row in self.variables["metrics"]}
        for switched in (False, True):
            params = {"japaneseNotificationsEnabled": switched}
            evaluate = lambda value: PolicyExpression(value, self.variables).evaluate(params)
            self.assertIs(evaluate(group["properties"]["enabled"]), not switched)
            for key, metric in (("agw-no-healthy-backend", "HealthyHostCount"),
                                ("firewall-unavailable", "FirewallHealth")):
                rule = metrics[key]
                self.assertEqual((rule["metricName"], rule["operator"], rule["threshold"], rule["window"],
                                  rule["frequency"], rule["severity"]),
                                 (metric, "LessThanOrEqual", 0, "PT1M", "PT1M", 1))
            for key in ("agw-unhealthy-backend", "firewall-unhealthy"):
                self.assertEqual(evaluate(metrics[key]["window"]), "PT1M" if switched else "PT5M")

    def test_capture_backlog_alert_uses_one_delivery_path_at_a_time(self):
        metrics = next(item for item in self.template["resources"] if item["type"] == "Microsoft.Insights/metricAlerts")
        logs = next(item for item in self.template["resources"] if item["type"] == "Microsoft.Insights/scheduledQueryRules")
        params = {"location": "synthetic", "payloadAuditMonitoring": {"eventHubNamespaceId": "/synthetic/events"}}
        direct = PolicyExpression(self.variables["captureBacklogMetrics"], self.variables)
        self.assertEqual(direct.evaluate({**params, "payloadAuditMonitoring": {}}), [])
        rule, = PolicyExpression(self.variables["captureBacklogMetrics"], self.variables).evaluate(params)
        self.assertEqual((rule["key"], rule["scope"], rule["metricName"], rule["aggregation"], rule["operator"],
                          rule["threshold"], rule["window"], rule["frequency"], rule["severity"]),
                         ("payload-capture-backlog", "/synthetic/events", "CaptureBacklog", "Minimum",
                          "GreaterThan", 0, "PT30M", "PT5M", 3))
        for switched in (False, True):
            for log_alerts in (False, True):
                params.update(japaneseNotificationsEnabled=switched, enableLogAlerts=log_alerts)
                for resource, variable, cases in [
                    (metrics, "metricDefinitions", [(rule["key"], not switched), ("firewall-unhealthy", True)]),
                    (logs, "queryDefinitions", [("payload-capture-stalled", switched),
                                                ("payload-capture-delayed", switched),
                                                ("payload-capture-failed", True), ("payload-audit-gap", True),
                                                ("apim-gateway-logs-missing", log_alerts)]),
                ]:
                    reader = PolicyExpression(resource["properties"]["enabled"], self.variables,
                                              cache={variable: [{"key": key} for key, _ in cases]})
                    for index, (key, expected) in enumerate(cases):
                        with self.subTest(switched=switched, logs=log_alerts, key=key):
                            self.assertIs(reader.evaluate(params, index), expected)

    def test_log_query_union_uses_parenthesized_empty_inputs(self):
        rendered = json.dumps(self.variables)
        tables = re.findall(r"union isfuzzy=true (\w+), \(datatable\([^)]*\)\[\]\)", rendered)
        self.assertEqual(Counter(tables), {
            "ApiManagementGatewayLogs": 3,
            "AzureMetrics": 2,
            "ContainerAppConsoleLogs": 3,
            "AZMSArchiveLogs": 1,
            "AGWAccessLogs": 1,
        })


if __name__ == "__main__":
    unittest.main()
