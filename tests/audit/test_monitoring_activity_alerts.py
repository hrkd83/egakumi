"""合成した構成で、監視条件と標準 Action Group への経路を検証する。

Azure への配備、KQL の実データによる評価、実際の通知到着はこの試験の対象外。
"""
from collections import Counter
import json
import re
import unittest

from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep


GROUP = "Microsoft.Insights/actionGroups/ag-fixture-ops"
TAGS = {"azd-product": "sample", "azd-env-name": "sandbox"}


class AlertExpression(PolicyExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[:2] == ("call", "subscription"):
            return {"id": "<SUBSCRIPTION_SCOPE>"}
        if tree[:2] in (("call", "resourceId"), ("call", "subscriptionResourceId")):
            path = "/".join(self.evaluate(parameters, index, arg, bindings) for arg in tree[2])
            return "<SUBSCRIPTION_SCOPE>/providers/" + path if tree[1] == "subscriptionResourceId" else path
        return super().evaluate(parameters, index, tree, bindings)


class MonitoringActivityAlertTests(unittest.TestCase):
    """Bicepの構文だけでなく、生成後の監視条件の契約も確認する。"""

    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep('infra/modules/monitoring/monitoring-bindings.bicep')
        cls.variables = cls.template["variables"]

    def activity(self):
        params = {
            "resourceStem": "fixture", "resourceGroupIds": ["/synthetic/resourceGroups/fixture-group"],
            "appGatewayId": "fixture-edge", "apimId": "fixture-apim", "firewallId": "fixture-firewall",
            "storage": {"collectPlatform": {"id": "fixture-platform"},
                        "collectDocumentIntelligence": {"id": "fixture-document"}},
            "monitoring": {"workspaceId": "fixture-workspace"}, "tags": TAGS,
        }
        expr = AlertExpression("[variables('activityDefinitions')]", self.variables)
        definitions = expr.evaluate(params)
        alert, = [r for r in self.template["resources"] if r["type"].endswith("/activityLogAlerts")]
        self.assertEqual(alert["location"], "global")
        self.assertEqual(expr.resolve(alert["copy"]["count"], params), len(definitions))
        return {row["key"]: expr.resolve(alert["properties"], params, i) for i, row in enumerate(definitions)}

    @staticmethod
    def matches(row, operation, status, group="fixture-group", target=""):
        event = {"category": "Administrative", "operationName": operation, "status": status,
                 "resourceGroup": group, "resourceId": target}
        return all(any(event[item["field"]] == item["equals"] for item in group.get("anyOf", [group]))
                   for group in row["condition"]["allOf"])

    def test_direct_administrative_email_is_scoped_to_successful_deletions(self):
        rules = self.activity()
        for suffix, operation, scopes in (
                ("storage-changed", "Microsoft.Storage/storageAccounts/delete",
                 ["fixture-platform", "fixture-document"]),
                ("pipeline-changed-diagnostic-delete", "Microsoft.Insights/diagnosticSettings/delete",
                 ["<SUBSCRIPTION_SCOPE>"]),
                ("pipeline-changed-export-delete", "Microsoft.OperationalInsights/workspaces/dataexports/delete",
                 ["fixture-workspace"])):
            with self.subTest(operation=operation):
                row = rules["audit-" + suffix]
                self.assertEqual(row["scopes"], scopes)
                self.assertIn({"field": "operationName", "equals": operation}, row["condition"]["allOf"])
                self.assertTrue(self.matches(row, operation, "Succeeded"))
                self.assertFalse(self.matches(row, operation, "Failed"))
                self.assertFalse(self.matches(row, operation, "Started"))
                self.assertFalse(self.matches(row, operation.replace("/delete", "/write"), "Succeeded"))
        diag = rules["audit-pipeline-changed-diagnostic-delete"]
        op = "Microsoft.Insights/diagnosticSettings/delete"
        subscription_setting = "<SUBSCRIPTION_SCOPE>/providers/Microsoft.Insights/diagnosticSettings/diag-fixture-activity"
        self.assertTrue(self.matches(diag, op, "Succeeded", "", subscription_setting))
        self.assertFalse(self.matches(diag, op, "Succeeded", "", subscription_setting + "-foreign"))
        self.assertFalse(self.matches(diag, op, "Succeeded", "foreign-group"))

    def test_activity_alerts_reach_the_standard_action_group(self):
        rules = self.activity()
        self.assertEqual(rules["service-health"]["scopes"], ["<SUBSCRIPTION_SCOPE>"])
        self.assertEqual(rules["resource-health"]["scopes"], ["fixture-edge", "fixture-apim", "fixture-firewall"])
        for key, rule in rules.items():
            with self.subTest(key=key):
                self.assertIs(rule["enabled"], True)
                self.assertEqual(rule["actions"], {"actionGroups": [{"actionGroupId": GROUP}]})
                self.assertIn("[sample][sandbox]", rule["description"])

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
            "networkResourceIds": ["/synthetic/network"], "resourceStem": "fixture",
            "resourceGroupIds": ["/synthetic/resourceGroups/fixture-group"],
            "storage": {"collectPlatform": {"name": "fixtureplatform", "id": "/synthetic/platform"},
                        "collectDocumentIntelligence": {"name": "fixturedocument", "id": "/synthetic/document"},
                        "retentionInDays": 90},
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
        reader = AlertExpression(self.variables["queryDefinitions"], self.variables,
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
            ("payload-capture-failed", "PT30M", 2, [
                "union isfuzzy=true AZMSArchiveLogs", '| where _ResourceId =~ "/synthetic/events"']),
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

    def test_outages_have_shorter_windows(self):
        metrics = {row["key"]: row for row in self.variables["metrics"]}
        for key, metric in (("agw-no-healthy-backend", "HealthyHostCount"),
                            ("firewall-unavailable", "FirewallHealth")):
            rule = metrics[key]
            self.assertEqual((rule["metricName"], rule["operator"], rule["threshold"], rule["window"],
                              rule["frequency"], rule["severity"]),
                             (metric, "LessThanOrEqual", 0, "PT1M", "PT1M", 1))
        for key in ("agw-unhealthy-backend", "firewall-unhealthy"):
            self.assertEqual(metrics[key]["window"], "PT5M")

    def test_management_events_are_grouped_after_the_retry_window(self):
        rules = self.log_rules()
        failure = rules["management-failed"]
        changes = rules["protection-changed"]
        for row in (failure, changes):
            query = row["query"]
            self.assertIn('let Groups = dynamic(["/synthetic/resourceGroups/fixture-group"]);', query)
            self.assertIn('let Networks = dynamic(["/synthetic/network","/synthetic/gateway"]);', query)
            self.assertIn('let Archives = dynamic(["/synthetic/platform","/synthetic/document"]);', query)
            self.assertIn('GroupId in~ (Groups) or Target =~ ActivityDiagnostic', query)
            self.assertIn('Parent in~ (Archives)', query)
            self.assertIn('Parent in~ (Networks)', query)
            self.assertEqual(row["threshold"], 0)
            self.assertEqual(row["aggregation"], "Count")
        self.assertEqual(failure["range"], "PT1H")
        for clause in ("TimeGenerated between (ago(45m) .. now())",
                       "LastFailure=maxif(TimeGenerated, Failed and TimeGenerated <= ago(15m))",
                       "LastSuccess=maxif(TimeGenerated, not(Failed)) by Area, Target, Operation, Actor",
                       "isnull(LastSuccess) or LastSuccess <= LastFailure"):
            self.assertIn(clause, failure["query"])
        self.assertTrue(failure["query"].strip().endswith("| summarize Unresolved=count() by Area"))
        for clause in ("let RetentionDays = 90;", "where not(Failed)", "Config.allowBlobPublicAccess",
                       "Config.immutabilityPeriodSinceCreationInDays", "Config.networkAcls.defaultAction",
                       "Config.roleDefinitionId", "Config.sourceAddressPrefix", "Config.enable", "Config.logs"):
            self.assertIn(clause, changes["query"])
        self.assertTrue(changes["query"].strip().endswith("| summarize Changes=count() by Area"))

    def test_archive_defaults_keep_the_monitor_integration_available(self):
        base = compile_bicep("infra/modules/monitoring/monitoring.bicep")
        accounts, = [r for r in base["resources"] if r["type"] == "Microsoft.Storage/storageAccounts"]
        defaults = accounts["properties"]
        self.assertIs(defaults["allowSharedKeyAccess"], True)
        self.assertIs(defaults["allowBlobPublicAccess"], False)
        self.assertEqual(defaults["networkAcls"]["defaultAction"], "Deny")
        checks = self.log_rules()["protection-changed"]["query"]
        self.assertIn("tobool(Config.allowSharedKeyAccess) == false", checks)
        self.assertIn('tostring(Config.networkAcls.defaultAction) =~ "Allow"', checks)

    def capture_rules(self, *, enabled=True):
        params = {
            "resourceStem": "fixture", "tags": TAGS, "location": "synthetic", "apimSkuName": "Premium",
            "monitoring": {"workspaceId": "/synthetic/workspace", "auditExportName": "fixture-export"},
            "storage": {"collectPlatform": {"blobServiceId": "/synthetic/platform", "location": "synthetic"},
                        "collectDocumentIntelligence": {"blobServiceId": "/synthetic/document", "location": "synthetic"}},
            "appGatewayId": "/synthetic/gateway", "apimId": "/synthetic/apim", "firewallId": "/synthetic/firewall",
            "payloadAuditMonitoring": {"eventHubNamespaceId": "/synthetic/events"} if enabled else {},
        }
        expr = AlertExpression("[variables('metricDefinitions')]", self.variables)
        alert, = [r for r in self.template["resources"] if r["type"].endswith("/metricAlerts")]
        rules = {}
        for i, definition in enumerate(expr.evaluate(params)):
            props = expr.resolve(alert["properties"], params, i)
            if props["targetResourceType"] != "Microsoft.EventHub/namespaces":
                self.assertEqual(len(props["criteria"]["allOf"]), 1)
                continue
            self.assertIs(props["enabled"], True)
            self.assertIs(props["autoMitigate"], True)
            self.assertEqual(props["scopes"], ["/synthetic/events"])
            self.assertEqual(props["evaluationFrequency"], "PT5M")
            self.assertEqual(props["actions"], [{"actionGroupId": GROUP}])
            self.assertEqual(props["criteria"]["odata.type"], "Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria")
            criteria = props["criteria"]["allOf"]
            self.assertEqual(len({item["name"] for item in criteria}), len(criteria))
            for item in criteria:
                self.assertEqual(item["metricNamespace"], "Microsoft.EventHub/namespaces")
                self.assertEqual(item["criterionType"], "StaticThresholdCriterion")
                self.assertEqual(item["dimensions"], [])
            rules[definition["key"]] = (props["windowSize"], props["severity"], [
                (c["metricName"], c["timeAggregation"], c["operator"], c["threshold"]) for c in criteria
            ])
        return rules

    def test_capture_stopped_requires_backlog_and_no_saved_messages_or_bytes(self):
        self.assertEqual(self.capture_rules()["payload-capture-stopped"], ("PT15M", 1, [
            ("CaptureBacklog", "Minimum", "GreaterThan", 0),
            ("CapturedMessages", "Total", "LessThan", 1),
            ("CapturedBytes", "Total", "LessThan", 1),
        ]))

    def test_capture_backlog_monitors_sustained_wait_even_when_capture_is_running(self):
        self.assertEqual(self.capture_rules(enabled=False), {})
        self.assertEqual(self.capture_rules()["payload-capture-backlog"], ("PT30M", 3, [
            ("CaptureBacklog", "Minimum", "GreaterThan", 0),
        ]))

    def test_payload_alerts_stay_enabled_independently_of_general_log_alerts(self):
        logs = next(item for item in self.template["resources"] if item["type"] == "Microsoft.Insights/scheduledQueryRules")
        rules = list(self.log_rules().values())
        enabled = PolicyExpression(logs["properties"]["enabled"], self.variables, cache={"queryDefinitions": rules})
        for log_alerts in (False, True):
            for index, rule in enumerate(rules):
                key = rule["key"]
                with self.subTest(logs=log_alerts, key=key):
                    self.assertIs(enabled.evaluate({"enableLogAlerts": log_alerts}, index),
                                  log_alerts or key.startswith("payload-"))

    def test_metric_and_log_alerts_are_stateful_and_route_to_the_operator_group(self):
        for name, variable, expected in (
                ("metricAlerts", "metricDefinitions", [{"actionGroupId": GROUP}]),
                ("logAlerts", "queryDefinitions", {"actionGroups": [GROUP]})):
            with self.subTest(kind=name):
                alert, = [r for r in self.template["resources"] if r.get("copy", {}).get("name") == name]
                expr = AlertExpression("[variables('operationsGroupId')]", self.variables,
                                       cache={variable: [{"key": "sample-alert", "metricName": "Requests"}]})
                params = {"resourceStem": "fixture", "tags": TAGS}
                self.assertIs(alert["properties"]["autoMitigate"], True)
                self.assertEqual(expr.resolve(alert["properties"]["actions"], params), expected)
                self.assertIn("[sample][sandbox]", expr.resolve(alert["properties"]["description"], params))

    def test_firewall_ca_checks_are_stateful_and_scoped_to_the_worker_jobs(self):
        template = compile_bicep('infra/modules/firewall-ca/monitoring.bicep')
        expr = AlertExpression("[variables('rules')]", template["variables"])
        params = {
            "environmentResourceId": "/synthetic/ca-env", "resourceStem": "fixture", "ownershipTags": TAGS,
            "workspaceName": "fixture-workspace",
            "environmentCreatedAt": "2025-01-01T00:00:00Z",
            "scheduledJobNames": {"issuer": "ca-issuer", "applier": "ca-applier", "scheduler": "ca-scheduler"},
        }
        alert, = [r for r in template["resources"] if r["type"].endswith("/scheduledQueryRules")]
        grant, = [r for r in template["resources"] if r["type"].endswith("/roleAssignments")]
        self.assertEqual(alert["identity"], {"type": "SystemAssigned"})
        self.assertEqual(alert["copy"]["count"], grant["copy"]["count"])
        self.assertIn("73c42c96-874c-492b-b04d-ab87d138a893", grant["properties"]["roleDefinitionId"])
        rules = {}
        for i, rule in enumerate(expr.evaluate(params)):
            props = expr.resolve(alert["properties"], params, i)
            self.assertIs(props["autoMitigate"], True)
            self.assertIs(props["enabled"], True)
            self.assertEqual(props["actions"], {"actionGroups": [GROUP]})
            self.assertIn("[sample][sandbox]", props["description"])
            self.assertEqual(props["scopes"], ["Microsoft.OperationalInsights/workspaces/fixture-workspace"])
            query = props["criteria"]["allOf"][0]["query"]
            self.assertIn('_ResourceId =~ "/synthetic/ca-env" and ContainerName =~ "worker"', query)
            for name in params["scheduledJobNames"].values():
                self.assertIn(f'JobName startswith "{name}-"', query)
            rules[rule["key"]] = query
        for clause in ("ContainerAppSystemLogs", "BackOff", "Firewall CA execution failed.", '"restored"'):
            self.assertIn(clause, rules["firewall-ca-execution"])
        for clause in ('JobName =~ "ca-scheduler"', "Record.expiresUnix", "arg_max(TimeGenerated, Expires) by Kind",
                       "isnull(Expires)", 'iff(Kind == "root", 850d, 60d)'):
            self.assertIn(clause, rules["firewall-ca-expiry"])
        for clause in ('let EnvironmentCreated = todatetime("2025-01-01T00:00:00Z");',
                       "coalesce(Checked, FirstSeen, EnvironmentCreated) <= ago(26h)",
                       "isnull(FirstSeen) and isnull(EnvironmentCreated)",
                       "Record.renewalCheck", "Record.candidateIssued", 'Outcome in ("rotated", "root-observing"',
                       "ago(26h)", "Requested <= ago(45m)", "Issued <= ago(90m)", "Applied < Issued"):
            self.assertIn(clause, rules["firewall-ca-stale"])

    def test_log_query_union_uses_parenthesized_empty_inputs(self):
        rendered = json.dumps(self.variables)
        tables = re.findall(r"union isfuzzy=true (\w+), \(datatable\([^)]*\)\[\]\)", rendered)
        self.assertEqual(Counter(tables), {
            "ApiManagementGatewayLogs": 3,
            "AzureMetrics": 1,
            "ContainerAppConsoleLogs": 3,
            "AZMSArchiveLogs": 1,
            "AGWAccessLogs": 1,
        })


if __name__ == "__main__":
    unittest.main()
