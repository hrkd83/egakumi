"""第08章の個別配備、試験用資源、通知切替を合成環境で確認する。"""
import io
import json
import unittest
from contextlib import nullcontext, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from deployment import deploy_notification as deploy
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS
from tests.deployment.test_notification_preflight import STEM, mail, monitor, registration
from tests.support.bicep_helpers import compile_bicep

DIGEST = "sha256:" + "a" * 64


def fixture(phase="probe"):
    groups = ("id", "nw", "monitor", "svc", "maint")
    settings = {"phase": phase, "imageDigest": DIGEST, "domainName": "alerts.example.com", "dataLocation": "Japan"}
    config = {
        "resourceStem": STEM, "environmentName": "test", "productName": "egakumi",
        "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "resourceGroupNames": {k: f"rg-{STEM}-{k}" for k in groups},
        "location": "japaneast", "documentIntelligenceLocation": "eastus2",
        "foundryLocations": {key: "japaneast" for key in FOUNDRY_ACCOUNT_KEYS},
        "gateway": {"publicHostName": "gateway.example.com"}, "portal": {"publicHostName": "portal.example.com"},
        "services": {"apimSkuName": "Premium"}, "network": {"subnetPrefixes": {"mail": "192.0.2.0/27"}},
        "monitoring": {"notificationSettings": settings, "operatorEmailAddresses": ["alerts@example.com"],
                       "enableLogAlerts": True},
    }
    ids = [deploy.cleanup._rg_id(config, key) for key in groups]
    _, nw, monitoring, svc, _ = ids
    environment = svc + "/providers/Microsoft.App/managedEnvironments/cae-test-egakumi-certificate"
    storage = {key: {"id": monitoring + "/providers/Microsoft.Storage/storageAccounts/" + str(i)}
               for i, key in enumerate(["collectPlatform", "collectDocumentIntelligence",
                                         *(item["key"] for item in deploy.foundry_audit_collectors(config))])}
    targets = {
        "regions": ["japaneast", "eastus2"], "resourceGroups": ids,
        "gateway": nw + "/providers/Microsoft.Network/applicationGateways/agw-" + STEM,
        "gatewayPublicHost": "gateway.example.com", "portalPublicHost": "portal.example.com",
        "firewall": nw + "/providers/Microsoft.Network/azureFirewalls/afw-" + STEM,
        "apim": svc + "/providers/Microsoft.ApiManagement/service/apim-" + STEM, "apimPremium": True,
        "workspace": monitoring + "/providers/Microsoft.OperationalInsights/workspaces/law-" + STEM,
        "appi": monitoring + "/providers/Microsoft.Insights/components/appi-" + STEM,
        "auditPlatform": storage["collectPlatform"]["id"],
        "auditDocument": storage["collectDocumentIntelligence"]["id"],
        "auditFoundry": [v["id"] for k, v in storage.items() if k.startswith("collectFoundry-")],
        "certificateEnvironment": environment, "certificateJobName": "certificate",
    }
    basis = {"environmentId": environment, "storageAccountName": "sttestegakumicert",
             "registryName": "acrtestegakumi", "registryServer": "acrtestegakumi.azurecr.io"}
    plan = {
        **basis, "stem": STEM, "location": "japaneast", "profile": "dev",
        "networkGroupName": config["resourceGroupNames"]["nw"], "tags": deploy.resource_tags(config, "monitor"),
        "serviceGroupName": config["resourceGroupNames"]["svc"], "targets": targets,
        "senderSubnetId": deploy.cleanup.subnet_resource_id(config, "mail"),
        "mailPrefix": "192.0.2.0/27", "firewallPolicyName": "afwp-" + STEM,
    }
    ctx = Mock(config=config, state={
        "storage": storage, "monitoring": {"workspaceId": targets["workspace"], "appInsightsId": targets["appi"]},
        "outputs": {"notificationPlan": plan, "gateway": {"ready": True}, "ingressSecrets": {"enabled": True},
                    "certificateBootstrap": {**basis, "jobName": "certificate"},
                    "ingressMonitoringPlan": {"firewallId": targets["firewall"], "apimId": targets["apim"],
                                              "enableLogAlerts": True}},
    })
    ctx.service_id.return_value = targets["apim"]
    ctx.locked.return_value = nullcontext()
    ctx.request.return_value = {"statusCode": 404}
    return ctx


def active(phase):
    jobs = {"mail": mail(phase == "probe", trigger="Schedule" if phase == "live" else "Manual")}
    if phase == "probe":
        jobs["probe"] = registration()
    if phase == "live":
        jobs["notify"] = monitor("monitor")
    for job in jobs.values():
        job["template"]["containers"][0]["image"] = "acrtestegakumi.azurecr.io/notification-worker@" + DIGEST
    return jobs


class NotificationDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.ctx = fixture()
        self.plan = self.ctx.state["outputs"]["notificationPlan"]
        self.inputs = deploy._runtime_inputs(self.ctx, self.plan)
        self.fw = {"stem": STEM, "mailPrefix": self.plan["mailPrefix"],
                   "monitoringGroup": self.ctx.config["resourceGroupNames"]["monitor"],
                   "firewallPolicyName": self.plan["firewallPolicyName"]}

    def test_foundation_matches_compiled_individual_modules(self):
        self.assertEqual(deploy._foundation(self.ctx), self.plan)
        self.assertEqual(self.inputs["contact"], {"operatorEmailAddresses": ["alerts@example.com"]})
        self.assertNotIn("alerts@example.com", json.dumps(self.plan))
        for source, params in ((deploy.RUNTIME, self.inputs), (deploy.FIREWALL, self.fw)):
            template = compile_bicep(source)
            with patch.object(deploy, "run", return_value=template):
                self.assertIs(deploy._template(source, params), template)
                with self.assertRaises(deploy.OperationError):
                    deploy._template(source, {**params, "other": True})
                if source == deploy.RUNTIME:
                    template["parameters"]["contact"]["type"] = "object"
                    with self.assertRaises(deploy.OperationError):
                        deploy._template(source, params)

    def test_wrong_foundation_or_drift_stops_before_arm_changes(self):
        for path in ("senderSubnetId", "stem", "tags", "serviceGroupName", "mailPrefix", "targets.regions",
                     "targets.resourceGroups", "targets.gatewayPublicHost", "targets.auditFoundry", "targets.apim"):
            ctx = fixture()
            obj = ctx.state["outputs"]["notificationPlan"]
            if "." in path:
                obj = obj["targets"]
            obj[path.split(".")[-1]] = ["extra"]
            with self.subTest(path=path), self.assertRaises(deploy.OperationError):
                deploy._foundation(ctx)
            ctx.request.assert_not_called()

    def test_stage_order_and_queue_image_are_verified_after_individual_deployment(self):
        for stage, prior in (("probe", {}), ("standby", active("probe")), ("live", active("standby"))):
            ctx = fixture(stage)
            steps = [self.fw, None] if stage == "probe" else [None]
            with self.subTest(stage=stage), patch.object(deploy.notification_preflight, "verify",
                    side_effect=[(prior, []), (active(stage), [])]), patch.object(deploy, "_guard_existing"), \
                    patch.object(deploy, "_check_executions"), patch.object(deploy, "_template"), \
                    patch.object(deploy.notification_preflight, "verify_probe_access") as trial, \
                    patch.object(deploy.notification_network, "plan", side_effect=steps), \
                    patch.object(deploy, "_deploy") as apply, patch.object(deploy, "_alerts") as switch:
                result = deploy._runtime(ctx, SimpleNamespace(execute=True), stage)
                modules = ["acs", "workloads"] if stage == "probe" else ["workloads"]
                self.assertEqual([call.args[1] for call in apply.call_args_list], modules)
                self.assertEqual(result, {"action": stage, "modules": modules, "deletions": 0,
                                          "probeResources": stage == "probe", "scheduled": stage == "live"})
                switch.assert_not_called()
                self.assertEqual(trial.call_count, int(stage == "probe"))
        jobs = active("standby")
        jobs["mail"]["template"]["containers"][0]["image"] += "a"
        with self.assertRaises(deploy.notification_preflight.NotificationConflict):
            deploy.notification_preflight.deployed("standby", jobs, stem=STEM, digest=DIGEST)

    def test_plan_does_not_put_or_start_jobs_and_missing_rule_stops_grants(self):
        with patch.object(deploy.notification_preflight, "verify", return_value=({}, [])), \
                patch.object(deploy, "_guard_existing"), patch.object(deploy, "_template"), \
                patch.object(deploy.notification_network, "plan", return_value=self.fw), \
                patch.object(deploy, "_deploy") as apply:
            deploy._runtime(self.ctx, SimpleNamespace(execute=False), "probe")
            apply.assert_not_called()
            self.assertTrue(all(c.args[0] == "GET" for c in self.ctx.request.call_args_list))
            with self.assertRaises(deploy.OperationError):
                deploy._runtime(self.ctx, SimpleNamespace(execute=True), "probe")
            self.assertEqual([c.args[1] for c in apply.call_args_list], ["acs"])

    def test_active_or_unrecognized_execution_blocks_queue_change(self):
        def history(transport, scope, kind):
            return [{"id": scope + "/example", "properties": {"status": status}}]
        with patch.object(deploy.cleanup, "_notification_collection", side_effect=history):
            for status in ("Running", "Pending", "Unknown"):
                with self.assertRaises(deploy.OperationError):
                    deploy._check_executions(self.ctx, active("probe"))
            status = "Succeeded"
            deploy._check_executions(self.ctx, active("probe"))

    def test_pull_identity_uses_the_tags_of_its_own_bicep_module(self):
        def existing(transport, path, kind):
            if kind != "identity":
                return None
            module = "svc" if path.endswith("-mail-pull") else "monitor"
            return {"id": path, "name": path.split("/")[-1], "tags": deploy.resource_tags(self.ctx.config, module),
                    "location": "japaneast", "type": "Microsoft.ManagedIdentity/userAssignedIdentities", "properties": {}}
        with patch.object(deploy.cleanup, "_notification_read", side_effect=existing), \
                patch.object(deploy.cleanup, "_notification_iam"):
            deploy._guard_existing(self.ctx, "live", [])

    def record(self, status, correlation="new", **overrides):
        key = "workloads"
        path = deploy.cleanup._rg_id(self.ctx.config, "monitor") + "/providers/Microsoft.Resources/deployments/"
        params = {k: {"value": v} if k not in ("settings", "contact") else {"type": "SecureObject"}
                  for k, v in self.inputs.items()}
        return {"statusCode": 200, "body": {"id": path + STEM + "-notification-" + key,
                "properties": {"parameters": params, "mode": "Incremental", "provisioningState": status,
                               "correlationId": correlation, **overrides}}}

    def test_unknown_foreign_or_pending_deployment_is_never_overwritten(self):
        foreign = self.record("Succeeded")
        foreign["body"]["properties"]["parameters"]["senderSubnetId"]["value"] = "unowned"
        for reply in (foreign, self.record("Updating"), self.record("Unknown"), self.record("Succeeded", None),
                      self.record("Failed", mode="Complete"), {"statusCode": 403}):
            self.ctx.request.reset_mock()
            self.ctx.request.return_value = reply
            with self.assertRaises(deploy.OperationError):
                deploy._deploy(self.ctx, "workloads", self.inputs, {})
            self.ctx.request.assert_called_once()

    def test_incremental_put_once_waits_for_new_operation(self):
        old = self.record("Succeeded", "old")
        self.ctx.request.side_effect = [old, self.record("Accepted"), old,
                                        self.record("Running"), self.record("Succeeded")]
        with patch.object(deploy.time, "sleep"):
            deploy._deploy(self.ctx, "workloads", self.inputs, {})
        calls = self.ctx.request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["GET", "PUT", "GET", "GET", "GET"])
        self.assertEqual(calls[1].kwargs["body"]["properties"]["mode"], "Incremental")

    def test_mismatched_or_failed_operation_is_not_resubmitted(self):
        for response in (self.record("Failed"), self.record("Succeeded", "unrelated"), {"statusCode": 403}):
            self.ctx.request.reset_mock()
            self.ctx.request.side_effect = [{"statusCode": 404}, self.record("Accepted"), response]
            with patch.object(deploy.time, "sleep"), self.assertRaises(deploy.OperationError):
                deploy._deploy(self.ctx, "workloads", self.inputs, {})
            self.assertEqual([c.args[0] for c in self.ctx.request.call_args_list], ["GET", "PUT", "GET"])

    def cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = deploy.main(["--config", "example.json", *args])
        self.assertNotIn("alerts@example.com", output.getvalue())
        return code, json.loads(output.getvalue())

    def test_selected_state_is_rechecked_and_results_recorded_inside_lock(self):
        lock = self.ctx.locked.return_value = MagicMock()
        def check(*args, **kwargs):
            lock.__enter__.assert_called_once()
            lock.__exit__.assert_not_called()
            return {"action": "probe"}
        self.ctx.record.side_effect = check
        with patch.object(deploy.OperationContext, "load", return_value=self.ctx) as load, \
                patch.object(deploy, "_runtime", side_effect=check):
            self.assertEqual(self.cli(), (0, {"action": "probe", "status": "planned"}))
            self.assertEqual(load.call_count, 2)
        lock.__exit__.assert_called_once()
        changed = fixture("live")
        with patch.object(deploy.OperationContext, "load", side_effect=[self.ctx, changed]):
            self.assertEqual(self.cli("--execute")[0], 1)
            changed.verify_resource.assert_not_called()

    def test_old_foundation_reports_required_chapter_without_exposing_parameters(self):
        del self.ctx.state["outputs"]["notificationPlan"]
        with patch.object(deploy.OperationContext, "load", return_value=self.ctx):
            self.assertEqual(self.cli(), (1, {"status": "failed", "requiredChapter": "05"}))
        self.ctx.request.assert_not_called()

    def test_routing_requires_live_and_explicit_delivery_confirmation(self):
        ctx = fixture("live")
        with patch.object(deploy.OperationContext, "load", return_value=ctx), \
                patch.object(deploy.notification_preflight, "verify", return_value=(active("live"), [])), \
                patch.object(deploy.notification_alerts, "plan"), \
                patch.object(deploy.notification_alerts, "summary", return_value={"targeted": 1, "changes": 0}), \
                patch.object(deploy.notification_alerts, "verify_health") as health, \
                patch.object(deploy.notification_alerts, "apply") as apply:
            self.assertEqual(self.cli("--switch-alerts", "--execute")[0], 1)
            self.assertEqual(self.cli("--switch-alerts", "--restore-alerts")[0], 1)
            self.assertEqual(self.cli("--confirm-health")[0], 1)
            self.assertEqual(self.cli("--switch-alerts")[0], 0)
            apply.assert_not_called()
            health.assert_not_called()
            self.assertEqual(self.cli("--switch-alerts", "--execute", "--confirm-health")[0], 0)
            health.assert_called_once_with(ctx)
            apply.assert_called_once()
            ctx.config["monitoring"]["notificationSettings"]["phase"] = "standby"
            self.assertEqual(self.cli("--switch-alerts")[0], 1)

    def test_restore_does_not_depend_on_the_new_jobs_or_their_health(self):
        with patch.object(deploy.OperationContext, "load", return_value=fixture("live")), \
                patch.object(deploy.notification_preflight, "verify") as jobs, \
                patch.object(deploy.notification_alerts, "plan"), \
                patch.object(deploy.notification_alerts, "summary", side_effect=[
                    {"targeted": 2, "changes": 2}, {"targeted": 2, "changes": 0}]), \
                patch.object(deploy.notification_alerts, "verify_health") as health, \
                patch.object(deploy.notification_alerts, "apply") as apply:
            code, result = self.cli("--restore-alerts", "--execute")
            self.assertEqual((code, result["action"]), (0, "restore"))
            jobs.assert_not_called()
            health.assert_not_called()
            apply.assert_called_once()
