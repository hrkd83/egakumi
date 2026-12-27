"""標準通知の個別切替を合成ARMで確認する。実際の配信は対象外。"""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deployment.helpers import notification_alerts as alerts
from operations.common import OperationError
from tests.audit.test_monitoring_activity_alerts import AlertExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


class Fixture:
    def __init__(self, *, full=True):
        self.config = {
            "resourceStem": "fixture", "subscriptionId": "test", "productName": "demo", "environmentName": "test",
            "resourceGroupNames": {key: "demo-" + key for key in ("id", "nw", "monitor", "svc", "maint")},
            "network": {"subnetPrefixes": {"acme": {}, "inspection": {}, "relay": {}} if full else {}},
            "monitoring": {"notificationSettings": {"phase": "live"}, "enableLogAlerts": True,
                           "operatorEmailAddresses": ["ops@example.invalid"]},
            "services": {"apimSkuName": "Premium" if full else "Developer"},
        }
        groups = {name: "/subscriptions/test/resourceGroups/" + group
                  for name, group in self.config["resourceGroupNames"].items()}
        monitor = groups["monitor"] + "/providers/"
        network = groups["nw"] + "/providers/Microsoft.Network/"
        apim = groups["svc"] + "/providers/Microsoft.ApiManagement/service/apim-fixture"
        workspace = monitor + "Microsoft.OperationalInsights/workspaces/log-fixture"
        keys = ["collectPlatform", "collectDocumentIntelligence"]
        if full:
            keys.append("collectFoundry-primary-test")
        storage = {"collectorKeys": keys}
        for i, key in enumerate(keys):
            resource = monitor + "Microsoft.Storage/storageAccounts/example" + str(i)
            storage[key] = {"id": resource, "blobServiceId": resource + "/blobServices/default", "location": "test"}
        self.saved = {
            "resourceStem": "fixture", "resourceGroup": "demo-monitor", "resourceGroupIds": list(groups.values()),
            "storage": storage, "monitoring": {"workspaceId": workspace}, "apimId": apim, "enableLogAlerts": True,
            "apimSkuName": self.config["services"]["apimSkuName"], "firewallId": network + "azureFirewalls/afw-fixture",
            "networkResourceIds": [network + "virtualNetworks/vnet-fixture", network + "azureFirewalls/afw-fixture"],
            "payloadAuditMonitoring": {"eventHubNamespaceId": monitor + "Microsoft.EventHub/namespaces/evhns-fixture-audit"} if full else {},
            "certificateMonitoring": {"jobName": "example"} if full else {},
        }
        self.state = {"storage": storage, "monitoring": self.saved["monitoring"], "serviceResourceIds": {"apim": apim},
                      "outputs": {"ingressMonitoringPlan": self.saved}}
        self.tags = {"azd-product": "demo", "azd-env-name": "test", "module": "monitor"}
        self.group = {"tags": self.tags, "properties": {"enabled": True, "emailReceivers": [
            {"emailAddress": "ops@example.invalid", "status": "Enabled"}]}}
        self.resources, self.by_key, self.writes = {}, {}, []
        self.fault = None
        self.etag = True
        for rule in alerts._rules(self):
            prefix, kind, _ = alerts._TYPES[rule.kind]
            key = rule.key
            target = monitor + kind + "/" + prefix + "-fixture-" + key
            props = {"scopes": list(rule.scopes), "enabled": True,
                     "description": "retain", "severity": 3}
            body = {"id": target, "type": kind, "location": "global", "properties": props, "tags": dict(self.tags)}
            group = monitor + "Microsoft.Insights/actionGroups/ag-fixture-"
            ops = group + "ops"
            destinations = [{"actionGroupId": ops}]
            if rule.kind == "metric":
                props.update(actions=destinations, criteria={"allOf": [{
                    "name": key, "metricName": rule.metric, "threshold": 47, "criterionType": "StaticThresholdCriterion",
                }]})
            elif rule.kind == "activity":
                props.update(actions={"actionGroups": destinations}, condition={"allOf": rule.standard})
            elif rule.kind == "normal":
                body["kind"] = "SimpleLogAlert"
                props.update(displayName=key.removesuffix("-normal") + " maintenance result",
                             actions={"actionGroups": [group + "cert"], "actionProperties": {"Email.Subject": "keep"}},
                             criteria={"allOf": [{"query": 'Logs | where Log startswith "certificate-maintenance:"'}]})
            else:
                body["kind"] = "LogAlert"
                props.update(displayName="Firewall CA execution failure" if key == "firewall-ca-execution" else key,
                             actions={"actionGroups": [ops]}, criteria={"allOf": [{
                                 "query": rule.standard or "Logs | count", "operator": "GreaterThan", "threshold": 8}]})
            self.resources[target] = self.by_key[key] = body

    def verify_resource(self, path, api, *, expected_type):
        return deepcopy(self.group)

    def request(self, method, path, api, *, body=None, headers=None):
        current = self.resources[path]
        if method == "GET":
            return {"statusCode": 200, "body": deepcopy(current), "headers": {"ETag": '"fixture"'} if self.etag else {}}
        if headers != ({"If-Match": '"fixture"'} if self.etag else None):
            raise AssertionError("missing If-Match")
        self.writes.append((method, path, body))
        if self.fault == ("reject", len(self.writes)):
            return {"statusCode": 412}
        if method == "PUT":
            current.update(deepcopy(body))
        else:
            current["properties"].update(deepcopy(body["properties"]))
        if self.fault == ("drift", len(self.writes)):
            current["properties"]["severity"] = 0
        if self.fault == "empty-webhook":
            actions = current["properties"]["actions"]
            if isinstance(actions, list) and actions:
                actions[0]["webHookProperties"] = {}
            if "activityLogAlerts" in path and actions["actionGroups"]:
                actions["actionGroups"][0]["webhookProperties"] = None
        return {"statusCode": 202, "headers": {"Retry-After": "0"}}


class HealthFixture(Fixture):
    def __init__(self, *, at=None, history=(0,)):
        super().__init__()
        self.jobs, self.health, self.executions = {}, {}, {}
        self.transport = SimpleNamespace(request=self.execution_request)
        self.page = None
        self.queries = []
        self.counts = {"notify": [0, 1], "mail": [0, 1], "watch": [0, 1]}
        self.partial = False
        workspace = self.state["monitoring"]["workspaceId"]
        storage = "st" + self.config["resourceStem"].replace("-", "") + "cert"
        base = f"https://{storage}.blob.core.windows.net/"
        monitor = workspace.split("/providers/", 1)[0] + "/providers/Microsoft.Insights/"
        svc = "/subscriptions/test/resourceGroups/demo-svc/providers/Microsoft.App/"
        app = "/subscriptions/test/resourceGroups/demo-monitor/providers/Microsoft.App/"
        for key, suffix, env, container, cron, offset in (
            ("notify", "notification", "certificate", "notification-worker", "*/5 * * * *", 0),
            ("mail", "sender", "mail", "notification-sender", "1-59/5 * * * *", 1),
            ("watch", "watch", "mail", "notification-watch", "2-59/5 * * * *", 2),
        ):
            name = "caj-fixture-" + key
            job = app + "jobs/" + name
            environment = (svc if key == "notify" else app) + "managedEnvironments/cae-fixture-" + env
            settings = {"NOTIFICATION_ENABLED": "true", "NOTIFICATION_MODE": {"notify": "monitor", "mail": "send", "watch": "watch"}[key],
                        "NOTIFICATION_STATE_URL": base + "notifications/state.json",
                        "NOTIFICATION_OUTBOX_URL": base + "notification-outbox/queue.json", "NOTIFICATION_PROBE_ONLY": "false"}
            props = {
                "provisioningState": "Succeeded", "environmentId": environment,
                "configuration": {"triggerType": "Schedule", "scheduleTriggerConfig": {"cronExpression": cron}},
                "template": {"containers": [{"name": container, "env": [{"name": k, "value": v} for k, v in settings.items()]}]},
            }
            self.jobs[key] = {"tags": {**self.tags, "module": "monitor"}, "properties": props}
            source = alerts._health_source(environment, name, container)
            criteria = {"allOf": [{"query": alerts._health_query(source, container), "timeAggregation": "Count",
                                   "operator": "GreaterThan", "threshold": 0,
                                   "failingPeriods": {"numberOfEvaluationPeriods": 1, "minFailingPeriodsToAlert": 1}}]}
            target = monitor + "scheduledQueryRules/la-fixture-" + suffix + "-health"
            self.resources[target] = self.health[key] = {
                "id": target, "type": "Microsoft.Insights/scheduledQueryRules", "kind": "LogAlert", "tags": dict(self.tags),
                "identity": {"type": "SystemAssigned"},
                "properties": {
                    "scopes": [workspace], "enabled": True, "autoMitigate": True, "severity": 1,
                    "evaluationFrequency": "PT5M", "windowSize": "PT15M", "criteria": criteria,
                    "actions": {"actionGroups": []},
                },
            }
            minute = int((at or datetime.now(timezone.utc)).timestamp() // 60)
            latest = minute - 1 - (minute - 1 - offset) % 5
            self.executions[key] = {"value": []}
            for age in history:
                slot = latest - age
                start = datetime.fromtimestamp(slot * 60, tz=timezone.utc)
                execution = f"{name}-{slot}"
                self.executions[key]["value"].append({
                    "id": job + "/executions/" + execution, "name": execution,
                    "properties": {"startTime": start.isoformat(), "endTime": (start + timedelta(seconds=30)).isoformat(),
                                   "status": "Succeeded"},
                })
        self.healthy_logs = {key: runs["value"][0]["name"] for key, runs in self.executions.items()}

    def verify_resource(self, path, api, *, expected_type):
        if expected_type == "Microsoft.App/jobs":
            return self.jobs[path.rsplit("-", 1)[1]]
        if not path.endswith("/ag-fixture-notification-health"):
            raise AssertionError("expected a dedicated group")
        return super().verify_resource(path, api, expected_type=expected_type)

    def execution_request(self, method, url, *, body=None, headers=None):
        path, _, query = url.partition("?")
        if method != "GET" or not path.endswith("/executions"):
            raise AssertionError("expected execution list")
        key = path.split("/")[-2].rsplit("-", 1)[1]
        if self.page and key == "mail" and "$skiptoken=" not in query:
            target = url if self.page == "next" else url.replace("/jobs/", "/other/")
            return {"statusCode": 200, "body": {"value": [], "nextLink": target + "&$skiptoken=2"}}
        return {"statusCode": 200, "body": self.executions[key]}

    def request(self, method, path, api, *, body=None, headers=None):
        if method == "POST" and path == self.state["monitoring"]["workspaceId"] + "/query":
            query = body["query"]
            self.queries.append(query)
            key = "notify" if "notification-worker" in query else "watch" if "notification-watch" in query else "mail"
            execution = self.healthy_logs[key]
            failed, healthy = self.counts[key]
            if f'JobName =~ "{execution}" or ContainerGroupName startswith "{execution}-"' not in query:
                healthy = 0
            result = {"tables": [{"columns": [{"name": "Failed"}, {"name": "Healthy"}], "rows": [[failed, healthy]]}]}
            if self.partial:
                result["error"] = {"code": "PartialError"}
            return {"statusCode": 200, "body": result}
        return super().request(method, path, api, body=body, headers=headers)


class IndependentHealthTests(unittest.TestCase):
    def test_empty_scheduled_actions_may_be_omitted_by_arm(self):
        ctx = HealthFixture()
        del ctx.health["watch"]["properties"]["actions"]
        ctx.health["mail"]["properties"]["actions"] = {}
        self.assertEqual(alerts.guard_health_rules(ctx), 0)
        alerts.verify_health(ctx)
        for value in (None, [], {"actionGroups": None}, {"customProperties": {"keep": "value"}}):
            ctx.health["watch"]["properties"]["actions"] = value
            with self.subTest(value=value), self.assertRaises(OperationError):
                alerts.guard_health_rules(ctx)

    def test_omitted_empty_log_routes_are_stable_after_patch(self):
        ctx = Fixture()
        request = ctx.request

        def omit_empty(method, path, api, **kwargs):
            response = request(method, path, api, **kwargs)
            if method == "GET" and "scheduledQueryRules" in path:
                props = response["body"]["properties"]
                if props["actions"]["actionGroups"] == []:
                    del props["actions"]["actionGroups"]
                    if not props["actions"]:
                        del props["actions"]
            return response

        ctx.request = omit_empty
        alerts.apply(ctx, alerts.plan(ctx))
        self.assertEqual(alerts.summary(alerts.plan(ctx))["changes"], 0)
        props = ctx.by_key["public-tls-normal"]["properties"]
        self.assertEqual(props["actions"]["actionProperties"], {"Email.Subject": "keep"})

    def test_existing_health_rules_require_owned_unchanged_routes_and_definitions(self):
        for case in ("current", "legacy", "other", "foreign", "subject", "query", "target", "extra", "group"):
            with self.subTest(case=case):
                ctx = HealthFixture()
                body = ctx.health["mail"]
                actions = body["properties"]["actions"]
                if case != "current":
                    actions.update(actionGroups=[alerts._group_id(ctx, "notification-health")],
                                   actionProperties={"Email.Subject": "[通知基盤] fixture / 日本語メール送信ジョブの実行状況"})
                if case == "other":
                    actions["actionGroups"][0] += "-other"
                elif case == "foreign":
                    ctx.health["watch"]["tags"]["module"] = "other"
                elif case == "subject":
                    actions["actionProperties"]["Email.Subject"] = "other"
                elif case == "query":
                    ctx.health["notify"]["properties"]["criteria"]["allOf"][0]["query"] = "Other"
                elif case == "target":
                    body["id"] += "-other"
                elif case == "extra":
                    actions["customProperties"] = {"keep": "value"}
                elif case == "group":
                    ctx.group["properties"]["emailReceivers"].clear()
                if case in ("current", "legacy"):
                    self.assertEqual(alerts.guard_health_rules(ctx), int(case == "legacy"))
                else:
                    with self.assertRaises(OperationError):
                        alerts.guard_health_rules(ctx)
                self.assertFalse(ctx.writes)

    def test_health_queries_check_the_compiled_alert_definitions(self):
        class DeliveryExpression(AlertExpression):
            def evaluate(self, parameters, index=0, tree=None, bindings=None):
                tree = self.tree if tree is None else tree
                if tree[:2] == ("call", "reference"):
                    return {"outputs": {key: {"value": parameters[key]} for key in ("jobName", "environmentId")}}
                return super().evaluate(parameters, index, tree, bindings)

        for module, key, container in (("runtime", "notify", "notification-worker"),):
            template = compile_bicep(f"infra/modules/monitoring/notification-{module}.bicep")
            job = "caj-fixture-" + key
            params = {"stem": "fixture", "jobName": job, "environmentId": "fixture-environment"}
            rule, = [item for item in template_resources(template)
                     if item["type"] == "Microsoft.Insights/scheduledQueryRules"]
            query = rule["properties"]["criteria"]["allOf"][0]["query"]
            expected = DeliveryExpression(query, template["variables"]).evaluate(params)
            source = alerts._health_source(params["environmentId"], job, container)
            self.assertEqual(alerts._health_query(source, container), expected)

    def test_three_scheduled_successes_require_only_aggregate_logs(self):
        ctx = HealthFixture()
        ctx.executions["notify"]["value"][0]["properties"]["triggerType"] = "Schedule"
        ctx.executions["mail"]["value"].insert(0, {
            "name": "caj-fixture-mail-in-progress",
            "properties": {"startTime": datetime.now(timezone.utc).isoformat(), "status": "Running"},
        })
        self.assertIsNone(alerts.verify_health(ctx))
        self.assertEqual(len(ctx.queries), 3)
        for query in ctx.queries:
            self.assertIn("ago(15m)", query)
            self.assertIn("| summarize Failed=countif", query)
            self.assertIn("Healthy=countif", query)
            self.assertNotIn("project", query)
        self.assertFalse(ctx.writes)

    def _scheduled_history(self):
        at = datetime(2030, 1, 1, 12, 3, tzinfo=timezone.utc)
        self.enterContext(patch.object(alerts, "datetime", wraps=datetime)).now.return_value = at
        return HealthFixture(at=at, history=(0, 10, 5, 15)), at

    def test_delayed_log_matches_an_earlier_completed_schedule_by_full_execution_name(self):
        ctx, at = self._scheduled_history()
        latest, earlier, previous, expired = ctx.executions["notify"]["value"]
        job_id = latest["id"].split("/executions/")[0]
        names = tuple(run["name"] for run in (latest, previous, earlier))
        self.assertEqual(alerts._recent_executions(ctx, job_id, 0), names)
        ctx.healthy_logs["notify"] = earlier["name"]
        alerts.verify_health(ctx, since=at - timedelta(minutes=14))
        query = ctx.queries[0]
        self.assertIn(" or ".join(f'(JobName =~ "{name}" or ContainerGroupName startswith "{name}-")'
                                for name in names), query)
        self.assertNotIn(expired["name"], query)
        self.assertIn('Failed=countif(Log == "notification-worker:failed"),', query)
        ctx.counts["notify"] = [1, 1]
        with self.assertRaises(OperationError):
            alerts.verify_health(ctx)
        self.assertFalse(ctx.writes)

    def test_logs_outside_window_or_before_deployment_cannot_prove_health(self):
        ctx, at = self._scheduled_history()
        latest, earlier, _, expired = ctx.executions["notify"]["value"]
        for name, minutes in ((expired["name"], 20), (earlier["name"], 10), (latest["name"][:-1], 14)):
            with self.subTest(name=name):
                ctx.healthy_logs["notify"] = name
                with self.assertRaises(OperationError):
                    alerts.verify_health(ctx, since=at - timedelta(minutes=minutes))
                self.assertNotIn(f'JobName =~ "{name}"', ctx.queries[-1])
        self.assertFalse(ctx.writes)

    def test_one_healthy_run_cannot_hide_a_failed_or_manual_execution(self):
        ctx, _ = self._scheduled_history()
        latest, earlier, previous, _ = ctx.executions["notify"]["value"]
        ctx.healthy_logs["notify"] = previous["name"]
        for run, change in ((latest, {"status": "Failed"}), (latest, {"triggerType": "Manual"}),
                            (earlier, {"triggerType": "Manual"}), (earlier, {"endTime": None})):
            with self.subTest(run=run["name"], change=change), patch.dict(run["properties"], change):
                with self.assertRaises(OperationError):
                    alerts.verify_health(ctx)
        self.assertFalse(ctx.queries or ctx.writes)

    def test_unsuccessful_execution_does_not_require_an_end_time(self):
        ctx = HealthFixture()
        record = ctx.executions["notify"]["value"][0]
        job_id = record["id"].split("/executions/")[0]
        props = record["properties"]
        del props["endTime"]
        for status in ("Failed", "Stopped", "Unknown", None):
            with self.subTest(status=status):
                props["status"] = status
                with self.assertRaisesRegex(OperationError, "did not succeed"):
                    alerts._recent_executions(ctx, job_id, 0)
                with self.assertRaises(OperationError):
                    alerts.verify_health(ctx)
        self.assertFalse(ctx.queries or ctx.writes)

    def test_success_requires_valid_start_and_end_times_in_order(self):
        ctx = HealthFixture()
        record = ctx.executions["notify"]["value"][0]
        job_id = record["id"].split("/executions/")[0]
        original = record["properties"]
        for key in ("startTime", "endTime"):
            for value in (None, "", 1, "invalid", "2025-02-30T00:00:00Z", original[key].split("+")[0]):
                with self.subTest(key=key, value=value):
                    props = record["properties"] = dict(original)
                    if value is None:
                        del props[key]
                    else:
                        props[key] = value
                    with self.assertRaises(OperationError):
                        alerts._recent_executions(ctx, job_id, 0)
        start = datetime.fromisoformat(original["startTime"])
        for end in (start - timedelta(seconds=1), datetime.now(timezone.utc) + timedelta(minutes=5)):
            with self.subTest(end=end):
                record["properties"] = {**original, "endTime": end.isoformat()}
                with self.assertRaises(OperationError):
                    alerts._recent_executions(ctx, job_id, 0)
        record["properties"] = {**original, "endTime": original["endTime"].replace("+00:00", ".1234567Z")}
        self.assertEqual(alerts._recent_executions(ctx, job_id, 0), (record["name"],))
        self.assertFalse(ctx.queries or ctx.writes)

    def test_execution_pages_must_stay_under_the_same_job(self):
        ctx = HealthFixture()
        ctx.page = "next"
        alerts.verify_health(ctx)
        self.assertEqual(len(ctx.queries), 3)
        ctx.page = "other"
        with self.assertRaises(OperationError):
            alerts.verify_health(ctx)
        self.assertFalse(ctx.writes)

    def test_missing_independent_health_route_stops_before_query(self):
        for case in ("scope", "action", "enabled", "criteria", "query", "schedule", "manual", "probe", "phase"):
            with self.subTest(case=case):
                ctx = HealthFixture()
                props = ctx.health["mail"]["properties"]
                job = ctx.jobs["mail"]["properties"]
                if case == "scope":
                    props["scopes"][0] += "-other"
                elif case == "action":
                    props["actions"]["actionGroups"] = ["ag-fixture-ops"]
                elif case == "enabled":
                    ctx.health["notify"]["properties"]["enabled"] = False
                elif case == "criteria":
                    props["criteria"]["allOf"][0]["threshold"] = 1
                elif case == "query":
                    props["criteria"]["allOf"][0]["query"] = "Other | count"
                elif case == "schedule":
                    job["configuration"]["scheduleTriggerConfig"]["cronExpression"] = "0 0 * * *"
                elif case == "manual":
                    job["configuration"]["triggerType"] = "Manual"
                elif case == "probe":
                    job["template"]["containers"][0]["env"][-1]["value"] = "true"
                else:
                    ctx.config["monitoring"]["notificationSettings"]["phase"] = "standby"
                with self.assertRaises(OperationError):
                    alerts.verify_health(ctx)
                self.assertFalse(ctx.queries)
                self.assertFalse(ctx.writes)

    def test_incomplete_executions_or_logs_cannot_establish_health(self):
        for case in ("missing", "old", "failed", "manual", "unknown", "foreign", "partial", "stale", "error", "invalid"):
            with self.subTest(case=case):
                ctx = HealthFixture()
                record = ctx.executions["mail"]["value"][0]
                props = record["properties"]
                if case == "missing":
                    ctx.executions["mail"]["value"].clear()
                elif case == "old":
                    props["startTime"] = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
                elif case == "failed":
                    props["status"] = "Failed"
                elif case == "manual":
                    props["triggerType"] = "Manual"
                elif case == "unknown":
                    record["name"] = "caj-fixture-mail-unknown"
                    record.pop("id")
                elif case == "foreign":
                    record["id"] = "/other"
                elif case == "partial":
                    ctx.partial = True
                elif case == "stale":
                    ctx.counts["mail"] = [0, 0]
                elif case == "error":
                    ctx.counts["notify"] = [1, 1]
                else:
                    ctx.counts["mail"] = [False, True]
                with self.assertRaises(OperationError):
                    alerts.verify_health(ctx)
                self.assertFalse(ctx.writes)


class AlertCutoverTests(unittest.TestCase):
    def test_query_identifiers_are_present_in_compiled_rules(self):
        class QueryExpression(AlertExpression):
            def evaluate(self, parameters, index=0, tree=None, bindings=None):
                tree = self.tree if tree is None else tree
                if tree[:2] in (("call", "mul"), ("call", "min")):
                    a, b = [self.evaluate(parameters, index, arg, bindings) for arg in tree[2]]
                    return a * b if tree[1] == "mul" else min(a, b)
                return super().evaluate(parameters, index, tree, bindings)

        ctx = Fixture()
        params = ctx.saved
        for i, key in enumerate(params["storage"]["collectorKeys"]):
            params["storage"][key]["name"] = "example" + str(i)
        params["monitoring"]["appInsightsId"] = "fixture-app"
        params["appInsightsIngestionWarningGb"] = 10
        params["appGatewayId"] = "fixture-agw"
        params["payloadAuditMonitoring"].update(environmentId="fixture-relay", appName="relay",
                                                indexEnvironmentId="fixture-index", indexJobName="index")
        params["certificateMonitoring"].update(environmentId="fixture-cert", checkEveryHours=6)
        variables = compile_bicep("infra/modules/monitoring/monitoring-bindings.bicep")["variables"]
        definitions = QueryExpression("[variables('queryDefinitions')]", variables).evaluate(params)
        queries = {item["key"]: item["query"] for item in definitions}
        for key, marker in {**alerts._BASE, **alerts._PAYLOAD, **alerts._CERT}.items():
            self.assertIn(marker, queries[key])

    def test_cutover_is_idempotent_and_preserves_detection(self):
        ctx = Fixture()
        prepared = alerts.plan(ctx)
        expected = {"targeted": 34, "changes": 34}
        self.assertEqual(alerts.summary(prepared), expected)
        self.assertNotIn("fixture", repr(prepared))
        self.assertFalse(ctx.writes)
        self.assertEqual(alerts.apply(ctx, prepared), expected)
        self.assertEqual(len(ctx.writes), expected["targeted"])
        for method, path, body in ctx.writes:
            if "activityLogAlerts" in path:
                self.assertEqual(method, "PUT")
            else:
                self.assertEqual(method, "PATCH")
                self.assertEqual(set(body["properties"]), {"actions"})
        rules = ctx.by_key
        backlog = rules["payload-capture-backlog"]["properties"]
        self.assertTrue(backlog["enabled"])
        self.assertEqual(backlog["scopes"], [ctx.saved["payloadAuditMonitoring"]["eventHubNamespaceId"]])
        self.assertEqual(backlog["criteria"]["allOf"][0]["metricName"], "CaptureBacklog")
        self.assertEqual(backlog["actions"], [])
        self.assertEqual(rules["agw-unhealthy-backend"]["properties"]["criteria"]["allOf"][0]["threshold"], 47)
        self.assertEqual(rules["public-tls-normal"]["properties"]["actions"],
                         {"actionGroups": [], "actionProperties": {"Email.Subject": "keep"}})
        ca = rules["firewall-ca-execution"]["properties"]
        self.assertFalse(ca["actions"]["actionGroups"])
        self.assertTrue(ca["criteria"]["allOf"][0]["query"].startswith("union isfuzzy=true"))
        self.assertEqual(alerts.apply(ctx, alerts.plan(ctx))["changes"], 0)
        self.assertEqual(len(ctx.writes), expected["targeted"])
        ctx.config["monitoring"]["notificationSettings"]["phase"] = "job"
        with self.assertRaises(OperationError):
            alerts.plan(ctx)

    def test_new_build_needs_no_group_and_migration_restores_full_detection(self):
        ctx = Fixture()
        ca = ctx.by_key["firewall-ca-execution"]["properties"]
        ca["criteria"]["allOf"][0]["query"] = alerts._ca_queries("fixture", "/subscriptions/test/resourceGroups/demo-svc")[1]
        alerts.apply(ctx, alerts.plan(ctx))
        self.assertFalse(ca["actions"]["actionGroups"])
        self.assertIn("ContainerAppConsoleLogs", ca["criteria"]["allOf"][0]["query"])
        for props in (r["properties"] for r in ctx.by_key.values()):
            actions = props["actions"]
            self.assertFalse(actions if isinstance(actions, list) else actions["actionGroups"])
        ctx.verify_resource = lambda *a, **kw: self.fail("no email group necessary")
        self.assertEqual(alerts.summary(alerts.plan(ctx))["changes"], 0)

    def test_optional_scopes_and_out_of_band_alerts_are_not_updated(self):
        ctx = Fixture(full=False)
        self.assertEqual(alerts.summary(alerts.plan(ctx)), {"targeted": 20, "changes": 20})
        for key in ("apim-capacity-high", "firewall-ca-normal", "payload-audit-gap", "public-tls-normal",
                    "sender-health", "notification-health"):
            self.assertNotIn(key, ctx.by_key)

    def test_reject_unowned_or_unexpected_rules_before_writing(self):
        for case in ("group", "receiver", "email", "tag", "id", "scope", "extra", "foreign", "webhook",
                     "activity", "metric", "log", "query", "enabled", "ca"):
            with self.subTest(case=case):
                ctx = Fixture()
                rules = ctx.by_key
                resource = rules["resource-health"]
                props = resource["properties"]
                if case == "group":
                    ctx.group["properties"]["enabled"] = False
                elif case == "receiver":
                    ctx.group["properties"]["webhookReceivers"] = [{"name": "extra"}]
                elif case == "email":
                    ctx.group["properties"]["emailReceivers"][0]["emailAddress"] = "other@example.invalid"
                elif case == "tag":
                    resource["tags"]["module"] = "svc"
                elif case == "id":
                    resource["id"] += "-other"
                elif case == "scope":
                    props["scopes"].append("/subscriptions/other")
                elif case == "extra":
                    props["actions"]["actionGroups"].append({"actionGroupId": "other"})
                elif case == "foreign":
                    props["actions"]["actionGroups"][0]["actionGroupId"] = "other"
                elif case == "webhook":
                    props["actions"]["actionGroups"][0]["webhookProperties"] = {"custom": "value"}
                elif case == "activity":
                    props["condition"]["allOf"].pop()
                elif case == "metric":
                    rules["firewall-unavailable"]["properties"]["criteria"]["allOf"][0]["metricName"] = "other"
                elif case == "log":
                    rules["api-failure-rate"]["properties"]["displayName"] = "other"
                elif case == "query":
                    rules["api-failure-rate"]["properties"]["criteria"]["allOf"][0]["query"] = "Logs | count"
                elif case == "enabled":
                    props["enabled"] = False
                else:
                    rules["firewall-ca-execution"]["properties"]["criteria"]["allOf"][0]["query"] = "Logs | count"
                with self.assertRaises(OperationError):
                    alerts.plan(ctx)
                self.assertFalse(ctx.writes)

    def test_drift_or_tampered_plan_cannot_be_applied(self):
        ctx = Fixture()
        prepared = alerts.plan(ctx)
        with self.assertRaises(OperationError):
            alerts.apply(ctx, replace(prepared, rows=prepared.rows[:-1]))
        ctx.by_key["resource-health"]["properties"]["severity"] = 0
        with self.assertRaises(OperationError):
            alerts.apply(ctx, prepared)
        self.assertFalse(ctx.writes)

    def test_partial_rejection_requires_replanning_and_does_not_replay_writes(self):
        ctx = Fixture()
        ctx.fault = ("reject", 3)
        with self.assertRaises(OperationError):
            alerts.apply(ctx, alerts.plan(ctx))
        self.assertEqual(len(ctx.writes), 3)
        pending = alerts.plan(ctx)
        self.assertEqual(alerts.summary(pending)["changes"], len(ctx.resources) - 2)
        alerts.apply(ctx, pending)
        self.assertEqual(ctx.writes[3][1], ctx.writes[2][1])

    def test_certificate_readback_may_omit_only_the_legacy_subject_after_detach(self):
        for category in ("public-tls", "firewall-ca"):
            for case in ("omitted", "custom", "changed", "severity", "extra", "attached", "null"):
                with self.subTest(category=category, case=case):
                    ctx = Fixture()
                    key = category + "-normal"
                    props = ctx.by_key[key]["properties"]
                    subject = "custom" if case == "custom" else f"[証明書の正常通知] fixture / {category}"
                    props["actions"]["actionProperties"] = {"Email.Subject": subject}
                    if case == "extra":
                        props["actions"]["customProperties"] = {"retain": "value"}
                    row = next(item for item in alerts.plan(ctx).rows if item.rule.key == key)
                    request = ctx.request

                    def update(method, path, api, **kwargs):
                        response = request(method, path, api, **kwargs)
                        if method == "PATCH":
                            self.assertEqual(props["actions"]["actionProperties"], {"Email.Subject": subject})
                            del props["actions"]
                            if case == "changed":
                                props["actions"] = {"actionProperties": {"Email.Subject": "other"}}
                            elif case == "severity":
                                props["severity"] = 0
                            elif case == "attached":
                                props["actions"] = {"actionGroups": [alerts._group_id(ctx, "cert")]}
                            elif case == "null":
                                props["actions"] = None
                        return response

                    ctx.request = update
                    if case == "omitted":
                        alerts._update(ctx, row)
                        current = next(item for item in alerts.plan(ctx).rows if item.rule.key == key)
                        self.assertEqual(current.before, current.after)
                    else:
                        with self.assertRaises(OperationError):
                            alerts._update(ctx, row)
                    self.assertEqual(len(ctx.writes), 1)

    def test_unexpected_readback_stops_before_next_update(self):
        ctx = Fixture()
        ctx.fault = ("drift", 1)
        with self.assertRaises(OperationError):
            alerts.apply(ctx, alerts.plan(ctx))
        self.assertEqual(len(ctx.writes), 1)

    def test_detach_without_etag_still_checks_the_current_resource(self):
        ctx = Fixture()
        ctx.etag = False
        alerts.apply(ctx, alerts.plan(ctx))
        self.assertEqual(alerts.summary(alerts.plan(ctx))["changes"], 0)

    def test_detection_conditions_follow_compiled_bicep(self):
        variables = compile_bicep("infra/modules/monitoring/monitoring-bindings.bicep")["variables"]
        ctx = Fixture()
        rules = {rule.key: rule for rule in alerts._rules(ctx)}
        params = {**ctx.saved, "appGatewayId": "example"}
        definitions = AlertExpression("[variables('activityDefinitions')]", variables).evaluate(params)
        selected = {item["key"]: item["conditions"] for item in definitions}
        self.assertEqual(selected, {key: rule.standard for key, rule in rules.items() if rule.kind == "activity"})

    def test_ca_query_matches_compiled_detection(self):
        variables = compile_bicep("infra/modules/firewall-ca/monitoring.bicep")["variables"]
        for stem in ("fixture", "synthetic-long-fixture"):
            group = "/subscriptions/test/resourceGroups/demo-svc"
            names = {kind: (f"caj-{stem}-ca-{kind}" if stem == "fixture" else f"caj-{stem}-{kind}")
                     for kind in ("scheduler", "issuer", "applier")}
            params = {"scheduledJobNames": names,
                      "environmentResourceId": group + "/providers/Microsoft.App/managedEnvironments/cae-" + stem + "-firewall-ca"}
            expected = AlertExpression("[variables('failureQuery')]", variables).evaluate(params)
            self.assertEqual(alerts._ca_queries(stem, group)[0], expected)
