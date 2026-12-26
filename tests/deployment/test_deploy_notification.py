"""第08章の個別配備、通知の一括切替を合成環境で確認する。"""
import io
import json
import unittest
from contextlib import nullcontext, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from deployment import deploy_notification as deploy
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS
from tests.deployment.test_notification_preflight import STEM, REGULAR, job, mail, monitor
from tests.support.bicep_helpers import compile_bicep

DIGEST = deploy.notification_image.IMAGE_DIGEST


def fixture(phase="live"):
    groups = ("id", "nw", "monitor", "svc", "maint")
    settings = {"phase": phase, "domainName": "alerts.example.com", "dataLocation": "Japan"}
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
        "workspace": monitoring + "/providers/Microsoft.OperationalInsights/workspaces/log-" + STEM,
        "appi": monitoring + "/providers/Microsoft.Insights/components/appi-" + STEM,
        "auditPlatform": storage["collectPlatform"]["id"],
        "auditDocument": storage["collectDocumentIntelligence"]["id"],
        "auditFoundry": [v["id"] for k, v in storage.items() if k.startswith("collectFoundry-")],
        "certificateEnvironment": environment, "certificateJobName": "certificate",
    }
    basis = {"environmentId": environment, "storageAccountName": "sttestegakumicert",
             "registryName": "crtestegakumiapp", "registryServer": "crtestegakumiapp.azurecr.io"}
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


def active():
    jobs = {"mail": mail(trigger="Schedule"), "notify": monitor("monitor"),
            "watch": job("notification-watch", "Schedule", MODE="watch", ENABLED="true", OUTBOX_URL=REGULAR)}
    for item in jobs.values():
        item["template"]["containers"][0]["image"] = "crtestegakumiapp.azurecr.io/notification-worker@" + DIGEST
    return jobs


class NotificationDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.ctx = fixture()
        self.plan = self.ctx.state["outputs"]["notificationPlan"]
        self.inputs = deploy._runtime_inputs(self.ctx, self.plan)
        self.fw = {"stem": STEM, "mailPrefix": self.plan["mailPrefix"],
                   "monitoringGroup": self.ctx.config["resourceGroupNames"]["monitor"],
                   "firewallPolicyName": self.plan["firewallPolicyName"]}

    def test_runtime_uses_the_pinned_image_with_or_without_a_legacy_setting(self):
        self.assertEqual(self.inputs["settings"]["imageDigest"], DIGEST)
        legacy = self.ctx.config["monitoring"]["notificationSettings"]
        legacy["imageDigest"] = "sha256:" + "0" * 64
        self.assertEqual(deploy._runtime_inputs(self.ctx, self.plan), self.inputs)
        self.assertEqual(legacy["imageDigest"], "sha256:" + "0" * 64)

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

    def test_one_execution_releases_delivery_only_after_health_and_full_readback(self):
        for case in ("plan", "paused", "new", "resume", "health", "drift", "partial", "rerouted", "network",
                     "import_failed", "upgrade"):
            ctx = fixture()
            before = active() if case in ("paused", "resume", "upgrade") else {}
            stamp = "2024-01-01T12:30:00Z"
            if before:
                ctx.request.return_value = self.record("Succeeded", timestamp=stamp)
            if case == "upgrade":
                before["watch"]["template"]["containers"][0]["image"] = "old"
            steps = []
            def ensure(selected, *, execute, deployed_at):
                self.assertIs(selected, ctx)
                self.assertEqual(deployed_at, stamp if case in ("paused", "resume") else None)
                if not execute:
                    return "reuse" if deployed_at else "import"
                steps.append("image")
                if case == "import_failed":
                    raise deploy.OperationError("import failed")
                return "reuse" if deployed_at else "imported"
            def apply(*args):
                steps.append(args[1])
                if args[1] == "workloads":
                    self.assertTrue(args[2]["settings"]["holdDelivery"])
            def gate(*args, release=False, allow_legacy=False):
                if release:
                    steps.append("release")
                    return "live"
                return "paused"
            def health(*args):
                steps.append("health")
                if case == "health":
                    raise deploy.OperationError("health")
            def switch(*args):
                steps.append("detach")
                if case == "drift":
                    raise deploy.OperationError("drift")
            net = [None, None] if before else [self.fw, self.fw if case == "network" else None, None]
            counts = [{"targeted": 2, "changes": 2}, {"targeted": 2, "changes": int(case == "partial")}]
            if case == "paused":
                counts[0]["changes"] = 0
            routes = [1, 1, int(case == "rerouted")] if case in ("resume", "rerouted") else [0, 0, 0]
            with (self.subTest(case=case), patch.object(deploy, "_guard_existing"),
                  patch.object(deploy.notification_image, "ensure", side_effect=ensure),
                  patch.object(deploy, "_check_executions"), patch.object(deploy, "_template"),
                  patch.object(deploy.notification_preflight, "verify", side_effect=[(before, []), (active(), [])]),
                  patch.object(deploy.notification_network, "plan", side_effect=net),
                  patch.object(deploy, "_deploy", side_effect=apply),
                  patch.object(deploy, "_wait_healthy", side_effect=health),
                  patch.object(deploy, "_delivery_gate", side_effect=gate),
                  patch.object(deploy.notification_alerts, "guard_health_rules", side_effect=routes),
                  patch.object(deploy.notification_alerts, "plan"),
                  patch.object(deploy.notification_alerts, "summary", side_effect=counts),
                  patch.object(deploy.notification_alerts, "apply", side_effect=switch)):
                if case in ("new", "resume", "plan", "paused", "upgrade"):
                    execute = case in ("new", "resume", "upgrade")
                    result = deploy._runtime(ctx, SimpleNamespace(execute=execute), "live")
                    self.assertEqual(result["imageDigest"], DIGEST)
                    self.assertEqual(result["imageAction"], {"paused": "reuse", "resume": "reuse",
                                     "plan": "import"}.get(case, "imported"))
                    self.assertFalse(result["deliveryVerified"])
                    self.assertEqual(result["deletions"], 0)
                    self.assertEqual(result["delivery"], {"paused": "paused", "plan": "unconfigured"}.get(case, "live"))
                    self.assertEqual(result["scheduled"], case != "plan")
                    self.assertEqual(result["healthRoutesToDetach"], int(case == "resume"))
                    expected = ["image", *result["modules"], "health", "detach", "release"] if execute else []
                    self.assertEqual(steps, expected)
                else:
                    with self.assertRaises(deploy.OperationError):
                        deploy._runtime(ctx, SimpleNamespace(execute=True), "live")
                    self.assertNotIn("release", steps)
                    if case in ("health", "network"):
                        self.assertNotIn("detach", steps)
                    if case == "network":
                        self.assertEqual(steps, ["image", "acs"])
                    if case == "import_failed":
                        self.assertEqual(steps, ["image"])

    def test_metadata_release_preserves_private_scope_and_checks_readback(self):
        for case in ("ok", "unverified", "public", "stale"):
            calls = []
            def request(method, path, api, **kwargs):
                calls.append(method)
                if method == "PATCH":
                    self.assertEqual(kwargs["headers"], {"If-Match": "tag"})
                    self.assertEqual(kwargs["body"], {"properties": {"metadata": {"delivery": "live"}}})
                    return {"statusCode": 200}
                mode = "live" if case == "ok" and len(calls) == 3 else "paused"
                props = {"metadata": {"delivery": mode}, "publicAccess": "None" if case != "public" else "Blob"}
                if case == "unverified":
                    props["metadata"]["other"] = "unowned"
                return {"statusCode": 200, "body": {"id": path, "etag": "tag", "properties": props}}
            self.ctx.request.side_effect = request
            if case == "ok":
                self.assertEqual(deploy._delivery_gate(self.ctx, release=True), "live")
                self.assertEqual(calls, ["GET", "PATCH", "GET"])
            else:
                with self.assertRaises(deploy.OperationError):
                    deploy._delivery_gate(self.ctx, release=True)
                self.assertEqual(calls.count("PATCH"), int(case == "stale"))

    def test_legacy_container_requires_paused_deployment_before_release(self):
        def read(method, path, api):
            self.assertEqual(method, "GET")
            return {"statusCode": 200, "body": {"id": path, "properties": {"publicAccess": "None"}}}
        self.ctx.request.side_effect = read
        self.assertEqual(deploy._delivery_gate(self.ctx, allow_legacy=True), "legacy")
        for release in (False, True):
            with self.assertRaises(deploy.OperationError):
                deploy._delivery_gate(self.ctx, release=release)

    def test_outbox_reuse_requires_its_own_service_group_deployment_and_private_container(self):
        service = deploy.cleanup._rg_id(self.ctx.config, "svc")
        container = (service + "/providers/Microsoft.Storage/storageAccounts/sttestegakumicert"
                     + "/blobServices/default/containers/notification-outbox")
        deployment = service + "/providers/Microsoft.Resources/deployments/" + STEM + "-notification-outbox"
        resources = {
            container: {"id": container, "properties": {"publicAccess": "None", "metadata": {"delivery": "live"}}},
            deployment: {"id": deployment, "properties": {"outputResources": [{"id": container}]}},
        }

        def read(transport, path, kind):
            if kind == "identity":
                return None
            return resources[path]

        with patch.object(deploy.cleanup, "_notification_read", side_effect=read), \
                patch.object(deploy.cleanup, "_notification_iam"):
            deploy._guard_existing(self.ctx, "live", [])
            for key in ("hasImmutabilityPolicy", "hasLegalHold"):
                with self.subTest(key=key), patch.dict(resources[container]["properties"], {key: True}), \
                        self.assertRaises(deploy.OperationError):
                    deploy._guard_existing(self.ctx, "live", [])
            resources[deployment]["properties"]["outputResources"] = [{"id": container + "-other"}]
            with self.assertRaises(deploy.OperationError):
                deploy._guard_existing(self.ctx, "live", [])

    def test_active_or_unrecognized_execution_blocks_queue_change(self):
        def history(transport, scope, kind):
            monitor = deploy.cleanup._rg_id(self.ctx.config, "monitor")
            base = monitor + "/providers/Microsoft.App/jobs/caj-" + STEM + "-"
            self.assertIn(scope, [base + key + "/executions" for key in ("notify", "mail", "watch")])
            return [{"id": scope + "/example", "properties": {"status": status}}]
        with patch.object(deploy.cleanup, "_notification_collection", side_effect=history):
            for status in ("Running", "Pending", "Unknown"):
                with self.assertRaises(deploy.OperationError):
                    deploy._check_executions(self.ctx, active())
            status = "Succeeded"
            deploy._check_executions(self.ctx, active())

    def test_all_notification_identities_require_the_identity_group_and_owner(self):
        observed = []
        module = "id"

        def existing(transport, path, kind):
            if kind != "identity":
                return None
            observed.append(path)
            return {"id": path, "name": path.split("/")[-1], "tags": deploy.resource_tags(self.ctx.config, module),
                    "location": "japaneast", "type": "Microsoft.ManagedIdentity/userAssignedIdentities", "properties": {}}

        with patch.object(deploy.cleanup, "_notification_read", side_effect=existing), \
                patch.object(deploy.cleanup, "_notification_iam"):
            deploy._guard_existing(self.ctx, "live", [])
            base = (deploy.cleanup._rg_id(self.ctx.config, "id")
                    + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-" + STEM + "-")
            self.assertCountEqual(observed, [base + name for name in ("notify", "notify-send", "notify-pull", "mail-pull")])
            module = "other"
            with self.assertRaises(deploy.cleanup.CleanupError):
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
            return {"action": "live"}
        self.ctx.record.side_effect = check
        with patch.object(deploy.OperationContext, "load", return_value=self.ctx) as load, \
                patch.object(deploy, "_runtime", side_effect=check):
            self.assertEqual(self.cli(), (0, {"action": "live", "status": "planned"}))
            self.assertEqual(load.call_count, 2)
        lock.__exit__.assert_called_once()
        changed = fixture("link")
        with patch.object(deploy.OperationContext, "load", side_effect=[self.ctx, changed]):
            self.assertEqual(self.cli("--execute")[0], 1)
            changed.verify_resource.assert_not_called()

    def test_old_foundation_reports_required_chapter_without_exposing_parameters(self):
        del self.ctx.state["outputs"]["notificationPlan"]
        with patch.object(deploy.OperationContext, "load", return_value=self.ctx):
            self.assertEqual(self.cli(), (1, {"status": "failed", "requiredChapter": "05"}))
        self.ctx.request.assert_not_called()

    def test_interrupted_import_reports_registry_check_before_retry(self):
        with patch.object(deploy.OperationContext, "load", return_value=self.ctx), \
                patch.object(deploy, "_runtime", side_effect=deploy._ImageImportError("private")):
            self.assertEqual(self.cli("--execute"), (1, {"status": "failed", "checkRegistryBypass": True}))

    def test_linked_domain_alone_does_not_authorize_delivery(self):
        with patch.object(deploy.OperationContext, "load", return_value=fixture("link")), \
                patch.object(deploy, "_runtime") as runtime:
            self.assertEqual(self.cli("--execute")[0], 1)
            runtime.assert_not_called()
