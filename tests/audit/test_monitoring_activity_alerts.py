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


class AlertExpression(PolicyExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[:2] == ("call", "subscription"):
            return {"id": "<SUBSCRIPTION_SCOPE>"}
        if tree[:2] == ("call", "resourceId"):
            return "/".join(self.evaluate(parameters, index, arg, bindings) for arg in tree[2])
        return super().evaluate(parameters, index, tree, bindings)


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

    def activity(self, live):
        params = {
            "notificationLive": live, "resourceStem": "fixture", "resourceGroupIds": ["fixture-group"],
            "networkResourceIds": ["fixture-network"], "appGatewayId": "fixture-edge",
            "apimId": "fixture-apim", "firewallId": "fixture-firewall",
            "storage": {"collectPlatform": {"id": "fixture-platform"},
                        "collectDocumentIntelligence": {"id": "fixture-document"}},
        }
        expr = AlertExpression("[variables('activityDefinitions')]", self.variables)
        definitions = expr.evaluate(params)
        alert, = [r for r in self.template["resources"] if r["type"].endswith("/activityLogAlerts")]
        return {row["key"]: (row, expr.resolve(alert["properties"]["actions"]["actionGroups"], params, i))
                for i, row in enumerate(definitions)}

    @staticmethod
    def matches(row, operation, status):
        event = {"category": "Administrative", "operationName": operation,
                 "resourceProvider": operation.split("/")[0], "status": status}
        return all(any(event[item["field"]] == item["equals"] for item in group.get("anyOf", [group]))
                   for group in row["conditions"])

    def test_subscription_operation_filter_is_a_direct_allof_leaf(self):
        for live in (False, True):
            rules = self.activity(live)
            for item in self.variables["pipelineOperations"]:
                with self.subTest(operation=item["key"], live=live):
                    row, groups = rules["audit-pipeline-changed-" + item["key"]]
                    operation = item["operationName"]
                    self.assertEqual(row["scopes"], ["<SUBSCRIPTION_SCOPE>"])
                    self.assertIn({"field": "operationName", "equals": operation}, row["conditions"])
                    self.assertTrue(groups and self.matches(row, operation, "Failed"))
                    self.assertFalse(self.matches(row, operation, "Started"))
                    expected = not live or item["key"] == "diagnostic-delete"
                    self.assertEqual(self.matches(row, operation, "Succeeded"), expected)

    def test_standard_alerts_keep_successful_changes_until_cutover_and_always_send_failures(self):
        for live in (False, True):
            rules = self.activity(live)
            network = self.variables["networkOperations"]
            storage = ["Microsoft.Storage/storageAccounts" + subresource + "/" + action
                       for subresource in ("", "/blobServices", "/blobServices/containers",
                                           "/blobServices/containers/immutabilityPolicies", "/managementPolicies")
                       for action in ("write", "delete")]
            roles = ["Microsoft.Authorization/roleAssignments/" + op for op in ("write", "delete")]
            for name, operations in (("network-config-changed", network), ("audit-storage-changed", storage),
                                     ("access-changed", roles)):
                row, groups = rules[name]
                self.assertEqual(len(groups), 1)
                for operation in operations:
                    with self.subTest(name=name, operation=operation, live=live):
                        self.assertTrue(self.matches(row, operation, "Failed"))
                        self.assertFalse(self.matches(row, operation, "Started"))
                        self.assertEqual(self.matches(row, operation, "Succeeded"), not live)
            if live:
                self.assertFalse(self.matches(rules["audit-storage-changed"][0], roles[0], "Failed"))
            else:
                self.assertEqual(rules["audit-storage-changed"][0]["conditions"], self.variables["terminalAdministrative"])
            for name in ("service-health", "resource-health"):
                self.assertEqual(bool(rules[name][1]), not live)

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
        for _, groups in self.activity(False).values():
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

    def test_standard_email_stays_enabled_and_outages_have_shorter_windows(self):
        group = next(item for item in self.template["resources"] if item["type"] == "Microsoft.Insights/actionGroups")
        self.assertIs(group["properties"]["enabled"], True)
        metrics = {row["key"]: row for row in self.variables["metrics"]}
        for key, metric in (("agw-no-healthy-backend", "HealthyHostCount"),
                            ("firewall-unavailable", "FirewallHealth")):
            rule = metrics[key]
            self.assertEqual((rule["metricName"], rule["operator"], rule["threshold"], rule["window"],
                              rule["frequency"], rule["severity"]),
                             (metric, "LessThanOrEqual", 0, "PT1M", "PT1M", 1))
        for key in ("agw-unhealthy-backend", "firewall-unhealthy"):
            self.assertEqual(metrics[key]["window"], "PT5M")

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
        self.assertIs(metrics["properties"]["enabled"], True)
        for log_alerts in (False, True):
            cases = [("payload-capture-stalled", False), ("payload-capture-delayed", False),
                     ("payload-capture-failed", True), ("payload-audit-gap", True),
                     ("apim-gateway-logs-missing", log_alerts)]
            reader = PolicyExpression(logs["properties"]["enabled"], self.variables,
                                      cache={"queryDefinitions": [{"key": key} for key, _ in cases]})
            for index, (key, expected) in enumerate(cases):
                with self.subTest(logs=log_alerts, key=key):
                    self.assertIs(reader.evaluate({**params, "enableLogAlerts": log_alerts}, index), expected)

    def test_only_the_replaced_standard_email_actions_are_removed_and_restored(self):
        metrics = next(item for item in self.template["resources"] if item["type"].endswith("/metricAlerts"))
        logs = next(item for item in self.template["resources"] if item["type"].endswith("/scheduledQueryRules"))
        self.assertFalse(self.template["parameters"]["notificationLive"]["defaultValue"])
        archive = {"key": "audit-foundry-example-blob-availability"}
        metrics_list = [*self.variables["metrics"], archive, {"key": "apim-capacity-high"},
                        {"key": "payload-capture-backlog"}, {"key": "other-metric"}]
        log_list = [*self.log_rules().values(), {"key": "other-log"}]
        cache = {"metricDefinitions": metrics_list, "auditCollectorMetrics": [archive], "queryDefinitions": log_list}
        for live in (False, True, False):
            params = {"notificationLive": live, "resourceStem": "fixture"}
            expr = AlertExpression("[true()]", self.variables, cache=cache.copy())
            for rule, definitions in ((metrics, metrics_list), (logs, log_list)):
                for index, row in enumerate(definitions):
                    with self.subTest(key=row["key"], live=live):
                        actions = expr.resolve(rule["properties"]["actions"], params, index)
                        groups = actions if rule is metrics else actions["actionGroups"]
                        retained = row["key"] in {"appi-ingestion-high", "other-log", "other-metric"}
                        self.assertEqual(len(groups), int(not live or retained))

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
