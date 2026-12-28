"""Azure へ送信せず、管理操作と計測結果を合成して配信境界を確認する。"""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import unittest
from unittest.mock import Mock

from tests import REPOSITORY
from operations import firewall_ca_shared as shared


spec = importlib.util.spec_from_file_location("notification_activity", REPOSITORY / "apps/notification-worker/activity.py")
activity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(activity)
CLOCK = datetime(2030, 1, 2, 12, tzinfo=timezone.utc)


class SyntheticAzure:
    def __init__(self):
        self.targets = {"resourceGroups": ["/fixture/group"], "regions": ["syntheticnorth"],
                        "gateway": "/fixture/group/gateway", "auditPlatform": "/fixture/group/archive"}
        self.stem = "sample"
        self.subscription = "synthetic"
        self.events, self.capture, self.volume, self.queries = [], [], [], []
        self.billing = {"DataVolumeCap": {"Cap": 10, "ResetTime": 14}}
        self.metrics = {}

    def logs(self, query):
        self.queries.append(query)
        if query.startswith("AzureActivity"):
            return self.events
        if query.startswith("let namespaceId"):
            return self.capture
        if query.startswith("union isfuzzy=true AppRequests"):
            return self.volume
        raise AssertionError("Unexpected query")

    def arm(self, path, version):
        if not path.endswith("/currentbillingfeatures") or version != "2015-05-01":
            raise AssertionError("Unexpected billing API")
        return self.billing

    def series(self, scope, metric, minutes, aggregation, dimension):
        if (scope, minutes, aggregation, dimension) != ("/fixture/law", 30, "Total", "LogAnalyticsDataExportRuleName"):
            raise AssertionError("Unexpected metric scope")
        return {"export-sample-audit": self.metrics.get(metric, []), "another-export": [1] * 30}


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.api, self.state = SyntheticAzure(), {}

    def observe(self, minutes=0):
        return activity.evaluate(self.api, self.state, CLOCK + timedelta(minutes=minutes))

    def event(self, operation, resource="target", minute=0, category="Administrative", **values):
        return dict(CategoryValue=category, TimeGenerated=(CLOCK + timedelta(minutes=minute)).isoformat(),
                    ResourceId="/fixture/group/" + resource, EventDataId="PRIVATE_SENTINEL",
                    OperationNameValue=operation, **values)

    def test_admin_privileged_role_or_confirmed_public_exposure_only(self):
        role = "Microsoft.Authorization/roleAssignments/write"
        storage = "Microsoft.Storage/storageAccounts/write"
        network = "Microsoft.Network/networkSecurityGroups/securityRules/write"
        self.api.events = [
            self.event(role, "ordinary", Role="/roles/fixture-read"),
            self.event(role, "critical", Role="/roles/" + sorted(activity._PRIVILEGED)[0]),
            self.event(storage, "archive", PublicNetwork="Enabled", DefaultAccess="Allow"),
            self.event(storage, "other", PublicNetwork="Enabled", DefaultAccess="Allow"),
            self.event(network, "limited", Access="Allow", Direction="Inbound", Source="VirtualNetwork"),
            self.event(network, "broad", Access="Allow", Direction="Inbound", Source="Internet"),
            self.event(network, "broad", minute=1, Access="Allow", Direction="Inbound", Source="Internet"),
            self.event("Microsoft.Network/routeTables/delete", "table"),
        ]
        changes = self.observe()
        self.assertEqual(len(changes), 4)
        self.assertTrue(all(v["severity"] == "重大" and v["event"] for v in changes))
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps([changes, self.state]))
        self.assertNotIn("/fixture", json.dumps([changes, self.state]))
        self.assertEqual(self.observe(2), [])

    def test_pipeline_distinguishes_redeployment_from_destination_or_selection_change(self):
        diag = "Microsoft.Insights/diagnosticSettings/"
        export = "Microsoft.OperationalInsights/workspaces/dataExports/"
        base = dict(Logs=[{"enabled": True}], Destinations={"workspace": "fixture-a"})
        self.api.events = [
            self.event(diag + "write", "diagnostic", **base),
            self.event(diag + "write", "diagnostic", 1, **base),
            self.event(export + "write", "export", Tables=["A", "B"]),
            self.event(export + "write", "export", 1, Tables=["A", "B", "C"]),
        ]
        self.assertEqual(self.observe(1), [])
        self.api.events = [
            self.event(diag + "write", "diagnostic", 2, Destinations={"workspace": "fixture-b"}),
            self.event(diag + "write", "diagnostic", 3, Logs=[{"enabled": False}]),
            self.event(diag + "delete", "diagnostic", 4),
            self.event(export + "write", "export", 2, Tables=["A", "B"]),
            self.event(export + "write", "export", 3, Enabled=False),
            self.event(export + "delete", "export", 4),
            dict(self.event(diag + "delete", "other"), ResourceId="/fixture/group-extra/outside"),
        ]
        changes = self.observe(5)
        self.assertEqual(len(changes), 6)
        self.assertEqual([item["kind"] for item in changes].count("activity.diagnostics-deleted"), 1)

    def test_bulk_redeployment_keeps_diagnostic_history_without_duplicate_notifications(self):
        def redeployment(minute):
            return [self.event("Microsoft.Insights/diagnosticSettings/write", f"diagnostic-{i}", minute,
                               ActivityStatusValue="Succeeded", Logs=[{"enabled": True}],
                               Destinations={"workspace": "fixture-a"}) for i in range(1000)]

        self.api.events = redeployment(0)
        self.assertEqual(self.observe(), [])
        self.assertEqual(len(self.state["changes"]), 1000)
        document = {"schema": 1, "activity": self.state}
        with self.assertRaises(shared.SharedStateSizeError):
            shared._encode(document)

        http = Mock()
        url = "https://" + "syntheticnotify" + ".blob.core.windows.net/notifications/state.json"
        store = shared.BlobState(url, token=lambda: "synthetic-bearer", transport=http)
        http.request.return_value = 201, {"etag": '"first"'}, b""
        store.initialize(document)
        payload = http.request.call_args.kwargs["body"]
        self.assertGreater(len(payload), shared.MAX_SHARED_BYTES)
        self.assertNotIn(b"/fixture", payload)
        self.assertNotIn(b"PRIVATE_SENTINEL", payload)
        http.request.return_value = 200, {"etag": '"first"'}, payload
        self.state = store.read().document["activity"]
        self.assertEqual(self.state, document["activity"])

        self.api.events = redeployment(5)
        self.assertEqual(self.observe(5), [])
        self.api.events = redeployment(10)
        self.api.events[0]["Destinations"] = {"workspace": "fixture-b"}
        notice, = self.observe(10)
        self.assertEqual(notice["kind"], "activity.diagnostics-target")
        self.api.events[0]["TimeGenerated"] = (CLOCK + timedelta(minutes=15)).isoformat()
        self.assertEqual(self.observe(15), [])
        self.assertEqual(len(self.state["changes"]), 1000)

    def test_failed_operations_do_not_change_configuration_or_repeat_in_overlapping_intervals(self):
        diag = "Microsoft.Insights/diagnosticSettings/write"
        self.api.events = [self.event(diag, Destinations={"workspace": "original"})]
        self.assertEqual(self.observe(), [])
        rows = [
            (diag, "target", "diagnostics"),
            ("Microsoft.Authorization/roleAssignments/delete", "role", "access"),
            ("Microsoft.Network/routeTables/routes/write", "route", "network"),
            ("Microsoft.Storage/storageAccounts/write", "archive", "archive"),
            ("Microsoft.OperationalInsights/workspaces/dataExports/delete", "export", "export"),
        ]
        self.api.events = [
            self.event(operation, resource, 1, ActivityStatusValue="Failed", Destinations={"workspace": "rejected"})
            for operation, resource, _ in rows
        ] + [
            self.event("Microsoft.Storage/storageAccounts/write", "elsewhere", 1, ActivityStatusValue="Failed"),
            self.event("Microsoft.Network/privateEndpoints/write", "private", 1, ActivityStatusValue="Failed"),
            self.event(diag, minute=2, Destinations={"workspace": "original"}),
        ]
        events = self.observe(2)
        self.assertEqual([item["kind"] for item in events], [f"activity.{code}-failed" for _, _, code in rows])
        self.assertTrue(all(item["event"] and item["severity"] == "重大" for item in events))
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps([self.state, events]))
        self.assertIn('"Failed"', self.api.queries[-1])
        self.assertEqual(self.observe(5), [])

    def test_subscription_diagnostic_delete_is_restricted_to_managed_forwarding(self):
        prefix = "/subscriptions/synthetic/providers/Microsoft.Insights/diagnosticSettings/"
        self.api.events = [
            dict(self.event("Microsoft.Insights/diagnosticSettings/delete"), ResourceId=prefix + name)
            for name in ("diag-sample-activity", "diag-elsewhere-activity")
        ]
        notice, = self.observe()
        self.assertEqual(notice["kind"], "activity.diagnostics-deleted")

    def test_rolling_volume_uses_only_alert_condition_and_matching_resolution(self):
        workspace = "/fixture/group/providers/Microsoft.OperationalInsights/workspaces/fixture"
        name = "la-sample-appi-ingestion-high"
        self.api.targets.update(workspace=workspace, appi="/fixture/group/insights")

        def row(condition="Fired", minutes=0, rule=name, target=workspace):
            essentials = dict(targetResource=target, alertRule=rule, monitorCondition=condition,
                              startDateTime=(CLOCK + timedelta(minutes=minutes)).isoformat(), alertState="Closed")
            return {"properties": {"essentials": essentials}}

        def observe(*rows, link=None):
            def arm(path, version, **params):
                self.assertEqual(path, workspace + "/providers/Microsoft.AlertsManagement/alerts")
                self.assertEqual(version, "2019-03-01")
                self.assertEqual(params["targetResource"], workspace)
                self.assertEqual(params["includeContext"], "false")
                self.assertEqual(set(params["select"].split(",")),
                                 {"targetResource", "alertRule", "startDateTime", "monitorCondition"})
                return {"value": list(rows), "nextLink": link}
            self.api.arm = arm
            return activity._rolling_ingestion(self.api, self.state, CLOCK)

        prior = row("Resolved", -90)
        self.assertEqual(observe(prior), [])
        issue, = observe(prior, row(rule="/fixture/group/providers/Microsoft.Insights/scheduledQueryRules/" + name))
        self.assertEqual((issue["kind"], issue["severity"]), ("activity.ingestion-24h", "警告"))
        self.assertEqual(observe(), [])
        self.assertEqual(observe(prior), [])
        for bad in (row(rule="other"), row(target="/fixture/other"), row("Closed"), row(minutes=1)):
            with self.assertRaises(ValueError):
                observe(bad)
        with self.assertRaises(ValueError):
            observe(row("Resolved"), link="incomplete")
        clear, = observe(row("Resolved"), prior)
        self.assertEqual((clear["key"], clear["severity"]), (issue["key"], "復旧"))
        self.assertEqual(observe(row("Resolved")), [])
        self.assertEqual(observe(row()), [])
        self.assertFalse(self.api.queries)

    def test_storage_protection_shrink_only_for_owned_account(self):
        op = "Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies/"
        self.api.events = [self.event(op + "write", "archive/policy", 0, Retention=90),
                           self.event(op + "write", "archive/policy", 1, Retention=100),
                           self.event(op + "write", "archive/policy", 2, Retention=80),
                           self.event(op + "delete", "archive/policy", 3),
                           self.event(op + "delete", "archive-other/policy", 4)]
        self.assertEqual(len(self.observe(5)), 2)

    def test_health_requires_related_service_region_and_observed_recovery(self):
        def event(service, region):
            return self.event("", category="ServiceHealth", Status="Active", Tracking=service + region, Incident="Incident",
                              Services=[{"ServiceName": service, "ImpactedRegions": [{"RegionName": region}]}])
        self.api.events = [
            event("Other", "Global"), event("Azure Monitor", "Synthetic South"),
            event("Azure Monitor", "Synthetic North"),
            self.event("", "gateway", category="ResourceHealth", Health="Unavailable"),
            self.event("", "outside", category="ResourceHealth", Health="Degraded"),
        ]
        result = self.observe()
        self.assertEqual(len(result), 2)
        self.assertTrue(all(not v["event"] and v["severity"] == "重大" for v in result))
        self.api.events = []
        self.assertEqual([v["severity"] for v in self.observe(1)], ["重大", "重大"])
        self.api.events = [
            self.event("", "gateway", 2, "ResourceHealth", Health="Available"),
            self.event("", minute=2, category="ServiceHealth", Tracking="Azure MonitorSynthetic North", Status="Resolved"),
        ]
        self.assertEqual([v["severity"] for v in self.observe(2)], ["復旧", "復旧"])

    def test_export_grace_and_positive_evidence_from_same_rule(self):
        self.api.targets["workspace"] = "/fixture/law"
        self.assertEqual(self.observe(), [])
        self.api.metrics["ExportFailed"] = [1] + [None] * 12
        self.assertEqual(self.observe(), [])
        self.api.metrics["ExportFailed"].append(0)
        self.assertEqual(self.observe(1)[0]["severity"], "重大")
        self.api.metrics.clear()
        self.assertEqual(self.observe(2), [])
        self.api.metrics["RecordsExported"] = [1]
        self.assertEqual(self.observe(3)[0]["severity"], "復旧")

    def test_export_recovery_requires_fifteen_minutes_without_recurrence(self):
        self.api.targets["workspace"] = "/fixture/law"
        self.api.metrics["ExportFailed"] = [1] + [0] * 15
        self.assertEqual(self.observe()[0]["severity"], "重大")
        self.api.metrics["ExportFailed"] = [1, 0]
        self.api.metrics["RecordsExported"] = [0, 1]
        self.assertEqual(self.observe(1), [])
        self.api.metrics["ExportFailed"] = [1] + [0] * 13
        self.assertEqual(self.observe(13)[0]["severity"], "復旧")

    def test_degraded_is_delayed_but_unavailable_is_immediate(self):
        self.api.events = [self.event("", "gateway", category="ResourceHealth", Health="Degraded")]
        self.assertEqual(self.observe(), [])
        self.api.events = [self.event("", "gateway", 8, "ResourceHealth", Health="Degraded")]
        self.assertEqual(self.observe(9), [])
        self.assertEqual(self.observe(10)[0]["severity"], "重大")
        self.api.events = [self.event("", "gateway", 11, "ResourceHealth", Health="Available")]
        self.assertEqual(self.observe(11)[0]["severity"], "復旧")
        self.api.events = [self.event("", "gateway", 12, "ResourceHealth", Health="Unavailable")]
        self.assertEqual(self.observe(12)[0]["severity"], "重大")

    def test_export_recurrence_is_remembered_when_the_next_metrics_response_is_sparse(self):
        self.api.targets["workspace"] = "/fixture/law"
        self.api.metrics["ExportFailed"] = [1] + [0] * 15
        self.assertEqual(self.observe()[0]["severity"], "重大")
        self.api.metrics = {"ExportFailed": [1, 0], "RecordsExported": [0, 1]}
        self.assertEqual(self.observe(1), [])
        self.api.metrics = {"RecordsExported": [1]}
        self.assertEqual(self.observe(5), [])
        self.assertEqual(self.observe(13)[0]["severity"], "復旧")
        self.api.metrics = {"ExportFailed": [1] + [0] * 15}
        self.assertEqual(self.observe(14), [])

    def test_late_capture_failure_cannot_reopen_a_confirmed_recovery(self):
        self.api.targets["payloadEventHub"] = "/fixture/events"
        old = CLOCK.isoformat()
        self.api.capture = [{"LatestFailure": old, "Urgent": old}]
        self.assertEqual(self.observe()[0]["severity"], "重大")
        self.api.capture = [{"Saved": (CLOCK + timedelta(minutes=2)).isoformat()}]
        self.assertEqual(self.observe(3)[0]["severity"], "復旧")
        self.api.capture = [{"LatestFailure": old, "Urgent": old}]
        self.assertEqual(self.observe(4), [])
        new = (CLOCK + timedelta(minutes=5)).isoformat()
        self.api.capture = [{"LatestFailure": new, "FirstFailure": old, "Urgent": old}]
        self.assertEqual(self.observe(6), [])
        self.assertEqual(self.observe(20)[0]["severity"], "重大")

    def test_maintenance_is_one_event_and_action_required_is_tracked(self):
        self.api.events = [self.event("", category="ServiceHealth", Status="Active", Tracking=kind,
                                      Incident=kind, Services=[{"ServiceName": "Azure Monitor"}])
                           for kind in ("PlannedMaintenance", "ActionRequired")]
        maintenance, action = self.observe()
        self.assertTrue(maintenance["event"])
        self.assertEqual(maintenance["severity"], "お知らせ")
        self.assertFalse(action["event"])
        self.api.events = []
        self.assertEqual(self.observe(65), [action])

    def test_capture_access_error_immediate_and_transient_waits_fifteen_minutes(self):
        self.api.targets["payloadEventHub"] = "/fixture/events"
        self.api.capture = [dict(LatestFailure=CLOCK.isoformat(), Urgent=None)]
        self.assertEqual(self.observe(14), [])
        self.assertIn(r"\b(401|403", self.api.queries[-1])
        self.assertEqual(self.observe(15)[0]["severity"], "重大")
        self.api.capture = [dict(Saved=(CLOCK + timedelta(minutes=16)).isoformat())]
        self.assertEqual(self.observe(16)[0]["severity"], "復旧")
        stamp = (CLOCK + timedelta(minutes=17)).isoformat()
        self.api.capture = [dict(LatestFailure=stamp, Urgent=stamp)]
        self.assertEqual(self.observe(17)[0]["severity"], "重大")

    def test_daily_volume_is_limited_to_regular_telemetry_tables(self):
        self.api.targets["appi"] = "/fixture/app"
        self.observe()
        sources, filters = self.api.queries[-1].split("|", 1)
        tables = sources.removeprefix("union isfuzzy=true ").split(",")
        self.assertCountEqual([table.strip() for table in tables], [
            "AppRequests", "AppDependencies", "AppExceptions", "AppTraces", "AppEvents",
            "AppMetrics", "AppPageViews", "AppBrowserTimings", "AppAvailabilityResults",
        ])
        self.assertIn('where _ResourceId =~ "/fixture/app" and _IsBillable =~ "true"', filters)
        self.assertIn("summarize Samples=count(), Bytes=sum(_BilledSize)", filters)

    def test_daily_volume_uses_billing_reset_utc_and_two_levels(self):
        self.api.targets["appi"] = "/fixture/app"
        self.api.volume = [{"Samples": 1, "Bytes": 7_000_000_000}]
        self.assertEqual(self.observe(), [])
        for count, severity in [(8, "警告"), (10, "重大")]:
            self.api.volume = [{"Samples": 1, "Bytes": count * 1_000_000_000}]
            event, = self.observe()
            self.assertEqual(event["severity"], severity)
            self.assertTrue(event["event"])
            self.assertTrue(event["key"].endswith(str(count * 10)))
            self.assertIn("23時", event["detail"])
            self.assertIn("2030-01-01T14:00:00+00:00", self.api.queries[-1])
        self.assertNotEqual(self.observe(120)[0]["key"], event["key"])
        self.assertIn("2030-01-02T14:00:00+00:00", self.api.queries[-1])
        self.api.volume = [{"Samples": 0, "Bytes": 0}]
        self.assertEqual(self.observe(), [])
        self.api.billing["DataVolumeCap"].pop("ResetTime")
        self.api.volume = [{"Samples": 1, "Bytes": 12_000_000_000}]
        self.assertEqual(self.observe(), [])

    def test_api_error_preserves_state_for_retry(self):
        self.api.targets["appi"] = "/fixture/app"
        self.api.events = [self.event("Microsoft.Network/routeTables/delete")]
        self.api.arm = lambda *_: (_ for _ in ()).throw(RuntimeError("offline"))
        with self.assertRaises(RuntimeError):
            self.observe()
        self.assertEqual(self.state, {})

    def test_partial_observation_keeps_the_independent_network_alert_and_does_not_replay_it(self):
        self.api.targets["appi"] = "/fixture/app"
        self.api.events = [self.event("Microsoft.Network/routeTables/delete")]
        self.api.arm = lambda *_: (_ for _ in ()).throw(RuntimeError("offline"))
        failures = []
        result = activity.evaluate(self.api, self.state, CLOCK, failures=failures)
        self.assertEqual([row["kind"] for row in result], ["activity.network-deleted"])
        self.assertEqual(failures, ["activity"])
        del self.api.arm
        self.assertEqual(self.observe(1), [])


if __name__ == "__main__":
    unittest.main()
