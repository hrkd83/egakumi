"""azdの各段階を正しい順で実行し、失敗時に止まることを検証する。

偽のCLIとARM transportで事前確認・監視準備・構築後設定・撤去の境界を再現する。秘密の一時入力や保持設定を扱うため、成功系だけでなく中断時の挙動も調べる。
"""
from __future__ import annotations

import copy
import contextlib
import io
import json
import os
import stat
import unittest
from unittest import mock
from uuid import UUID

from deployment import lifecycle
from deployment.helpers import cleanup
from deployment.helpers.configuration import normalize_configuration
from deployment.helpers.foundry_accounts import ai_account_ids
from tests.support.configuration_fixtures import connection_fixture, fixture, profile_options, ssh_fixture_key


from tests.support.lifecycle_fixtures import LifecycleFixture, ScriptedTransport, response_policy


class LifecycleTests(LifecycleFixture, unittest.TestCase):
    """azdの各段階を正しい順で実行し、失敗時に止まることを検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""

    def test_ca_only_resume_verifies_current_routing_independently_of_the_foundation_phase(self):
        self.config["monitoring"]["notificationSettings"] = {"phase": "live"}
        for recorded in (False, True):
            outputs = {"gateway": {"enabled": True}, "ingressMonitoringPlan": {"notificationLive": recorded}}
            state = {"outputs": outputs}
            self.firewall_ca.deploy_renewal.reset_mock()
            with self.subTest(recorded=recorded), \
                 mock.patch.object(lifecycle, "azure_preflight"), mock.patch.object(lifecycle, "ArmTransport") as arm, \
                 mock.patch.object(lifecycle, "_read_core_checkpoint", return_value=state), \
                 mock.patch("deployment.helpers.notification_alerts.plan") as plan, \
                 mock.patch("deployment.deploy_notification._delivery_gate", return_value="live"), \
                 mock.patch("deployment.helpers.notification_alerts.summary", return_value={"targeted": 3, "changes": 0}), \
                 contextlib.redirect_stdout(io.StringIO()):
                lifecycle.finish_firewall_ca(self.config)
                plan.assert_called_once()
                self.assertIs(plan.call_args.args[0].transport, arm.return_value)
                self.assertIs(plan.call_args.args[0].state, state)
                self.firewall_ca.deploy_renewal.assert_called_once_with(
                    lifecycle.selected_firewall_ca_image(self.config), outputs, existing_alert_routes=[])
                self.assertIs(outputs["ingressMonitoringPlan"]["notificationLive"], recorded)

    def test_ca_only_resume_stops_on_mixed_or_unverifiable_routing(self):
        from operations.common import OperationError
        self.config["monitoring"]["notificationSettings"] = {"phase": "live"}
        state = {"outputs": {"gateway": {"enabled": True}, "ingressMonitoringPlan": {"notificationLive": True}}}
        for counts, error in (({"targeted": 2, "changes": 2}, None), ({"targeted": 2, "changes": 1}, None),
                              ({"targeted": 0, "changes": 0}, None),
                              (None, OperationError("unavailable"))):
            with self.subTest(counts=counts), mock.patch.object(lifecycle, "azure_preflight"), \
                 mock.patch.object(lifecycle, "ArmTransport"), \
                 mock.patch.object(lifecycle, "_read_core_checkpoint", return_value=state), \
                 mock.patch("deployment.helpers.notification_alerts.plan", side_effect=error), \
                 mock.patch("deployment.helpers.notification_alerts.summary", return_value=counts), \
                 self.assertRaisesRegex(lifecycle.DeploymentError, "notification"):
                lifecycle.finish_firewall_ca(self.config)
            self.firewall_ca.deploy_renewal.assert_not_called()

    def test_live_foundation_reapply_cannot_switch_or_undo_restoration(self):
        self.config["monitoring"]["notificationSettings"] = {"phase": "live"}
        previous = {**self.outputs(), "gateway": {"enabled": True}, "ingressMonitoringPlan": {"notificationLive": False}}
        lifecycle._save_deployment_state(self.config, previous)
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport"), \
             mock.patch("deployment.helpers.notification_preflight.verify", return_value=({}, {})), \
             mock.patch("deployment.helpers.notification_preflight.deployed"), \
             mock.patch("deployment.helpers.notification_alerts.plan"), \
             mock.patch("deployment.helpers.notification_alerts.summary", return_value={"targeted": 2, "changes": 2}), \
             mock.patch.object(lifecycle, "deploy_monitoring") as deploy:
            with self.assertRaisesRegex(lifecycle.DeploymentError, "notification switch"):
                lifecycle.preprovision(self.config)
            deploy.assert_not_called()
            outputs = self.outputs()
            self.core_completion_response(outputs)
            outputs["ingressMonitoringPlan"]["notificationLive"] = True
            with self.assertRaisesRegex(lifecycle.DeploymentError, "notification routing"):
                lifecycle.finish_certificate_core(self.config, outputs, mock.Mock(), "synthetic", "")
            lifecycle.deploy_public_ingress.assert_not_called()
            self.firewall_ca.deploy_renewal.assert_not_called()

    def test_live_foundation_reapply_requires_active_delivery_after_routes_are_detached(self):
        self.config["monitoring"]["notificationSettings"] = {"phase": "live"}
        previous = {**self.outputs(), "gateway": {"enabled": True}, "ingressMonitoringPlan": {"notificationLive": False}}
        lifecycle._save_deployment_state(self.config, previous)
        for metadata in ({"delivery": "paused"}, {}):
            def read(method, path, api):
                self.assertEqual(method, "GET")
                self.assertTrue(path.endswith("/containers/notification-outbox"))
                return {"statusCode": 200, "body": {"id": path, "properties": {
                    "publicAccess": "None", "metadata": metadata}}}

            with self.subTest(metadata=metadata), \
                 mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
                 mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport"), \
                 mock.patch("deployment.helpers.notification_preflight.verify", return_value=({}, {})), \
                 mock.patch("deployment.helpers.notification_preflight.deployed"), \
                 mock.patch("deployment.helpers.notification_alerts.plan"), \
                 mock.patch("deployment.helpers.notification_alerts.summary", return_value={"targeted": 2, "changes": 0}), \
                 mock.patch("operations.common.OperationContext.request", side_effect=read) as request, \
                 mock.patch.object(lifecycle, "deploy_monitoring") as deploy:
                with self.assertRaisesRegex(lifecycle.DeploymentError, "notification"):
                    lifecycle.preprovision(self.config)
                request.assert_called_once()
                deploy.assert_not_called()

    def test_prepared_foundation_keeps_standard_routes_until_the_individual_deployment(self):
        from deployment.helpers import notification_alerts
        from operations.common import OperationError
        from tests.deployment.test_notification_alerts import Fixture

        for phase in ("prepare", "link"):
            ctx = Fixture()
            ctx.config["monitoring"]["notificationSettings"]["phase"] = phase
            self.config["monitoring"]["notificationSettings"] = {"phase": phase}
            lifecycle._save_deployment_state(self.config, {
                **self.outputs(), "gateway": {"enabled": True}, "notificationPlan": {"stem": self.config["resourceStem"]},
                "ingressMonitoringPlan": ctx.saved})
            with self.subTest(phase=phase), \
                 mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
                 mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport"), \
                 mock.patch("deployment.helpers.notification_preflight.verify", return_value=({}, {})), \
                 mock.patch("operations.common.OperationContext", return_value=ctx), \
                 mock.patch.object(lifecycle, "deploy_monitoring") as deploy:
                with self.assertRaisesRegex(lifecycle.DeploymentError, "chapter 08"):
                    lifecycle.preprovision(self.config)
                deploy.assert_not_called()
                with self.assertRaises(OperationError):
                    notification_alerts.plan(ctx)
                self.assertEqual(ctx.writes, [])

    def test_legacy_routes_are_discovered_by_resource_type_and_page_without_a_notification_plan(self):
        stem = self.config["resourceStem"]
        root = cleanup._rg_id(self.config, "monitor") + "/providers/Microsoft.Insights/"
        def alert(kind, name, groups):
            return {"id": root + kind + "/" + name, "properties": {
                "actions": groups if kind == "metricAlerts" else {"actionGroups": groups}}}

        def page(*items):
            return {"statusCode": 200, "body": {"value": list(items)}}

        query = "scheduledQueryRules"
        normal, failure = (f"la-{stem}-firewall-ca-" + item for item in ("normal", "execution"))
        tls = f"la-{stem}-public-tls-normal"
        metric, activity = f"ma-{stem}-firewall-unhealthy", f"ala-{stem}-service-health"
        pages = [page(alert(query, normal, ["group"]), alert(query, "la-other-normal", ["group"])),
                 page(alert(query, failure, ["group"]), alert(query, tls, ["group"])),
                 page(alert("metricAlerts", metric, [{"actionGroupId": "group"}]),
                      alert("metricAlerts", f"ma-{stem}-law-export-failed", [])),
                 page(alert("activityLogAlerts", activity, [{"actionGroupId": "group"}]))]
        pages[0]["body"]["nextLink"] = root + query + "?api-version=" + cleanup.API[query] + "&$skip=2"
        for phase in (None, "prepare", "link"):
            if phase:
                self.config["monitoring"]["notificationSettings"] = {"phase": phase}
            else:
                self.config["monitoring"].pop("notificationSettings", None)
            with self.subTest(phase=phase):
                transport = ScriptedTransport(pages)
                routes = self.read_alert_routes(self.config, transport)
                self.assertEqual(routes, sorted([normal, failure, tls, metric, activity]))
                self.assertFalse(transport.responses or transport.mutations())
                ca = ScriptedTransport(pages[:2])
                self.assertEqual(self.read_alert_routes(self.config, ca, ca_only=True), sorted([normal, failure]))
                self.assertFalse(ca.responses or ca.mutations())
        for malformed in ({"statusCode": 403}, page({"id": "/other"}), page({"id": root + query + "/" + normal})):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "alert routes"):
                self.read_alert_routes(self.config, ScriptedTransport([malformed]))

    def test_legacy_foundation_preserves_routes_at_core_ingress_and_standalone_ca_resume(self):
        stem = self.config["resourceStem"]
        tls = f"la-{stem}-public-tls-normal"
        activity = f"ala-{stem}-service-health"
        ca = f"la-{stem}-firewall-ca-normal"
        self.config["monitoring"].pop("notificationSettings", None)
        previous = {**self.outputs(), "gateway": {"enabled": True}, "ingressMonitoringPlan": {"notificationLive": False}}
        lifecycle._save_deployment_state(self.config, previous)
        self.alert_routes.return_value = [tls]
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), \
             mock.patch("deployment.helpers.notification_preflight.verify"), \
             mock.patch.object(lifecycle, "ArmTransport", return_value=self.preprovision_transport()), \
             mock.patch.object(lifecycle, "capacity_preflight"), mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()), \
             mock.patch.object(lifecycle, "configure_app_insights_cap"), contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        values = json.loads(self.paths.parameters.read_text(encoding="utf-8"))["parameters"]
        self.assertEqual(values["configuration"]["value"]["monitoring"]["existingAlertRoutes"], [tls])
        self.assertNotIn("existingAlertRoutes", self.config["monitoring"])
        outputs = self.outputs()
        self.core_completion_response(outputs)
        self.alert_routes.return_value = [activity]
        with mock.patch.object(lifecycle, "verify_apim_endpoint", return_value={}), \
             mock.patch.object(lifecycle, "azure_preflight"), mock.patch.object(lifecycle, "ArmTransport") as arm, \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.finish_certificate_core(self.config, outputs, arm.return_value, "synthetic", "")
            applied = lifecycle.deploy_public_ingress.call_args.args[1]
            self.assertEqual(applied["ingressMonitoringPlan"]["existingAlertRoutes"], [activity])
            self.alert_routes.return_value = [ca]
            lifecycle.finish_firewall_ca(self.config)
            self.alert_routes.assert_called_with(self.config, arm.return_value, ca_only=True)
            self.assertEqual(self.firewall_ca.deploy_renewal.call_args.kwargs["existing_alert_routes"], [ca])

    def test_monitoring_only_checkpoint_preserves_scope_for_repeated_live_retry(self):
        self.config["monitoring"]["notificationSettings"] = {"phase": "live"}
        original = {"notificationLive": False, "networkResourceIds": ["fixture-network"]}
        full = {**self.outputs(), "gateway": {"enabled": True}, "ingressMonitoringPlan": original}
        lifecycle._save_deployment_state(self.config, full)
        monitoring = {**self.outputs(), "gateway": {}, "ingressMonitoringPlan": {}}
        for changes in (0, 2):
            state = lifecycle._save_deployment_state(self.config, monitoring)
            self.assertEqual(state["previousIngressMonitoringPlan"], original)
            with mock.patch("deployment.helpers.notification_alerts.plan") as plan, \
                 mock.patch("deployment.deploy_notification._delivery_gate", return_value="live"), \
                 mock.patch("deployment.helpers.notification_alerts.summary", return_value={"targeted": 2, "changes": changes}):
                observed = lifecycle._observed_notification_live(self.config, state, self.paths, mock.Mock())
            self.assertIs(observed, changes == 0)
            self.assertEqual(plan.call_args.args[0].state["outputs"]["ingressMonitoringPlan"], original)
            self.assertEqual(state["outputs"]["ingressMonitoringPlan"], {})
            self.assertEqual(lifecycle._read_core_checkpoint(self.config)["outputs"]["ingressMonitoringPlan"], {})
        latest = lifecycle._save_deployment_state(self.config, {
            **full, "ingressMonitoringPlan": {"notificationLive": True, "networkResourceIds": ["new-network"]}})
        self.assertNotIn("previousIngressMonitoringPlan", latest)
        latest["previousIngressMonitoringPlan"] = original
        self.assertEqual(lifecycle._notification_scope(latest)["networkResourceIds"], ["new-network"])
        latest["outputs"]["ingressMonitoringPlan"] = {}
        with self.assertRaisesRegex(lifecycle.DeploymentError, "monitoring scope"):
            lifecycle._observed_notification_live(self.config, latest, self.paths, mock.Mock())

    def preprovision_with_storage(self, previous, policy_response):
        transport = self.preprovision_transport()
        monitoring = f"/deployments/{self.config['resourceStem']}-monitoring?api-version=2022-09-01"
        index = next(i for i, path in enumerate(transport.expected_get_paths) if path.endswith(monitoring))
        transport.responses[index] = {"statusCode": 200, "headers": {},
            "body": {"properties": {"outputs": {"auditStorage": {"value": previous}}}}}
        policy, = previous["immutabilityPolicyIds"]
        transport.responses.insert(index + 1, policy_response)
        paths = transport.expected_get_paths
        transport.expected_get_paths = (*paths[:index + 1], policy + "?api-version=2023-05-01", *paths[index + 1:])
        return transport

    def test_acme_delegation_failure_stops_before_provider_registration(self):
        dns_subscription = str(UUID(int=23, version=4))
        self.config["certificate"]["azureDnsSubscriptionId"] = dns_subscription
        with mock.patch.object(lifecycle, "local_preflight"), \
             mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "ArmTransport") as transport, \
             mock.patch.object(lifecycle, "_verify_acme_dns", wraps=type(self)._real_dns_preflight), \
             mock.patch.object(lifecycle, "verify_acme_delegation", side_effect=ValueError("challenge CNAME missing")) as verify, \
             mock.patch.object(lifecycle, "register_providers") as register:
            with self.assertRaisesRegex(ValueError, "challenge CNAME missing"):
                lifecycle.preprovision(self.config)
        self.assertEqual(transport.call_args.args[0]["subscriptionId"], dns_subscription)
        self.assertEqual(transport.call_args.args[0]["tenantId"], self.config["tenantId"])
        verify.assert_called_once_with(self.config, transport.return_value)
        register.assert_not_called()

    _real_dns_preflight = staticmethod(lifecycle._verify_acme_dns)

    def test_foundation_routing_and_legacy_foundry_inventory(self):
        candidates = profile_options()["services"]["modelDeployments"]
        retained = next(model for model in candidates if model["name"] == "gpt-6.1-sol")
        skipped = next(model for model in candidates if model["name"] == "gpt-realtime-2.1-mini")
        self.config["services"]["modelDeployments"] = [retained, skipped]
        selected = {**retained, "modelVersion": "2025-01-01", "skuName": "DataZoneStandard", "capacity": 5, "quotaUsageName": "Fixture.Usage"}
        plan = {"location": self.config["foundryLocations"]["foundryLanguage"], "models": [selected], "skipped": [
            {"name": skipped["name"], "reason": "configured-sku-not-listed"},
        ]}
        config = lifecycle.parameters(self.config, "core")["parameters"]["configuration"]["value"]
        self.assertNotIn("foundryDeploymentPlan", config)
        self.assertNotIn("modelDeployments", config["services"])
        self.assertNotIn("foundryModels", lifecycle.state_from_outputs(self.config, self.outputs()))
        api_names = {api["name"] for api in config["infrastructureApiDefinitions"]}
        self.assertIn("openai-inference-v1", api_names)
        self.assertIn("openai-realtime-ws-v1", api_names)

        outputs = {**self.outputs(), "foundryDeploymentPlan": plan}
        state = lifecycle.state_from_outputs(self.config, outputs)
        self.assertEqual(state["foundryModels"], [selected])
        self.assertEqual(state["skippedFoundryModels"], plan["skipped"])
        for invalid in ({**plan, "skipped": []}, {**plan, "location": "westus"},
                        {**plan, "models": [{**selected, "skuName": "ProvisionedManaged"}]},
                        {**plan, "models": [{**selected, "modelVersion": "latest"}]}):
            with self.assertRaises(lifecycle.DeploymentError):
                lifecycle.state_from_outputs(self.config, {**outputs, "foundryDeploymentPlan": invalid})
        lifecycle._save_deployment_state(self.config, outputs)
        retained_state = lifecycle._save_deployment_state(self.config, self.outputs())
        self.assertEqual(retained_state["foundryModels"], [selected])
        self.assertEqual(retained_state["skippedFoundryModels"], plan["skipped"])

    def test_foundation_postprovision_preserves_api_configuration_and_cleans_inputs(self):
        """基盤の再配置は API の説明や公開設定を書き換えず、入口だけを仕上げる。"""
        outputs = self.outputs()
        outputs["endpoints"] = {"public": "https://fixture.example.com"}
        receipt = lifecycle.ROOT / ".local/test/state/api-catalog-publication.json"
        transport = mock.Mock()
        transport.request.side_effect = AssertionError("Foundation must not update API resources")
        for fails in (False, False, True):
            response = self.core_completion_response(outputs)
            lifecycle.protected_json(receipt, {"status": "explicit-api-publication"})
            with mock.patch.object(lifecycle, "run", side_effect=[{"CORE_DEPLOYMENT_NAME": "owned-core"}, response]), \
                 mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
                 mock.patch.object(lifecycle, "verify_apim_endpoint", side_effect=ValueError("ingress-failed") if fails else None,
                                   return_value={"enabled": True, "l7IngressEnabled": True, "runtimeVerified": False}) as ingress, \
                 contextlib.redirect_stdout(io.StringIO()):
                if fails:
                    with self.assertRaisesRegex(ValueError, "ingress-failed"):
                        lifecycle.postprovision(self.config)
                else:
                    lifecycle.postprovision(self.config)
            ingress.assert_called_once()
            transport.request.assert_not_called()
            self.assertTrue((self.paths.state / "latest.json").exists())
            self.assertFalse(self.paths.parameters.exists())
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8")), {"status": "explicit-api-publication"})

    def test_postprovision_scopes_public_dns_to_its_subscription_and_keeps_azure_tenant(self):
        """DNSを別Subscriptionへ設定し、CMの認証テナントへ接続しない。"""
        self.config["certificate"].update(mode="dnsPlugin", plugin="Azure",
            azureDnsSubscriptionId="22222222-2222-2222-2222-222222222222")
        outputs = self.outputs()
        outputs["endpoints"] = {"public": "https://fixture.example.com"}
        response = self.core_completion_response(outputs)
        core, dns = mock.Mock(), mock.Mock()
        with mock.patch.object(lifecycle, "run", side_effect=[{"CORE_DEPLOYMENT_NAME": "owned-core"}, response]), \
             mock.patch.object(lifecycle, "ArmTransport", side_effect=[core, dns]) as factory, \
             mock.patch.object(lifecycle, "verify_apim_endpoint", return_value={"enabled": True, "l7IngressEnabled": True}), \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.postprovision(self.config)
        dns_config = factory.call_args_list[1].args[0]
        self.assertEqual(dns_config["subscriptionId"], "22222222-2222-2222-2222-222222222222")
        self.assertEqual(dns_config["tenantId"], self.config["tenantId"])
        self.public_dns.assert_called_once_with(self.config, outputs, core, dns)
        self.assertEqual(json.loads((lifecycle.ROOT / ".local/test/state/public-dns.json").read_text(encoding="utf-8")), {"status": "configured"})

    def test_public_dns_failure_preserves_deployment_state_and_removes_secret_inputs(self):
        """DNSの保存失敗を成功扱いにせず、構築記録と秘密入力回収を維持する。"""
        outputs = self.outputs()
        response = self.core_completion_response(outputs)
        lifecycle.protected_json(lifecycle.ROOT / ".local/test/state/public-dns.json", {"status": "old-success"})
        self.public_dns.side_effect = ValueError("Public DNS: record conflict")
        with mock.patch.object(lifecycle, "run", side_effect=[{"CORE_DEPLOYMENT_NAME": "owned-core"}, response]), \
             mock.patch.object(lifecycle, "ArmTransport"), \
             mock.patch.object(lifecycle, "verify_apim_endpoint", return_value={"enabled": True, "l7IngressEnabled": True}), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "record conflict"):
                lifecycle.postprovision(self.config)
        self.assertTrue((self.paths.state / "latest.json").exists())
        self.assertFalse(self.paths.parameters.exists())
        self.assertFalse((lifecycle.ROOT / ".local/test/state/public-dns.json").exists())

    def test_preprovision_all_mutable_paths_and_ingress_credentials_stay_in_temporary_root(self):
        """実 ROOT の鍵を読まず、常設L7入口/所有者チケット鍵をtempだけへ作成する。"""
        self.config["gateway"]["realtimeControlEnabled"] = True
        for path in (lifecycle.ROOT, self.paths.parameters, self.paths.state / "latest.json",
                     self.paths.state / "capacity.json"):
            self.assertTrue(path.resolve().is_relative_to(self.root.resolve()))
        transport = self.preprovision_transport()
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()), \
             mock.patch.object(lifecycle, "configure_app_insights_cap"), \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        for purpose in ("l7-ingress", "realtime-ticket"):
            path = self.paths.secrets / (purpose + "-" + self.config["resourceStem"] + ".json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["subscriptionId"], self.config["subscriptionId"])
        self.assertTrue(self.paths.parameters.exists())
        self.assertTrue((self.paths.state / "latest.json").exists())
        self.assertTrue(all(call.args[0].resolve().is_relative_to(self.root.resolve())
                            for call in lifecycle.protected_json.call_args_list))

    def test_preprovision_only_writes_bootstrap_password_to_protected_parameters(self):
        transport = self.preprovision_transport()
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()), \
             mock.patch.object(lifecycle, "configure_app_insights_cap"), \
             mock.patch.object(lifecycle, "_prepare_windows_bootstrap", return_value="PRIVATE_SERIAL_FIXTURE") as prepare, \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        self.assertEqual(prepare.call_args_list, [
            mock.call(self.config, transport, existing_vm_out={}, recorded_vm=None),
            mock.call(self.config, transport, existing_vm_out={}, recorded_vm={}),
        ])
        values = json.loads(self.paths.parameters.read_text(encoding="utf-8"))["parameters"]
        self.assertEqual(values["managementAdminPassword"]["value"], "PRIVATE_SERIAL_FIXTURE")
        self.assertNotIn("PRIVATE_SERIAL_FIXTURE", json.dumps(values["configuration"]))

    def test_management_identity_bindings_are_discovered_and_checked_again_before_core(self):
        path = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/rg-shared/"
                "providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-shared-example")
        binding = {"id": lifecycle._management_vm_id(self.config), "tenantId": self.config["tenantId"],
                   "vmId": "33333333-3333-3333-3333-333333333333", "principalId": "22222222-2222-2222-2222-222222222222",
                   "type": "SystemAssigned, UserAssigned", "userAssignedIdentities": {path: {
                       "principalId": "44444444-4444-4444-4444-444444444444",
                       "clientId": "55555555-5555-5555-5555-555555555555"}}}
        for changed in (False, True):
            def discover(config, transport, *, existing_vm_out, recorded_vm):
                existing_vm_out.update(copy.deepcopy(binding))
                if recorded_vm:
                    self.assertEqual(recorded_vm, binding)
                    if changed:
                        existing_vm_out.update(type="SystemAssigned", userAssignedIdentities={})
                return ""

            with (self.subTest(changed=changed), mock.patch.object(lifecycle, "local_preflight"),
                  mock.patch.object(lifecycle, "azure_preflight"), mock.patch.object(lifecycle, "register_providers"),
                  mock.patch.object(lifecycle, "ArmTransport", return_value=self.preprovision_transport()),
                  mock.patch.object(lifecycle, "_save_deployment_state"),
                  mock.patch.object(lifecycle, "capacity_preflight"), mock.patch.object(lifecycle, "lock_and_verify_policies"),
                  mock.patch.object(lifecycle, "load_secret_inputs", return_value={}),
                  mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()),
                  mock.patch.object(lifecycle, "configure_app_insights_cap"),
                  mock.patch.object(lifecycle, "_prepare_windows_bootstrap", side_effect=discover) as prepare,
                  contextlib.redirect_stdout(io.StringIO())):
                if changed:
                    with self.assertRaisesRegex(lifecycle.DeploymentError, "identity assignments changed"):
                        lifecycle.preprovision(self.config)
                    self.assertFalse(self.paths.parameters.exists())
                else:
                    lifecycle.preprovision(self.config)
                    values = json.loads(self.paths.parameters.read_text())["parameters"]
                    management = values["configuration"]["value"]["management"]
                    self.assertEqual(management["existingUserAssignedIdentities"], {path: {}})
                    self.assertNotIn("existingUserAssignedIdentities", self.config["management"])
                self.assertEqual(prepare.call_count, 2)

    def test_management_assignment_cannot_come_from_configuration_or_secrets(self):
        injected = {"existingUserAssignedIdentities": {"<MANAGED_IDENTITY_RESOURCE_ID>": {}}}
        with mock.patch.dict(self.config["management"], injected), self.assertRaises(lifecycle.DeploymentError):
            lifecycle.parameters(self.config, "core")
        with self.assertRaises(lifecycle.DeploymentError):
            lifecycle.parameters(self.config, "core", secrets={"configuration": {"management": injected}})

    def test_preprovision_passes_the_verified_broker_mode_as_a_boolean(self):
        self.config["credentialBroker"]["zoneRedundant"] = "auto"
        self.config["credentialBroker"]["backupRedundancy"] = "Geo"
        transport = self.preprovision_transport()
        report = {"sqlZoneRedundancy": {"brokerZoneRedundant": False}}
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight", return_value=report), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()), \
             mock.patch.object(lifecycle, "lock_and_verify_policies"), mock.patch.object(lifecycle, "configure_app_insights_cap"), \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        configuration = json.loads(self.paths.parameters.read_text())["parameters"]["configuration"]["value"]
        self.assertIs(configuration["credentialBroker"]["zoneRedundant"], False)
        self.assertEqual(configuration["credentialBroker"]["backupRedundancy"], "Geo")
        self.assertEqual(self.config["credentialBroker"]["zoneRedundant"], "auto")

    def test_monitoring_state_and_cap_are_ready_before_core_inputs(self):
        """監視段階の出力を記録し、Application Insightsの上限設定後に本体入力を用意する。"""
        events = []
        transport = self.preprovision_transport()
        outputs = self.outputs()

        def set_cap(config, actual_outputs):
            self.assertEqual(actual_outputs, outputs)
            self.assertEqual(json.loads((self.paths.state / "latest.json").read_text(encoding="utf-8"))["outputs"]["names"], outputs["names"])
            self.assertFalse(self.paths.parameters.exists())
            events.append("cap")

        self.apim_name.side_effect = lambda *args: events.append("apim-name") or {"status": "available-for-create"}
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", side_effect=lambda *args, **kwargs: events.append("monitoring") or outputs), \
             mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "configure_app_insights_cap", side_effect=set_cap), \
             contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        self.assertEqual(events, ["apim-name", "monitoring", "cap"])
        self.assertEqual(json.loads(self.paths.parameters.read_text(encoding="utf-8"))["parameters"]["phase"]["value"], "core")

    def test_standard_preprovision_leaves_deployments_to_foundry(self):
        self.config["capacityProfile"] = "dev"
        deployments = [
            {"name": name, "modelName": name, "modelVersion": "2025-04-14",
             "modelFormat": "OpenAI", "skuName": "GlobalStandard", "capacity": 1}
            for name in ("existing-model", "new-model")
        ]
        self.config["services"]["modelDeployments"] = deployments
        outputs = {**self.outputs(), "capacityProfile": "dev"}
        new_deployments = [{**deployments[1], "capacity": 3}]
        transport = self.preprovision_transport()
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight", return_value={"modelDeploymentsToCreate": new_deployments}), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=outputs), \
             mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "configure_app_insights_cap"), contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        generated = json.loads(self.paths.parameters.read_text(encoding="utf-8"))["parameters"]["configuration"]["value"]
        self.assertNotIn("modelDeployments", generated["services"])
        self.assertEqual([(row["name"], row["capacity"]) for row in self.config["services"]["modelDeployments"]],
                         [("existing-model", 1), ("new-model", 1)])

    def test_apim_name_conflict_stops_before_paid_deployment_and_does_not_choose_another_name(self):
        """固定名を使えないときは監視・VM等を作らず、同名の原因解消を待つ。"""
        self.apim_name.side_effect = lifecycle.ApimPreflightError("固定したAPIM名は利用できません。")
        with mock.patch.object(lifecycle, "local_preflight"), \
             mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "prepare_ingress_secrets", return_value={}), \
             mock.patch.object(lifecycle, "require_certificate_registry_ready"), \
             mock.patch.object(lifecycle, "register_providers"), \
             mock.patch.object(lifecycle, "ArmTransport", return_value=object()), \
             mock.patch.object(lifecycle, "deploy_monitoring") as deploy:
            with self.assertRaisesRegex(lifecycle.DeploymentError, "固定したAPIM名"):
                lifecycle.preprovision(self.config)
        deploy.assert_not_called()
        self.assertFalse((self.paths.state / "latest.json").exists())
        self.assertFalse(self.paths.parameters.exists())

    def test_monitoring_cap_failure_clears_core_inputs_and_preserves_cleanup_state(self):
        """上限設定に失敗した場合は本体配備を止め、監視資源の撤去用記録を残す。"""
        lifecycle.protected_json(self.paths.parameters, {"fixture": "PRIVATE_FIXTURE"})
        transport = self.preprovision_transport()
        cap_error = lifecycle.DeploymentError("Application Insights cap failed")
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()), \
             mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "configure_app_insights_cap", side_effect=cap_error), \
             self.assertRaisesRegex(lifecycle.DeploymentError, "Application Insights cap failed"):
            lifecycle.preprovision(self.config)
        self.assertFalse(self.paths.parameters.exists())
        self.assertTrue((self.paths.state / "latest.json").exists())
        self.assertEqual([call["method"] for call in transport.calls], ["GET"] * 5)
        self.assertIn("/deployments/", transport.calls[-2]["path"])
        self.assertTrue(transport.calls[-1]["path"].endswith(
            f"/Microsoft.Insights/components/appi-{self.config['resourceStem']}?api-version=2020-02-02"))
        self.assertFalse(transport.mutations())

    def test_arm_token_selects_subscription_only_and_verifies_returned_directory(self):
        auth = {"subscription": self.config["subscriptionId"], "tenant": self.config["tenantId"], "accessToken": "SECRET_FIXTURE"}
        with mock.patch.object(lifecycle, "run", return_value=auth) as run:
            actual = lifecycle.arm_access_token(self.config["subscriptionId"], self.config["tenantId"])
        self.assertEqual(actual, auth)
        self.assertIn("--subscription", run.call_args.args[0])
        self.assertNotIn("--tenant", run.call_args.args[0])
        self.assertNotIn("SECRET_FIXTURE", run.call_args.args[0])
        for invalid in ({**auth, "tenant": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}, {**auth, "subscription": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}, {**auth, "accessToken": ""}, {"accessToken": "SECRET_FIXTURE"}):
            with mock.patch.object(lifecycle, "run", return_value=invalid):
                with self.assertRaises(lifecycle.DeploymentError) as error:
                    lifecycle.arm_access_token(self.config["subscriptionId"], self.config["tenantId"])
                self.assertNotIn("SECRET_FIXTURE", str(error.exception))

    @unittest.skipIf(os.name == "nt", "POSIX mode check")
    def test_protected_json_creates_600_and_replaces_preexisting_644(self):
        path = self.root / "nested/parameters.json"
        lifecycle.protected_json(path, {"value": "first-fixture"})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        path.chmod(0o644)
        lifecycle.protected_json(path, {"value": "replacement-fixture"})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": "replacement-fixture"})
        self.assertEqual(list(path.parent.glob(".core-*")), [])

    def test_public_configuration_and_secret_parameters_are_separate(self):
        secret_inputs = {
            "managementAdminPassword": "SYNTHETIC_SSH_BOOTSTRAP_PASSWORD",
            "l7IngressSecret": "PRIVATE_INGRESS_SECRET_FIXTURE",
        }
        values = lifecycle.parameters(self.config, "core", secrets=secret_inputs)["parameters"]
        public = json.dumps(values["configuration"]["value"])
        self.assertNotIn("SYNTHETIC_SSH_BOOTSTRAP_PASSWORD", public)
        self.assertNotIn("PRIVATE_INGRESS_SECRET_FIXTURE", public)
        for name, value in secret_inputs.items():
            self.assertEqual(values[name]["value"], value)
        self.assertEqual(values["phase"]["value"], "core")

    def test_monitoring_state_keeps_expected_cleanup_ids_before_services_exist(self):
        outputs = self.outputs()
        ai_accounts = ai_account_ids(self.config)
        self.assertNotIn("services", outputs)
        actual = lifecycle.state_from_outputs(self.config, outputs)
        self.assertEqual(actual["serviceResourceIds"], outputs["cleanup"]["serviceResourceIds"])
        self.assertEqual(set(actual["serviceResourceIds"]), {"keyVault", "apimVault", "certificateVault", "apim", *ai_accounts})
        self.assertTrue(actual["serviceResourceIds"]["certificateVault"].endswith(f"/vaults/kv-{self.config['resourceStem']}-tls"))
        self.assertEqual(actual["serviceLocations"], {
            "keyVault": "japaneast", "apimVault": "japaneast", "certificateVault": "japaneast", "apim": "japaneast",
            **dict.fromkeys(ai_accounts, "eastus2")})

    def test_split_foundry_state_requires_matching_bicep_region_outputs(self):
        self.config["foundryLocations"].update(foundryLanguage="japaneast", foundryWorkflow="japaneast")
        outputs = self.outputs()
        regions = outputs["cleanup"].pop("serviceLocations")
        with self.assertRaisesRegex(lifecycle.DeploymentError, "must report the region"):
            lifecycle.state_from_outputs(self.config, outputs)
        outputs["cleanup"]["serviceLocations"] = regions
        self.assertEqual(lifecycle.state_from_outputs(self.config, outputs)["serviceLocations"], regions)
        regions["foundryWorkflow"] = "eastus2"
        with self.assertRaisesRegex(lifecycle.DeploymentError, "output service regions differ"):
            lifecycle.state_from_outputs(self.config, outputs)

    def test_existing_foundry_region_change_stops_after_reading_fixed_account(self):
        self.config["foundryLocations"]["foundryLanguage"] = "japaneast"
        identifier = ai_account_ids(self.config)["foundryLanguage"]
        transport = mock.Mock()
        transport.request.return_value = {"statusCode": 200, "body": {"id": identifier, "location": "East US 2"}}
        with self.assertRaisesRegex(lifecycle.DeploymentError, "existing foundryLanguage is in a different region"):
            self.verify_existing_foundry_locations(self.config, transport)
        transport.request.assert_called_once_with("GET", identifier + "?api-version=2025-06-01")

    def test_changed_foundry_region_is_checked_before_provider_registration(self):
        identity = {key: self.config[key] for key in ("subscriptionId", "tenantId", "resourceStem")}
        checkpoint = self.paths.state / "latest.json"
        lifecycle.protected_json(checkpoint, {**identity, "serviceLocations": {"foundryLanguage": "japaneast"}})
        identifier = ai_account_ids(self.config)["foundryLanguage"]
        transport = ScriptedTransport([{"statusCode": 200, "body": {"id": identifier, "location": "Japan East"}}],
                                      expected_get_paths=(identifier + "?api-version=2025-06-01",))
        self.foundry_region_preflight.side_effect = self.verify_existing_foundry_locations
        with mock.patch.object(lifecycle, "_assert_current_apim_instance"), \
             mock.patch.object(lifecycle, "_read_application_infrastructure_checkpoint"), \
             mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "selected_firewall_ca_image"), \
             mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "register_providers") as register:
            with self.assertRaisesRegex(lifecycle.DeploymentError, "existing foundryLanguage is in a different region"):
                lifecycle._preprovision(self.config)
        self.foundry_region_preflight.assert_called_once_with(self.config, transport)
        self.assertEqual(transport.responses, [])
        register.assert_not_called()

    def test_registered_providers_only_read_and_never_register(self):
        with mock.patch.object(lifecycle, "run", return_value={"registrationState": "Registered"}) as run, \
             mock.patch.object(lifecycle, "ensure_host_encryption") as encryption:
            lifecycle.register_providers(self.config)
        required = lifecycle.PROVIDERS
        self.assertEqual(run.call_count, len(required))
        self.assertTrue(all(call.args[0][:3] == ["az", "provider", "show"] for call in run.call_args_list))
        self.assertEqual({call.args[0][call.args[0].index("--namespace") + 1] for call in run.call_args_list}, set(required))
        encryption.assert_called_once_with(self.config)

    def test_azd_environment_mismatch_is_detected_before_azure_access(self):
        with mock.patch.object(lifecycle.shutil, "which", return_value="/mock/bin/tool"), mock.patch.dict(os.environ, {"AZURE_ENV_NAME": "another-environment"}):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "environment name"):
                lifecycle.local_preflight(self.config, check_power_shell=False)

    def test_azd_subscription_mismatch_is_detected_before_azure_access(self):
        with mock.patch.object(lifecycle.shutil, "which", return_value="/mock/bin/tool"), mock.patch.dict(os.environ, {"AZURE_SUBSCRIPTION_ID": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "AZURE_SUBSCRIPTION_ID"):
                lifecycle.local_preflight(self.config, check_power_shell=False)

    def test_failed_monitoring_preparation_removes_secret_parameters_but_keeps_cleanup_state(self):
        parameter_path, state_path = self.paths.parameters, self.paths.state / "latest.json"
        lifecycle.protected_json(parameter_path, {"fixture": "PREVIOUS_SECRET_FIXTURE"})
        transport = self.preprovision_transport()
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={"managementAdminPassword": "NEW_SECRET_FIXTURE"}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()), \
             mock.patch.object(lifecycle, "configure_app_insights_cap", side_effect=lifecycle.DeploymentError("mock cap failure")):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "mock cap failure"):
                lifecycle.preprovision(self.config)
        self.assertFalse(parameter_path.exists())
        self.assertTrue(state_path.exists())
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["serviceResourceIds"], self.outputs()["cleanup"]["serviceResourceIds"])
        self.assertNotIn("NEW_SECRET_FIXTURE", state_path.read_text(encoding="utf-8"))

    def test_first_up_prepares_monitoring_without_a_prior_state_or_seed_deployment(self):
        parameter_path, state_path = self.paths.parameters, self.paths.state / "latest.json"
        self.config["foundryLocations"]["foundryCreative"] = "westus3"
        transport = self.preprovision_transport(verify_regions=True)
        self.foundry_region_preflight.side_effect = self.verify_existing_foundry_locations
        self.assertFalse(state_path.exists())
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "_prepare_windows_bootstrap", return_value="LOCAL_ONLY_FIXTURE"), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()) as deploy, \
             mock.patch.object(lifecycle, "configure_app_insights_cap"):
            lifecycle.preprovision(self.config)
        deploy.assert_called_once_with(self.config,
                                       retained_policy_ids=[], preserve_collection=False, preserve_agent_content_export=False,
                                       app_insights_local_auth_disabled=False,
                                       diagnostic_setting_properties=mock.ANY)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["resourceGroupNames"], self.config["resourceGroupNames"])
        self.assertNotIn("LOCAL_ONLY_FIXTURE", state_path.read_text(encoding="utf-8"))
        parameters = json.loads(parameter_path.read_text(encoding="utf-8"))["parameters"]
        self.assertEqual(parameters["phase"]["value"], "core")
        self.assertEqual(parameters["managementAdminPassword"]["value"], "LOCAL_ONLY_FIXTURE")
        self.assertEqual(parameters["existingNetworkSecurityGroupNames"]["value"], [])
        self.assertEqual(parameters["existingRouteTableRoutes"]["value"],
                         {f"rt-{self.config['resourceStem']}-{suffix}": [] for suffix in ("agw", "apim", "management", "portal", "acme", "broker", "build")})
        self.assertEqual(transport.responses, [])

    def test_retry_with_disabled_deleted_zero_policies_reaches_core_parameters(self):
        self.config['monitoring']['auditImmutabilityMode'] = 'Disabled'
        policy = '/subscriptions/fixture/resourceGroups/fixture/providers/Microsoft.Storage/storageAccounts/fixture/blobServices/default/containers/audit/immutabilityPolicies/default'
        previous = {'immutabilityMode': 'Disabled', 'retentionInDays': 2557,
                    'immutabilityPolicyIds': [policy]}
        absent_policy = {'statusCode': 200, 'headers': {}, 'body': {'properties': {
            'state': 'Deleted', 'immutabilityPeriodSinceCreationInDays': 0}}}
        transport = self.preprovision_with_storage(previous, absent_policy)
        with mock.patch.object(lifecycle, 'local_preflight'), mock.patch.object(lifecycle, 'azure_preflight'), \
             mock.patch.object(lifecycle, 'register_providers'), mock.patch.object(lifecycle, 'ArmTransport', return_value=transport), \
             mock.patch.object(lifecycle, 'capacity_preflight'), \
             mock.patch.object(lifecycle, 'load_secret_inputs', return_value={}), \
             mock.patch.object(lifecycle, 'deploy_monitoring', return_value=self.outputs()) as deploy, \
             mock.patch.object(lifecycle, 'configure_app_insights_cap'), contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        deploy.assert_called_once_with(self.config,
                                       retained_policy_ids=[], preserve_collection=False, preserve_agent_content_export=False,
                                       app_insights_local_auth_disabled=False,
                                       diagnostic_setting_properties=mock.ANY)
        params = json.loads(self.paths.parameters.read_text(encoding="utf-8"))['parameters']
        self.assertEqual(params['phase']['value'], 'core')
        self.assertFalse(transport.mutations())
        self.assertFalse(transport.responses)

    def test_reapply_preserves_the_existing_foundry_content_export(self):
        ids = lifecycle.log_privacy_resource_ids(self.config)
        transport = self.preprovision_transport()
        previous_path = (f"/subscriptions/{self.config['subscriptionId']}/providers/Microsoft.Resources/"
                         f"deployments/{self.config['resourceStem']}-monitoring?api-version=2022-09-01")
        index = transport.expected_get_paths.index(previous_path)
        transport.responses[index] = {"statusCode": 200, "headers": {}, "body": {"properties": {"outputs": {
            "monitoring": {"value": {"workspaceId": ids["workspace"]}},
        }}}}
        paths = list(transport.expected_get_paths)
        paths.insert(index + 1, ids["export"] + "?api-version=2023-09-01")
        transport.expected_get_paths = paths
        transport.responses.insert(index + 1, {"statusCode": 200, "headers": {}, "body": {
            "id": ids["export"], "properties": {"enable": True, "destination": {"resourceId": ids["storage"]},
                "tableNames": [*lifecycle.EXPORT_TABLES, lifecycle.ARCHIVE["agentContentTable"]]},
        }})
        app_insights = next(i for i, path in enumerate(paths) if path.endswith(
            f"/Microsoft.Insights/components/appi-{self.config['resourceStem']}?api-version=2020-02-02"))
        transport.responses[app_insights] = {"statusCode": 200, "body": {
            "id": paths[app_insights].split("?", 1)[0], "properties": {"DisableLocalAuth": True},
            "tags": {"azd-product": self.config["productName"], "azd-env-name": self.config["environmentName"]},
        }}
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "register_providers"), mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight"), mock.patch.object(lifecycle, "lock_and_verify_policies"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "deploy_monitoring", return_value=self.outputs()) as deploy, \
             mock.patch.object(lifecycle, "configure_app_insights_cap"), contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        self.assertTrue(deploy.call_args.kwargs["preserve_collection"])
        self.assertTrue(deploy.call_args.kwargs["preserve_agent_content_export"])
        self.assertTrue(deploy.call_args.kwargs["app_insights_local_auth_disabled"])
        entries = json.loads(self.paths.parameters.read_text())["parameters"]
        self.assertTrue(entries["preserveAgentContentExport"]["value"])
        self.assertTrue(entries["appInsightsLocalAuthDisabled"]["value"])
        self.assertFalse(transport.responses)

    def test_existing_locked_audit_ids_reach_monitoring_without_disabling_new_protection(self):
        self.config['monitoring']['auditImmutabilityMode'] = 'Locked'
        policy = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/"
                  f"{self.config['resourceGroupNames']['monitor']}/providers/Microsoft.Storage/"
                  'storageAccounts/sttestegakumiplat/blobServices/default/containers/'
                  'insights-logs-gatewaylogs/immutabilityPolicies/default')
        previous = {'immutabilityMode': 'Locked', 'retentionInDays': 2557,
                    'immutabilityPolicyIds': [policy]}
        transport = self.preprovision_with_storage(previous, response_policy('Locked'))
        with mock.patch.object(lifecycle, 'local_preflight'), mock.patch.object(lifecycle, 'azure_preflight'), \
             mock.patch.object(lifecycle, 'register_providers'), mock.patch.object(lifecycle, 'ArmTransport', return_value=transport), \
             mock.patch.object(lifecycle, 'capacity_preflight'), \
             mock.patch.object(lifecycle, 'load_secret_inputs', return_value={}), \
             mock.patch.object(lifecycle, 'deploy_monitoring', return_value=self.outputs()) as deploy, \
             mock.patch.object(lifecycle, 'lock_and_verify_policies'), \
             mock.patch.object(lifecycle, 'configure_app_insights_cap'), contextlib.redirect_stdout(io.StringIO()):
            lifecycle.preprovision(self.config)
        deploy.assert_called_once_with(self.config,
                                       retained_policy_ids=[policy], preserve_collection=False, preserve_agent_content_export=False,
                                       app_insights_local_auth_disabled=False,
                                       diagnostic_setting_properties=mock.ANY)
        # 監視で保護を揃えた後のnative coreは、LockedへのPUTをしない。
        params = json.loads(self.paths.parameters.read_text(encoding="utf-8"))['parameters']
        self.assertFalse(params['manageAuditImmutabilityPolicies']['value'])
        self.assertEqual(params['retainedAuditImmutabilityPolicyIds']['value'], [])
        self.assertFalse(transport.responses)

    def test_locked_audit_protection_cannot_be_downgraded_even_with_other_missing_policies(self):
        self.config['monitoring']['auditImmutabilityMode'] = 'Disabled'
        policy = '/subscriptions/fixture/resourceGroups/fixture/providers/Microsoft.Storage/storageAccounts/fixture/blobServices/default/containers/audit/immutabilityPolicies/default'
        previous = {'immutabilityMode': 'Locked', 'retentionInDays': 2557,
                    'immutabilityPolicyIds': [policy, policy.replace('/audit/', '/new-category/')]}
        response = {'statusCode': 200, 'headers': {},
                    'body': {'properties': {'outputs': {'auditStorage': {'value': previous}}}}}
        transport = ScriptedTransport([{"statusCode": 404, "headers": {}, "body": None}] * 3 + [response, response_policy('Locked'),
                                      {'statusCode': 404, 'headers': {}, 'body': None}])
        with mock.patch.object(lifecycle, 'local_preflight'), mock.patch.object(lifecycle, 'azure_preflight'), \
             mock.patch.object(lifecycle, 'register_providers'), mock.patch.object(lifecycle, 'ArmTransport', return_value=transport), \
             mock.patch.object(lifecycle, 'capacity_preflight'), \
             mock.patch.object(lifecycle, 'load_secret_inputs', return_value={}), \
             mock.patch.object(lifecycle, 'deploy_monitoring') as deploy:
            with self.assertRaisesRegex(lifecycle.DeploymentError, 'cannot weaken'):
                lifecycle.preprovision(self.config)
        deploy.assert_not_called()
        self.assertFalse(transport.mutations())

    def test_failed_capacity_prevents_billable_preparation_after_free_provider_registration(self):
        transport = ScriptedTransport([{"statusCode": 404, "headers": {}, "body": {"error": {"code": "NotFound"}}}] * 4)
        with mock.patch.object(lifecycle, "local_preflight"), mock.patch.object(lifecycle, "azure_preflight"), \
             mock.patch.object(lifecycle, "load_secret_inputs", return_value={}), \
             mock.patch.object(lifecycle, "ArmTransport", return_value=transport), \
             mock.patch.object(lifecycle, "capacity_preflight", side_effect=lifecycle.DeploymentError("mock unavailable quota")), \
             mock.patch.object(lifecycle, "register_providers") as registration, mock.patch.object(lifecycle, "deploy_monitoring") as deploy:
            with self.assertRaisesRegex(lifecycle.DeploymentError, "unavailable quota"):
                lifecycle.preprovision(self.config)
        registration.assert_called_once_with(self.config)
        deploy.assert_not_called()
        self.assertFalse(transport.mutations())

    def test_capacity_404_receives_no_existing_allocation_credit(self):
        transport = ScriptedTransport([{"statusCode": 404, "headers": {}, "body": {"error": {"code": "NotFound"}}}] * 2)
        report = {"status": "verified", "issues": []}
        with mock.patch.object(lifecycle, "verify_capacity", return_value=report) as verify:
            self.assertEqual(lifecycle.capacity_preflight(self.config, transport), report)
        self.assertEqual(verify.call_args.kwargs["existing_resources"], {"vm": None})
        self.assertFalse(verify.call_args.kwargs["check_models"])
        self.assertFalse(transport.mutations())

    def test_sql_zone_denial_is_saved_with_quota_request_guidance(self):
        transport = ScriptedTransport([{"statusCode": 404, "body": {}}] * 2)
        report = {"status": "blocked", "issues": [{"target": "sqlZoneRedundancy", "code": "SQL_ZONE_REDUNDANCY_UNAVAILABLE"}]}
        with mock.patch.object(lifecycle, "verify_capacity", return_value=report):
            with self.assertRaisesRegex(lifecycle.DeploymentError, r"Request Zone Redundant Access \(Availability Zones\)"):
                lifecycle.capacity_preflight(self.config, transport)
        self.assertEqual(json.loads((self.paths.state / "capacity.json").read_text()), report)
        self.assertFalse(transport.mutations())

    def test_existing_broker_sql_mode_is_read_only_and_requires_verified_ownership(self):
        stem = self.config["resourceStem"]
        database_name = f"sqldb-{stem}-credentials"
        resource_id = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/"
                       f"{self.config['resourceGroupNames']['svc']}/providers/Microsoft.Sql/servers/sql-{stem}/"
                       f"databases/{database_name}")
        database = {"id": resource_id, "name": database_name, "type": "Microsoft.Sql/servers/databases",
                    "location": self.config["location"], "tags": {
                        "azd-product": self.config["productName"], "azd-env-name": self.config["environmentName"],
                    }, "properties": {"status": "Online", "zoneRedundant": False}}
        for mode in (False, True):
            database["properties"]["zoneRedundant"] = mode
            transport = ScriptedTransport([{"statusCode": 200, "body": database}])
            self.assertIs(lifecycle._existing_broker_sql_zone_mode(self.config, transport), mode)
            self.assertFalse(transport.mutations())
        for override in ({"tags": {}}, {"properties": {"status": "Online"}}):
            transport = ScriptedTransport([{"statusCode": 200, "body": {**database, **override}}])
            with self.assertRaisesRegex(lifecycle.DeploymentError, "could not be verified"):
                lifecycle._existing_broker_sql_zone_mode(self.config, transport)
            self.assertFalse(transport.mutations())
        transport = ScriptedTransport([{"statusCode": 404, "body": {}}])
        self.assertIsNone(lifecycle._existing_broker_sql_zone_mode(self.config, transport))
        self.assertFalse(transport.mutations())

    def test_early_local_preflight_failure_also_clears_existing_secret_file(self):
        path = self.paths.parameters
        lifecycle.protected_json(path, {"fixture": "SECRET_FIXTURE"})
        with mock.patch.object(lifecycle, "local_preflight", side_effect=lifecycle.DeploymentError("mock missing tool")):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "mock missing tool"):
                lifecycle.preprovision(self.config)
        self.assertFalse(path.exists())

    def test_deploy_phase_file_is_removed_after_command_failure(self):
        with mock.patch.object(lifecycle, "ROOT", self.root), mock.patch.object(lifecycle, "run", side_effect=lifecycle.DeploymentError("mock deployment failure")):
            with self.assertRaisesRegex(lifecycle.DeploymentError, "mock deployment failure"):
                lifecycle.deploy_monitoring(self.config, preserve_collection=False)
        self.assertFalse((self.root / ".local/test/state/monitoring.parameters.json").exists())

    def test_pre_stage_has_native_azd_ownership_tags_and_waits_for_success(self):
        transport = ScriptedTransport([
            {"statusCode": 201, "body": {}, "headers": {}},
            {"statusCode": 200, "headers": {}, "body": {"properties": {
                "provisioningState": "Succeeded", "outputs": {"resourceGroups": {"value": self.config["resourceGroupNames"]}}
            }}},
        ])
        with mock.patch.object(lifecycle, "ArmTransport", return_value=transport), mock.patch.object(lifecycle, "run", return_value={"resources": []}):
            outputs = lifecycle.deploy_monitoring(self.config, preserve_collection=False)
        request = transport.calls[0]
        self.assertEqual(request["method"], "PUT")
        self.assertEqual(request["body"]["tags"], {"azd-env-name": "test", "azd-project-name": "egakumi", "azd-layer-name": ""})
        self.assertEqual(request["body"]["properties"]["parameters"]["phase"]["value"], "monitoring")
        self.assertEqual(request["body"]["properties"]["parameters"]["existingNetworkSecurityGroupNames"]["value"], [])
        self.assertEqual(request["body"]["properties"]["parameters"]["existingRouteTableRoutes"]["value"], {})
        self.assertEqual(outputs["resourceGroups"], self.config["resourceGroupNames"])
        self.backend_tls_gate.assert_not_called()
        self.prepare_nsg.assert_not_called()
        self.complete_nsg.assert_not_called()

    def test_new_build_and_https_reup_check_backend_before_staging_and_core_inputs(self):
        notification_check = self.enterContext(mock.patch("deployment.helpers.notification_preflight.verify"))
        for existing in (False, True):
            events = []
            if existing:
                lifecycle._save_deployment_state(self.config, self.outputs())
            else:
                (self.paths.state / 'latest.json').unlink(missing_ok=True)
            transport = self.preprovision_transport()
            topology = {'newGateway': False, 'protocol': 'Https', 'port': 443, 'portalProbe': '/api/health'} if existing else {'newGateway': True}
            self.backend_tls_gate.side_effect = lambda *a, **kw: events.append('backend-tls') or topology
            self.prepare_nsg.side_effect = lambda *a, **k: events.append('nsg-stage') or {'azureWrites': 0}
            original_write = lifecycle.write_arm_parameters
            def write_core(*args):
                events.append('core-inputs')
                return original_write(*args)
            with self.subTest(existing=existing), \
                 mock.patch.object(lifecycle, 'local_preflight'), \
                 mock.patch.object(lifecycle, 'azure_preflight', side_effect=lambda *a: events.append('authentication')), \
                 mock.patch.object(lifecycle, 'register_providers', side_effect=lambda *a: events.append('providers')), \
                 mock.patch.object(lifecycle, 'ArmTransport', return_value=transport), \
                 mock.patch.object(lifecycle, 'capacity_preflight'), \
                 mock.patch.object(lifecycle, 'load_secret_inputs', side_effect=lambda *a: events.append('secret-inputs') or {}), \
                 mock.patch.object(lifecycle, 'deploy_monitoring', side_effect=lambda *a, **k: events.append('monitoring') or self.outputs()), \
                 mock.patch.object(lifecycle, 'lock_and_verify_policies'), \
                 mock.patch.object(lifecycle, 'configure_app_insights_cap'), \
                 mock.patch.object(lifecycle, 'write_arm_parameters', side_effect=write_core), \
                 contextlib.redirect_stdout(io.StringIO()):
                lifecycle.preprovision(self.config)
            self.assertEqual(events, ['authentication', 'providers', 'backend-tls', 'secret-inputs',
                                      'monitoring', 'backend-tls', 'nsg-stage', 'core-inputs'])
            self.assertEqual(json.loads(self.paths.parameters.read_text(encoding="utf-8"))['parameters']['phase']['value'], 'core')
            self.assertFalse(transport.mutations())
            self.assertEqual(transport.responses, [])
            self.assertEqual(notification_check.call_count, int(existing))

    def test_backend_tls_drift_stops_preprovision_without_changing_core_state(self):
        self.enterContext(mock.patch("deployment.helpers.notification_preflight.verify"))
        lifecycle.protected_json(self.paths.parameters, {'parameters': 'PRIVATE_INPUT_FIXTURE'})
        prior = lifecycle._save_deployment_state(self.config, self.outputs())
        self.backend_tls_gate.side_effect = ValueError('Backend TLS verification failed')
        with mock.patch.object(lifecycle, 'local_preflight'), mock.patch.object(lifecycle, 'azure_preflight'), \
             mock.patch.object(lifecycle, 'register_providers'), mock.patch.object(lifecycle, 'ArmTransport'), \
             mock.patch.object(lifecycle, 'load_secret_inputs') as secrets, \
             mock.patch.object(lifecycle, 'prepare_ingress_secrets') as ingress, \
             mock.patch.object(lifecycle, 'deploy_monitoring') as deploy:
            with self.assertRaisesRegex(ValueError, 'Backend TLS verification failed'):
                lifecycle.preprovision(self.config)
        for boundary in (secrets, ingress, deploy, self.prepare_nsg):
            boundary.assert_not_called()
        self.assertFalse(self.paths.parameters.exists())
        self.assertEqual(json.loads((self.paths.state / 'latest.json').read_text(encoding="utf-8")), prior)

    def test_native_core_failed_completion_keeps_outputs_and_cleans_secret_input(self):
        outputs = self.outputs()
        response = self.core_completion_response(outputs)
        self.complete_nsg.side_effect = lifecycle.FixedNsgError('NSG tuple readback failed')
        with mock.patch.object(lifecycle, 'run', side_effect=[{'CORE_DEPLOYMENT_NAME': 'owned-core'}, response]), \
             mock.patch.object(lifecycle, 'ArmTransport'), \
             mock.patch.object(lifecycle, 'verify_apim_endpoint') as ingress:
            with self.assertRaisesRegex(lifecycle.DeploymentError, 'tuple readback failed'):
                lifecycle.postprovision(self.config)
        ingress.assert_not_called()
        self.public_dns.assert_not_called()
        prepared = json.loads((self.paths.state / 'latest.json').read_text(encoding="utf-8"))['outputs']
        self.assertFalse(prepared['ingressSecrets']['enabled'])
        self.assertEqual(prepared['resourceGroups'], outputs['resourceGroups'])
        self.assertFalse(self.paths.parameters.exists())

    def test_protected_snapshot_syncs_file_before_replacement_and_directory_after(self):
        events, path = [], self.paths.state / 'durable-snapshot.json'
        original_sync, original_replace = lifecycle.os.fsync, lifecycle.os.replace
        def sync(descriptor):
            events.append('sync')
            return original_sync(descriptor)
        def replace(*args):
            events.append('replace')
            return original_replace(*args)
        with mock.patch.object(lifecycle.os, 'fsync', side_effect=sync), \
             mock.patch.object(lifecycle.os, 'replace', side_effect=replace):
            lifecycle.protected_json(path, {'value': 'durable-fixture'})
        self.assertEqual(events, ['sync', 'replace'] if os.name == 'nt' else ['sync', 'replace', 'sync'])

    def test_apim_discovery_retains_protocol_settings_and_excludes_certificate_material(self):
        name = self.outputs()['names']['apim']
        scope = (f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/"
                 f"{self.config['resourceGroupNames']['svc']}/providers/Microsoft.ApiManagement/service/{name}")
        domain = {'type': 'Proxy', 'hostName': name + '.azure-api.net', 'certificateSource': 'BuiltIn',
                  'encodedCertificate': None, 'certificatePassword': None}
        settings = {'Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2': 'true',
                    'Microsoft.WindowsAzure.ApiManagement.Gateway.Security.Backend.Protocols.Tls11': 'false'}
        body = {'id': scope, 'name': name, 'type': 'Microsoft.ApiManagement/service', 'location': self.config['location'],
                'tags': {'azd-product': self.config['productName'], 'azd-env-name': self.config['environmentName']},
                'properties': {'provisioningState': 'Succeeded', 'hostnameConfigurations': [domain], 'customProperties': settings}}
        transport = ScriptedTransport([{'statusCode': 200, 'body': {'value': [{'name': name}]}},
                                       {'statusCode': 200, 'body': body}])
        retained = {}
        domains = lifecycle.discover_existing_apim_hostnames(self.config, transport, custom_properties_out=retained)
        self.assertEqual(retained, {name: settings})
        self.assertEqual(domains, {name: [{k: v for k, v in domain.items() if v is not None}]})
        self.assertFalse(transport.mutations())

    def test_command_failure_suppresses_private_stdout_and_stderr(self):
        result = mock.Mock(returncode=1, stdout="PRIVATE_STDOUT_FIXTURE", stderr="PRIVATE_STDERR_FIXTURE")
        with mock.patch.object(lifecycle.subprocess, "run", return_value=result):
            with self.assertRaises(lifecycle.DeploymentError) as error:
                self.real_run(["az", "mock-command"])
        self.assertNotIn("PRIVATE_STDOUT_FIXTURE", str(error.exception))
        self.assertNotIn("PRIVATE_STDERR_FIXTURE", str(error.exception))

    def test_predown_retains_environment_scoped_model_deletion_receipt(self):
        state_path = self.paths.state / "latest.json"
        lifecycle.protected_json(state_path, lifecycle.state_from_outputs(self.config, self.outputs()))
        result = {"phase": "predown", "status": "ready-for-azd-down", "modelDeployments": {
            "modelDeletionVerified": True, "quotaReleaseVerified": False, "quotaStatus": "not-read", "deployments": []}}
        with mock.patch.object(lifecycle, "ROOT", self.root), \
             mock.patch.object(lifecycle, "load_configuration", return_value=self.config), \
             mock.patch.object(lifecycle, "ArmTransport"), mock.patch.object(cleanup, "pre_down", return_value=result), \
             mock.patch("builtins.print"):
            self.assertEqual(lifecycle.main(["predown", "--config", str(self.paths.params)]), 0)
        receipt = json.loads((self.root / ".local/test/state/cleanup-predown.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["resourceStem"], self.config["resourceStem"])
        self.assertEqual(receipt["result"], result)
        self.assertIn("observedAtUtc", receipt)
        generated = json.loads(self.paths.parameters.read_text(encoding="utf-8"))["parameters"]
        self.assertNotIn("dnsPluginArgumentsJson", generated)
        self.assertEqual(generated["l7IngressSecret"]["value"], "")
        self.arm_environment.assert_called_once_with([
            "azd", "env", "set", "EGAKUMI_ARM_PARAMETERS_FILE",
            ".local/test/generated/main.parameters.json", "--environment", "test"])


if __name__ == "__main__":
    unittest.main()
