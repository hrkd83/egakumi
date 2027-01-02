"""WAF保守入口が既存の限定reconcilerと所有境界を保持する。"""
import unittest
from unittest import mock

from operations import waf
from catalog.standard_apis import API_DEFINITION_DIRECTORY, load_api_definitions
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS
from deployment.helpers.waf_body import DISABLED_GATEWAY_PROFILES, raw_body_policy
from deployment.helpers.waf_names import policy_id
from tests.waf.test_gateway_callback_waf import GATEWAY_ID, gateway, policy, api_mapping
from tests.waf.test_gateway_speech_waf import configuration, PATHS, ready_policy
from tests.waf.test_waf_policy import ArmMemory


class OperationsWafTests(unittest.TestCase):
    def test_gateway_plan_keeps_responses_even_without_deployed_models(self):
        locations = dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "japaneast")
        config = {"apiDefinitions": [], "services": {"modelDeployments": []}, "foundryLocations": locations}
        context = mock.Mock(config=config, state={"foundryModels": [], "skippedFoundryModels": [],
                                                "serviceLocations": locations})
        with mock.patch.object(waf, "read_foundry_receipt", return_value=None), \
             mock.patch.object(waf.waf_policy, "reconcile", return_value={"status": "planned", "profiles": []}) as reconcile:
            waf.run(context, scope="gateway")
        paths = waf.waf_policy.published_paths(reconcile.call_args.args[0])
        self.assertIn("/tools/pii/v1/redact", paths)
        # 標準の Responses は配備モデルの絞り込みに左右されない。
        self.assertIn("/models/openai/v1/responses", paths)
        self.assertNotIn("/models/openai/v1/chat/completions", paths)
        self.assertNotIn("infrastructureApiDefinitions", config)

    def test_speech_is_planned_only_for_standard_gateway_maintenance(self):
        context = mock.Mock(config=configuration())
        for scope, manifest, expected in (("gateway", None, True), ("all", None, True),
                                           ("portal", None, False), ("gateway", waf.waf_policy.MANIFEST, False)):
            with self.subTest(scope=scope, manifest=manifest):
                plan = waf.run(context, scope=scope, manifest=manifest)
                speech = [item for item in plan["profiles"] if item["name"] == "g-speech"]
                self.assertEqual(speech, [{"name": "g-speech", "scope": "gateway", "paths": PATHS,
                                           "requestBodyCheck": False, "exclusions": []}] if expected else [])
        context.transport.request.assert_not_called()

    def test_gateway_maintenance_updates_only_eight_policies_on_matching_routes(self):
        config = configuration()
        config["apiDefinitions"] = load_api_definitions(API_DEFINITION_DIRECTORY)
        source = gateway(path_based=True)
        api_mapping(source)["pathRules"] = []
        transport = ArmMemory(source)
        context = mock.Mock(config=config, state={}, transport=transport)
        waf.run(context, scope="gateway", execute=True)
        targets = {policy_id(config, name) for name in DISABLED_GATEWAY_PROFILES}
        for target in targets:
            transport.resources[target]["properties"]["policySettings"]["requestBodyCheck"] = True
        transport.resources[policy_id(config, "g-speech")] = ready_policy(raw_body_policy(policy()))
        transport.calls.clear()
        result = waf.run(context, scope="gateway", execute=True)
        self.assertEqual(result["status"], "reconciled")
        self.assertEqual((result["azureWrites"], result["policyUpdates"], result["gatewayUpdated"]), (8, 8, False))
        self.assertEqual({key for method, key, *_ in transport.calls if method == "PUT"}, targets)
        self.assertNotIn(GATEWAY_ID, targets)
        for target in targets:
            settings = transport.resources[target]["properties"]["policySettings"]
            self.assertEqual(settings["mode"], "Prevention")
            self.assertIs(settings["requestBodyCheck"], False)
        transport.calls.clear()
        self.assertEqual(waf.run(context, scope="gateway", execute=True)["azureWrites"], 0)
        self.assertTrue(all(call[0] == "GET" for call in transport.calls))

    def test_skipped_gateway_does_not_touch_speech(self):
        for reason in ("external-policy-skipped", "waf-not-enabled-skipped"):
            context = mock.Mock(config=configuration(), state={})
            with self.subTest(reason=reason), mock.patch.object(waf.waf_policy, "reconcile",
                    return_value={"status": reason, "azureWrites": 0}), \
                    mock.patch.object(waf, "configure_gateway_speech_waf") as speech:
                self.assertEqual(waf.run(context, scope="gateway", execute=True)["status"], reason)
                speech.assert_not_called()

    def test_audit_backend_drift_stops_before_any_update(self):
        config = {**configuration(), "network": {"subnetPrefixes": {"relay": "192.0.2.0/24"}}}
        context = mock.Mock(config=config, state={})
        with self.assertRaisesRegex(ValueError, "audit backend"):
            waf.run(context, scope="gateway", execute=True)
        context.transport.request.assert_not_called()

    def test_plan_has_no_arm_identity_check_or_mutations(self):
        context = mock.Mock(config={})
        with mock.patch.object(waf.waf_policy, "load_manifest", return_value={}), \
                mock.patch.object(waf.waf_policy, "reconcile", return_value={"status": "planned"}) as reconcile:
            waf.run(context, scope="portal")
        context.verify_resource.assert_not_called()
        self.assertIsNone(reconcile.call_args.args[1])
        self.assertFalse(reconcile.call_args.kwargs["execute"])
        self.assertEqual(reconcile.call_args.kwargs["scopes"], ("portal",))

    def test_execute_verifies_gateway_before_delegation_and_retains_result(self):
        context = mock.Mock(config={})
        result = {"status": "reconciled", "azureWrites": 0}
        with mock.patch.object(waf.waf_policy, "load_manifest", return_value={}), \
                mock.patch.object(waf.waf_policy, "gateway_id", return_value="owned-id"), \
                mock.patch.object(waf.waf_policy, "reconcile", return_value=result) as reconcile:
            self.assertEqual(waf.run(context, execute=True), result)
        context.verify_resource.assert_called_once_with("owned-id", "2024-05-01", "Microsoft.Network/applicationGateways")
        self.assertIs(reconcile.call_args.args[1], context.transport)
        # 既存reconcilerは長時間の反映待ちでprint互換のflushを渡す。
        reconcile.call_args.kwargs["progress"]("waiting", flush=True)
        context.record.assert_called_once_with("waf", {"execute": True, "result": result})

    def test_wrong_owner_stops_before_any_policy_update(self):
        context = mock.Mock(config={})
        context.verify_resource.side_effect = waf.OperationError("wrong owner")
        with mock.patch.object(waf.waf_policy, "load_manifest", return_value={}), \
                mock.patch.object(waf.waf_policy, "gateway_id", return_value="owned-id"), \
                mock.patch.object(waf.waf_policy, "reconcile") as reconcile:
            with self.assertRaises(waf.OperationError):
                waf.run(context, execute=True)
        reconcile.assert_not_called()


if __name__ == "__main__":
    unittest.main()
