"""モデル・監視の通常保守を、合成ARM応答と保護記録で検証する。"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import io
import json
import sys
import unittest
from unittest.mock import patch

from operations import model, monitoring
from operations.common import OperationError
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS, foundry_account_ids
from deployment.helpers.log_privacy import foundry_audit_collectors


class Clock:
    """待機時間を実sleepせず再現する。"""

    def __init__(self):
        """合成時刻と待機履歴を作る。"""
        self.value, self.sleeps = 0, []

    def now(self):
        """単調増加時刻を返す。"""
        return self.value

    def sleep(self, seconds):
        """指定秒数を合成時刻へ加える。"""
        self.sleeps.append(seconds)
        self.value += seconds


class Context:
    """資源一件の読取・変更・記録だけを再現し、実Azureには接続しない。"""

    def __init__(self):
        """独立した架空環境と、一配備・通知先・監視規則を用意する。"""
        subscription = "11111111-1111-1111-1111-111111111111"
        self.config = {"subscriptionId": subscription, "resourceStem": "sandbox-fixture", "location": "japaneast",
                       "productName": "fixture", "environmentName": "sandbox",
                       "documentIntelligenceLocation": "japaneast",
                       "foundryLocations": dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "japaneast"),
                       "resourceGroupNames": {k: "rg-fixture-" + k for k in ("svc", "monitor", "nw")},
                       "services": {"modelDeployments": [{"name": "fixture-model", "modelName": "fixture-base",
                           "modelFormat": "OpenAI", "modelVersion": "1", "skuName": "GlobalStandard",
                           "capacity": 2, "versionUpgradeOption": "NoAutoUpgrade"}]},
                       "monitoring": {"operatorEmailAddresses": ["new@example.com"]}}
        self.foundry = self.scope("svc") + "/providers/Microsoft.CognitiveServices/accounts/aif-sandbox-fixture-language"
        self.apim = self.scope("svc") + "/providers/Microsoft.ApiManagement/service/apim-sandbox-fixture-abc123"
        self.deployment = self.foundry + "/deployments/fixture-model"
        self.group = self.scope("monitor") + "/providers/Microsoft.Insights/actionGroups/ag-sandbox-fixture-ops"
        self.log = self.scope("monitor") + "/providers/Microsoft.Insights/scheduledQueryRules/la-sandbox-fixture-appi-ingestion-high"
        self.metric = self.scope("monitor") + "/providers/Microsoft.Insights/metricAlerts/ma-sandbox-fixture-apim-capacity-high"
        self.state = {"serviceLocations": self.config["foundryLocations"].copy(),
                      "storage": {key: {"id": self.scope("monitor") + "/providers/Microsoft.Storage/storageAccounts/" + name}
                                   for key, name in (("collectPlatform", "fixtureplatform"),
                                                     ("collectDocumentIntelligence", "fixturedocintelligence"))}}
        monitor_tags = {"azd-product": "fixture", "azd-env-name": "sandbox", "module": "monitor",
                        "deployment": "bicep", "keep": "value"}
        self.resources = {
            self.foundry: {"id": self.foundry, "type": "Microsoft.CognitiveServices/accounts", "location": "japaneast",
                           "properties": {"provisioningState": "Succeeded"}},
            self.deployment: {"id": self.deployment, "type": model.TYPE, "etag": '"first"',
                "sku": {"name": "GlobalStandard", "capacity": 1}, "tags": {"keep": "value"},
                "properties": {"model": {"format": "OpenAI", "name": "fixture-base", "version": "1", "publisher": "OpenAI"},
                    "versionUpgradeOption": "NoAutoUpgrade", "raiPolicyName": "preserved-rai",
                    "spilloverDeploymentName": "preserved-spillover", "currentCapacity": 1,
                    "dynamicThrottlingEnabled": False, "provisioningState": "Succeeded"}},
            self.group: {"id": self.group, "type": "Microsoft.Insights/actionGroups", "location": "global", "tags": monitor_tags.copy(),
                "properties": {"enabled": True, "groupShortName": "ops", "emailReceivers": [
                    {"name": "operator-0", "emailAddress": "old@example.com", "useCommonAlertSchema": True, "status": "Enabled"}],
                    "webhookReceivers": [{"name": "existing", "serviceUri": "https://notify.example.com/hook?sig=dummy"}]}},
        }
        for target, kind, scope in ((self.log, "scheduledQueryRules", monitoring._expected_scope(self, "appi-ingestion-high")),
                                    (self.metric, "metricAlerts", self.apim)):
            self.resources[target] = {"id": target, "type": "Microsoft.Insights/" + kind,
                "location": "japaneast", "tags": monitor_tags.copy(), "etag": '"first"',
                "properties": {"scopes": [scope], "enabled": True, "severity": 3, "evaluationFrequency": "PT5M",
                    "criteria": {"allOf": [{"threshold": 80, "operator": "GreaterThan",
                        **({"query": "AppRequests | summarize IngestedGB = sum(_BilledSize)",
                            "metricMeasureColumn": "IngestedGB", "timeAggregation": "Maximum"}
                           if kind == "scheduledQueryRules"
                           else {"name": "apim-capacity-high", "criterionType": "StaticThresholdCriterion",
                                 "timeAggregation": "Average", "metricName": "Capacity"})}]},
                    "actions": {"actionGroups": [self.group]} if kind == "scheduledQueryRules" else [{"actionGroupId": self.group}]}}
        self.resources[self.log].update(kind="LogAlert", identity={"type": "SystemAssigned", "principalId": "fake"})
        self.resources[self.log]["properties"]["displayName"] = "appi-ingestion-high"
        self.calls, self.records, self.reads = [], [], {}
        self.get_hook = self.write_hook = None
        self.headers = None
        self.http_status = 202
        self.lock_count = 0
        self.readback_sequence = []
        self.mutation_headers = {}
        self.workspace = None

    def scope(self, layer):
        """架空環境の所有RGを返す。"""
        return f"/subscriptions/{self.config['subscriptionId']}/resourceGroups/{self.config['resourceGroupNames'][layer]}"

    def service_id(self, key):
        """記録済みサービスだけを返す。"""
        return {"foundryLanguage": self.foundry, "apim": self.apim}[key]

    def verify_resource(self, target, api, expected_type=None):
        """共通層の所有照合済み本文を再現する。"""
        value = copy.deepcopy(self.resources[target])
        if value["type"].casefold() != expected_type.casefold():
            raise OperationError("Synthetic ownership check failed")
        return value

    def request(self, method, target, api, body=None, headers=None):
        """照会と単一変更を記録し、日時ヘッダーだけは毎回変化させる。"""
        self.calls.append((method, target, api, copy.deepcopy(body), headers))
        if method == "GET":
            self.reads[target] = self.reads.get(target, 0) + 1
            if self.get_hook:
                self.get_hook(self, target, self.reads[target])
            if self.mutations() and self.readback_sequence:
                return copy.deepcopy(self.readback_sequence.pop(0))
            value = copy.deepcopy(self.resources.get(target))
            metadata = {"Date": str(len(self.calls)), "x-ms-request-id": str(len(self.calls))}
            if value and "etag" in value:
                metadata["ETag"] = value["etag"]
            metadata.update(self.headers or {})
            return {"statusCode": 200 if value else 404, "body": value, "headers": metadata}
        if self.http_status not in (200, 201, 202):
            return {"statusCode": self.http_status, "body": {"error": "PRIVATE_SENTINEL"}}
        old = self.resources.get(target, {})
        if method == "PATCH":
            value = copy.deepcopy(old)
            for key, content in body.items():
                if key == "properties":
                    value["properties"].update(copy.deepcopy(content))
                else:
                    value[key] = copy.deepcopy(content)
        else:
            value = {"id": target, "type": old.get("type", model.TYPE), **copy.deepcopy(body)}
        if target == self.group:
            for channel, receivers in value["properties"].items():
                if not channel.endswith("Receivers") or not isinstance(receivers, list):
                    continue
                for item in receivers:
                    if isinstance(item, dict):
                        key = "emailAddress" if channel == "emailReceivers" else "name"
                        previous = next((r for r in old["properties"].get(channel, []) if r.get(key) == item.get(key)), {})
                        if "status" in previous:
                            item["status"] = previous["status"]
        if target == self.deployment:
            value["properties"]["provisioningState"] = "Succeeded"
            value["properties"]["currentCapacity"] = value["sku"]["capacity"]
            value["properties"]["dynamicThrottlingEnabled"] = old.get("properties", {}).get("dynamicThrottlingEnabled", False)
            value.setdefault("tags", {})
            value["properties"].setdefault("raiPolicyName", "Microsoft.Default")
        self.resources[target] = value
        if self.write_hook:
            self.write_hook(self, target)
        return {"statusCode": self.http_status, "body": None, "headers": self.mutation_headers}

    def record(self, kind, payload):
        """秘密を含まない計画と結果の保護保存を再現する。"""
        self.records.append((kind, copy.deepcopy(payload)))

    @contextmanager
    def locked(self):
        """execute入口が環境単位の共通ロックを取得したことを記録する。"""
        self.lock_count += 1
        yield

    def mutations(self):
        """変更要求だけを数える。"""
        return [call for call in self.calls if call[0] != "GET"]


class ModelTests(unittest.TestCase):
    """モデルの意図・既存保護・部分変更・有限失敗を検証する。"""

    def setUp(self):
        """試験ごとに独立した架空資源を用意する。"""
        self.context = Context()
        self.enterContext(patch.object(model, "read_foundry_receipt", return_value=None))

    def test_plan_is_read_only_and_reports_current_and_expected_capacity(self):
        """既定計画は現在値と差分を記録し、変更要求を送らない。"""
        result = model.operate(self.context, "fixture-model", "update")
        self.assertEqual(result["before"]["sku"]["capacity"], 1)
        self.assertEqual(result["expected"]["sku"]["capacity"], 2)
        self.assertFalse(self.context.mutations())

    def test_standard_model_uses_the_previously_selected_sku(self):
        candidate = self.context.config["services"]["modelDeployments"][0]
        candidate.pop("skuName")
        selected_version = candidate.pop("modelVersion")
        with self.assertRaisesRegex(OperationError, "inventory is missing"):
            model.operate(self.context, "fixture-model", "update")
        selected = {**candidate, "modelVersion": selected_version, "skuName": "DataZoneStandard", "quotaUsageName": "Fixture.Usage"}
        self.context.state["foundryModels"] = [selected]
        self.context.resources[self.context.deployment]["sku"]["name"] = selected["skuName"]
        result = model.operate(self.context, "fixture-model", "update")
        self.assertEqual(result["expected"]["sku"]["name"], selected["skuName"])
        self.assertEqual(result["expected"]["model"]["version"], selected_version)
        self.assertFalse(self.context.mutations())

    def test_standard_model_uses_the_separate_foundry_receipt_when_present(self):
        context = self.context
        context.config.update(tenantId="22222222-2222-2222-2222-222222222222", capacityProfile="dev")
        candidate = context.config["services"]["modelDeployments"][0]
        selected = {**candidate, "quotaUsageName": "Fixture.Usage"}
        candidate.pop("skuName")
        candidate.pop("modelVersion")
        accounts = foundry_account_ids(context.config)
        identity = {key: context.config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile")}
        context.state.update(**identity, serviceResourceIds=accounts,
                             foundryModels=[{**selected, "skuName": "DataZoneStandard"}])
        receipt = {**identity, "status": "deployed", "foundryLocations": context.config["foundryLocations"].copy(), "serviceResourceIds": accounts,
                   "foundryModels": [selected], "skippedFoundryModels": []}
        with patch.object(model, "read_foundry_receipt", return_value=receipt) as read_receipt:
            result = model.operate(context, "fixture-model", "update")
        read_receipt.assert_called_once_with(context.workspace)
        self.assertEqual(result["expected"]["sku"], {"name": "GlobalStandard", "capacity": 1})
        self.assertFalse(context.mutations())

    def test_explicit_ga_version_recovers_an_existing_model_omitted_from_publication(self):
        context = self.context
        context.config.update(tenantId="22222222-2222-2222-2222-222222222222", capacityProfile="dev")
        candidate = context.config["services"]["modelDeployments"][0]
        candidate.pop("skuName")
        candidate.pop("modelVersion")
        accounts = foundry_account_ids(context.config)
        identity = {key: context.config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile")}
        context.state.update(**identity, serviceResourceIds=accounts)
        receipt = {**identity, "status": "deployed", "foundryLocations": context.config["foundryLocations"].copy(), "serviceResourceIds": accounts,
                   "foundryModels": [], "skippedFoundryModels": [{"name": "fixture-model", "reason": "no-ga-version"}]}
        offer = {"kind": "AIServices", "skuName": "S0", "model": {
            "format": "OpenAI", "name": "fixture-base", "version": "2", "lifecycleStatus": "GenerallyAvailable",
            "skus": [{"name": "GlobalStandard"}],
        }}
        with patch.object(model, "read_foundry_receipt", return_value=receipt), patch.object(
                context, "run_cli", return_value=json.dumps([offer]), create=True):
            with self.assertRaisesRegex(OperationError, "no verified Foundry SKU"):
                model.operate(context, "fixture-model", "update")
            result = model.operate(context, "fixture-model", "update", model_version="2",
                                   allow_version_change=True, execute=True)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(result["after"]["sku"], {"name": "GlobalStandard", "capacity": 1})
        self.assertEqual(result["after"]["model"]["version"], "2")

    def test_explicit_version_change_requires_a_ga_offer_on_the_recorded_sku(self):
        context = self.context
        context.config["capacityProfile"] = "dev"
        candidate = context.config["services"]["modelDeployments"][0]
        recorded = {**candidate, "quotaUsageName": "Fixture.Usage"}
        candidate.pop("skuName")
        candidate.pop("modelVersion")
        context.state["foundryModels"] = [recorded]
        record = {"kind": "AIServices", "skuName": "S0", "model": {
            "format": "OpenAI", "name": "fixture-base", "version": "2", "lifecycleStatus": "Preview",
            "skus": [{"name": "GlobalStandard"}],
        }}
        with patch.object(context, "run_cli", return_value=json.dumps([record]), create=True) as catalog:
            with self.assertRaisesRegex(OperationError, "verified as GA"):
                model.operate(context, "fixture-model", "update", model_version="2", allow_version_change=True, execute=True)
            self.assertFalse(context.mutations())
            record["model"]["lifecycleStatus"] = "GenerallyAvailable"
            catalog.return_value = json.dumps([record])
            result = model.operate(context, "fixture-model", "update", model_version="2", allow_version_change=True, execute=True)
        self.assertEqual(result["after"]["model"]["version"], "2")
        self.assertEqual(result["after"]["sku"], {"name": "GlobalStandard", "capacity": 1})
        unchanged = model.operate(context, "fixture-model", "update", execute=True)
        self.assertEqual(unchanged["expected"]["model"]["version"], "2")
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertEqual(len(context.mutations()), 1)

    def test_plan_reads_the_configured_audio_account_instead_of_the_primary(self):
        self.context.config["services"]["modelDeployments"][0]["foundry"] = "foundryAudio"
        account = self.context.foundry.removesuffix("-language") + "-audio"
        target = account + "/deployments/fixture-model"
        self.context.resources[account] = {**self.context.resources[self.context.foundry], "id": account}
        self.context.resources[target] = {**self.context.resources[self.context.deployment], "id": target}
        with patch.object(self.context, "service_id", return_value=account) as service_id:
            result = model.operate(self.context, "fixture-model", "update")
        service_id.assert_called_once_with("foundryAudio")
        self.assertEqual(result["resourceId"], target)
        self.assertEqual(set(self.context.reads), {target})

    def test_capacity_patch_ignores_date_headers_and_preserves_other_settings(self):
        """毎回違うHTTP管理ヘッダーで停止せず、SKU容量だけPATCHする。"""
        result = model.operate(self.context, "fixture-model", "update", execute=True)
        write = self.context.mutations()[0]
        self.assertEqual(write[0], "PATCH")
        self.assertEqual(write[3], {"sku": {"name": "GlobalStandard", "capacity": 2}})
        self.assertEqual(write[4], {"If-Match": '"first"'})
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.context.resources[self.context.deployment]["properties"]["raiPolicyName"], "preserved-rai")

    def test_standard_profiles_preserve_portal_allocation_during_model_updates(self):
        """通常の更新と明示した版変更の両方で、ポータルの割当を保持する。"""
        for profile in ("prod", "stg", "dev"):
            with self.subTest(profile=profile):
                context = Context()
                context.config["capacityProfile"] = profile
                context.config["services"]["modelDeployments"][0]["capacity"] = 1
                context.resources[context.deployment]["sku"]["capacity"] = 7

                result = model.operate(context, "fixture-model", "update", execute=True)
                self.assertEqual(result["status"], "unchanged")
                self.assertEqual(result["expected"]["sku"]["capacity"], 7)
                self.assertFalse(context.mutations())

                context.config["services"]["modelDeployments"][0]["modelVersion"] = "2"
                result = model.operate(context, "fixture-model", "update", allow_version_change=True, execute=True)
                self.assertEqual(result["status"], "applied")
                method, _, _, body, _ = context.mutations()[0]
                self.assertEqual(method, "PUT")
                self.assertEqual(body["sku"]["capacity"], 7)
                self.assertEqual(body["properties"]["model"]["version"], "2")

    def test_standard_update_requires_a_verified_existing_portal_allocation(self):
        self.context.config["capacityProfile"] = "prod"
        self.context.resources[self.context.deployment]["sku"].pop("capacity")
        with self.assertRaisesRegex(OperationError, "existing model capacity"):
            model.operate(self.context, "fixture-model", "update", execute=True)
        self.assertFalse(self.context.mutations())

    def test_existing_identity_sku_and_upgrade_policy_cannot_be_replaced(self):
        """モデル名・形式・SKU・更新方針の意図外置換は書込み前に停止する。"""
        for key, value in (("modelName", "another"), ("modelFormat", "Cohere"),
                           ("skuName", "Standard"), ("versionUpgradeOption", "OnceCurrentVersionExpired")):
            with self.subTest(key=key):
                context = Context()
                context.config["services"]["modelDeployments"][0][key] = value
                with self.assertRaises(OperationError):
                    model.operate(context, "fixture-model", "update", execute=True)
                self.assertFalse(context.mutations())

    def test_version_put_is_explicit_and_preserves_writable_policy_and_tags(self):
        """版の明示許可を要求し、PUTでもRAI・spillover・tagsを保持する。"""
        self.context.config["services"]["modelDeployments"][0]["modelVersion"] = "2"
        with self.assertRaises(OperationError):
            model.operate(self.context, "fixture-model", "update", execute=True)
        result = model.operate(self.context, "fixture-model", "update", allow_version_change=True, execute=True)
        body = self.context.mutations()[0][3]
        self.assertEqual(result["method"], "PUT")
        self.assertEqual(body["properties"]["raiPolicyName"], "preserved-rai")
        self.assertEqual(body["properties"]["spilloverDeploymentName"], "preserved-spillover")
        self.assertEqual(body["tags"], {"keep": "value"})
        self.assertNotIn("provisioningState", body["properties"])

    def test_nondefault_dynamic_throttling_blocks_version_put_but_not_capacity_patch(self):
        """安全に保持できない読取属性を版PUTで落とさず停止する。"""
        self.context.resources[self.context.deployment]["properties"]["dynamicThrottlingEnabled"] = True
        self.context.config["services"]["modelDeployments"][0]["modelVersion"] = "2"
        with self.assertRaises(OperationError):
            model.operate(self.context, "fixture-model", "update", allow_version_change=True, execute=True)
        self.assertFalse(self.context.mutations())
        self.context.config["services"]["modelDeployments"][0]["modelVersion"] = "1"
        model.operate(self.context, "fixture-model", "update", execute=True)

    def test_create_requires_absence_and_accepts_service_added_defaults(self):
        """新規作成は既存配備を上書きせず、Azure既定値をfalse-failにしない。"""
        with self.assertRaises(OperationError):
            model.operate(self.context, "fixture-model", "create", execute=True)
        self.context.resources.pop(self.context.deployment)
        result = model.operate(self.context, "fixture-model", "create", execute=True)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.context.mutations()[0][4], {"If-None-Match": "*"})

    def test_standard_create_uses_matching_provider_minimum(self):
        context = self.context
        context.config["capacityProfile"] = "stg"
        row = context.config["services"]["modelDeployments"][0]
        row.update(capacity=1, quotaUsageName="OpenAI.GlobalStandard.fixture-base")
        context.resources.pop(context.deployment)
        catalog = [{"model": {"name": "fixture-base", "version": "1", "format": "OpenAI"}, "skus": [
            {"name": "GlobalStandard", "usageName": row["quotaUsageName"],
             "capacity": {"minimum": 5, "maximum": 20, "step": 5, "default": 10}},
        ]}]
        with patch.object(context, "run_cli", return_value=json.dumps(catalog), create=True) as run_cli:
            result = model.operate(context, "fixture-model", "create", execute=True)
        run_cli.assert_called_once_with(
            ["az", "cognitiveservices", "model", "list", "--location", "japaneast",
             "--subscription", context.config["subscriptionId"], "-o", "json"], timeout_seconds=120,
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(context.mutations()[0][3]["sku"]["capacity"], 5)

    def test_standard_create_rejects_conflicting_catalog_minimum(self):
        context = self.context
        context.config["capacityProfile"] = "dev"
        context.resources.pop(context.deployment)
        catalog = [{"model": {"name": "fixture-base", "version": "1", "format": "OpenAI"},
                    "skus": [{"name": "GlobalStandard", "usageName": "OpenAI.GlobalStandard.fixture-base",
                              "capacity": {"minimum": minimum, "maximum": 20, "step": 5}}]}
                   for minimum in (5, 10)]
        with patch.object(context, "run_cli", return_value=json.dumps(catalog), create=True):
            with self.assertRaisesRegex(OperationError, "initial model capacity"):
                model.operate(context, "fixture-model", "create", execute=True)
        self.assertFalse(context.mutations())

    def test_fresh_change_and_unresolved_operation_prevent_mutation(self):
        """比較後の変更や未完了の配備へ更新を重ねない。"""
        for fresh_change in (True, False):
            context = Context()
            if fresh_change:
                context.get_hook = lambda c, t, n: c.resources[t]["tags"].update(other="changed") if t == c.deployment and n == 2 else None
            else:
                context.resources[context.deployment]["properties"]["provisioningState"] = "Updating"
            with self.assertRaises(OperationError):
                model.operate(context, "fixture-model", "update", execute=True)
            self.assertFalse(context.mutations())

    def test_missing_etag_uses_comparison_and_invalid_etag_never_falls_back(self):
        """ETag不提供と、不正なETag応答を区別する。"""
        self.context.resources[self.context.deployment].pop("etag")
        result = model.operate(self.context, "fixture-model", "update", execute=True)
        self.assertTrue(result["nonAtomicComparison"])
        self.assertIsNone(self.context.mutations()[0][4])
        for value in ("", "*", '"*"', '""', 'W/""', '"unterminated', "bad\nvalue"):
            context = Context()
            context.headers = {"ETag": value}
            with self.assertRaises(OperationError):
                model.operate(context, "fixture-model", "update", execute=True)
            self.assertFalse(context.mutations())

    def test_rejected_or_failed_write_is_never_repeated(self):
        """412や非同期失敗を成功にせず、変更要求は一回で止める。"""
        for status in (412, 202):
            context = Context()
            context.http_status = status
            context.write_hook = lambda c, t: c.resources[t]["properties"].update(provisioningState="Failed")
            with self.assertRaises(OperationError):
                model.operate(context, "fixture-model", "update", execute=True)
            self.assertEqual(len(context.mutations()), 1)

    def test_create_waits_for_404_propagation_and_honors_retry_after(self):
        """作成直後404は伝播待ちにし、受付応答と照会の待機指示を尊重する。"""
        self.context.resources.pop(self.context.deployment)
        self.context.mutation_headers = {"Retry-After": "2"}
        self.context.readback_sequence = [{"statusCode": 404, "body": None, "headers": {"Retry-After": "7"}}]
        clock = Clock()
        result = model.operate(self.context, "fixture-model", "create", execute=True,
                               sleep=clock.sleep, monotonic=clock.now)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(clock.sleeps, [2, 7])
        self.assertEqual(len(self.context.mutations()), 1)

    def test_succeeded_old_model_settings_wait_but_third_settings_stop(self):
        """Succeededの旧値だけを有限に待ち、目的外の第三の設定値は拒否する。"""
        old = copy.deepcopy(self.context.resources[self.context.deployment])
        self.context.readback_sequence = [{"statusCode": 200, "body": old, "headers": {}}]
        clock = Clock()
        result = model.operate(self.context, "fixture-model", "update", execute=True,
                               sleep=clock.sleep, monotonic=clock.now)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(clock.sleeps, [5])
        context = Context()
        old["sku"]["capacity"] = 7
        context.readback_sequence = [{"statusCode": 200, "body": old, "headers": {}}]
        with self.assertRaises(OperationError):
            model.operate(context, "fixture-model", "update", execute=True)
        self.assertEqual(len(context.mutations()), 1)

    def test_long_retry_hint_stops_before_an_early_poll(self):
        """残り期限より長い指示を短縮してGETしない。"""
        self.context.mutation_headers = {"Retry-After": "901"}
        clock = Clock()
        with self.assertRaises(OperationError):
            model.operate(self.context, "fixture-model", "update", execute=True,
                          sleep=clock.sleep, monotonic=clock.now)
        self.assertEqual(self.context.reads[self.context.deployment], 2)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(len(self.context.mutations()), 1)


class MonitoringTests(unittest.TestCase):
    """通知先と単一条件だけの変更・競合停止・通知非送信を確認する。"""

    def test_recipient_changes_only_target_the_owned_operations_group(self):
        for case in ("other", "short-name", "location", "disabled", "unknown-state", "missing-tags",
                     "azd-env-name", "azd-product", "module", "deployment"):
            with self.subTest(case=case):
                context = Context()
                value = context.resources[context.group]
                if case == "short-name":
                    value["properties"]["groupShortName"] = "unrelated"
                elif case == "location":
                    value["location"] = "japaneast"
                elif case in ("disabled", "unknown-state"):
                    value["properties"]["enabled"] = False if case == "disabled" else None
                elif case == "missing-tags":
                    del value["tags"]
                elif case != "other":
                    value["tags"][case] = "unrelated"
                with self.assertRaises(OperationError):
                    monitoring.operate(context, "recipients", action_group="unrelated" if case == "other" else "ops",
                                       execute=True)
                self.assertFalse(context.mutations())

    def test_threshold_requires_owned_definition_and_operations_route(self):
        for kind, rule in (("metric", "apim-capacity-high"), ("log", "appi-ingestion-high")):
            for case in ("foreign", "scope", "name", "condition", "operator", "aggregation",
                         "missing-route", "other-route", "extra-route", "empty"):
                with self.subTest(kind=kind, case=case):
                    context = Context()
                    value = context.resources[getattr(context, kind)]
                    props = value["properties"]
                    item = props["criteria"]["allOf"][0]
                    if case == "foreign":
                        value["tags"]["azd-env-name"] = "other"
                    elif case == "scope":
                        props["scopes"] = [context.foundry]
                    elif case == "name":
                        item["name"] = props["displayName"] = "other"
                    elif case == "condition":
                        item["metricName"] = item["query"] = "other"
                    elif case == "operator":
                        item["operator"] = "LessThan"
                    elif case == "aggregation":
                        item["timeAggregation"] = "Count"
                    elif case == "missing-route":
                        del props["actions"]
                    else:
                        routes = [] if case == "empty" else [context.group + "-other"]
                        if case == "extra-route":
                            routes.append(context.group)
                        props["actions"] = ([{"actionGroupId": group} for group in routes] if kind == "metric"
                                            else {"actionGroups": routes})
                    with self.assertRaises(OperationError):
                        monitoring.operate(context, "threshold", rule_kind=kind, rule=rule, threshold=90, execute=True)
                    self.assertFalse(context.mutations())

    def test_threshold_update_preserves_disabled_action_group(self):
        context = Context()
        context.resources[context.group]["properties"]["enabled"] = False
        result = monitoring.operate(context, "threshold", rule_kind="metric", rule="apim-capacity-high",
                                    threshold=85, execute=True)
        self.assertEqual(result["status"], "applied")
        self.assertEqual([write[1] for write in context.mutations()], [context.metric])
        self.assertIs(context.resources[context.group]["properties"]["enabled"], False)

    def test_unchanged_execute_records_final_status_without_a_write(self):
        """変更不要の実行も最終結果を保存し、計画記録を書き換えず変更要求0とする。"""
        for module in (model, monitoring):
            with self.subTest(module=module.__name__):
                context = Context()
                if module is model:
                    context.config["services"]["modelDeployments"][0]["capacity"] = 1
                    result = model.operate(context, "fixture-model", "update", execute=True)
                else:
                    context.config["monitoring"]["operatorEmailAddresses"] = ["old@example.com"]
                    result = monitoring.operate(context, "recipients", execute=True)
                self.assertEqual(result["status"], "unchanged")
                self.assertEqual(context.records[0][1]["status"], "planned")
                self.assertEqual(context.records[-1][1]["status"], "unchanged")
                self.assertFalse(context.records[-1][1]["runtimeVerified"])
                self.assertFalse(context.records[-1][1]["requestAttempted"])
                self.assertFalse(context.mutations())

    def test_recipient_update_preserves_other_channels_and_never_sends_notifications(self):
        """設定更新でwebhook等を保持し、通知テストPOSTを送らない。"""
        context = Context()
        old = copy.deepcopy(context.resources[context.group])
        plan = monitoring.operate(context, "recipients")
        self.assertFalse(context.mutations())
        result = monitoring.operate(context, "recipients", execute=True)
        self.assertEqual(result["status"], "applied")
        write = context.mutations()[0]
        self.assertEqual(write[0], "PUT")
        self.assertEqual(write[3]["properties"]["webhookReceivers"], old["properties"]["webhookReceivers"])
        self.assertEqual(write[3]["properties"]["emailReceivers"][0]["emailAddress"], "new@example.com")
        self.assertTrue(plan["nonAtomicComparison"])
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps(context.records))
        self.assertFalse(result["notificationTestSent"])

    def test_email_names_and_schema_follow_array_order_on_reapply(self):
        """既存宛先の順序が変わってもBicepの生成名と共通形式を使う。"""
        context = Context()
        props = context.resources[context.group]["properties"]
        retained = props["emailReceivers"][0]
        retained.update(name="existing-name", useCommonAlertSchema=False)
        addresses = context.config["monitoring"]["operatorEmailAddresses"]
        addresses.append(retained["emailAddress"])
        result = monitoring.operate(context, "recipients", action_group="ops", execute=True)
        self.assertEqual(result["expected"], [
            {"name": f"operator-{i}", "emailAddress": address, "useCommonAlertSchema": True}
            for i, address in enumerate(addresses)
        ])
        self.assertEqual(context.resources[context.group]["properties"]["emailReceivers"][1]["status"], "Enabled")
        self.assertEqual(monitoring.operate(context, "recipients", execute=True)["status"], "unchanged")
        self.assertEqual(len(context.mutations()), 1)

    def test_other_channel_name_conflict_blocks_email_update(self):
        context = Context()
        context.resources[context.group]["properties"]["webhookReceivers"][0]["name"] = "Operator-0"
        with self.assertRaises(OperationError):
            monitoring.operate(context, "recipients", execute=True)
        self.assertFalse(context.mutations())

    def test_disabled_recipient_is_not_renamed(self):
        context = Context()
        receiver = context.resources[context.group]["properties"]["emailReceivers"][0]
        receiver["status"] = "Disabled"
        context.config["monitoring"]["operatorEmailAddresses"].append(receiver["emailAddress"])
        with self.assertRaises(OperationError):
            monitoring.operate(context, "recipients", execute=True)
        self.assertFalse(context.mutations())

    def test_unchanged_disabled_receiver_is_not_silently_reenabled(self):
        """既存受信者の購読解除状態が変わったら、更新完了とは記録しない。"""
        context = Context()
        receiver = context.resources[context.group]["properties"]["emailReceivers"][0]
        receiver["status"] = "Disabled"
        context.config["monitoring"]["operatorEmailAddresses"].insert(0, receiver["emailAddress"])
        context.write_hook = lambda c, t: c.resources[t]["properties"]["emailReceivers"][0].update(status="Enabled")
        with self.assertRaises(OperationError):
            monitoring.operate(context, "recipients", execute=True)
        self.assertEqual(len(context.mutations()), 1)

    def test_email_update_reuses_the_foundation_input_constraints(self):
        address = "ops@example.com"
        for addresses in ([], ["not-an-address"], [address, address.upper()],
                          ["x" * 53 + "@example.com"], [f"ops-{i}@example.com" for i in range(51)]):
            with self.subTest(count=len(addresses)):
                context = Context()
                context.config["monitoring"]["operatorEmailAddresses"] = addresses
                with self.assertRaises(OperationError):
                    monitoring.operate(context, "recipients", execute=True)
                self.assertFalse(context.mutations())

    def test_static_log_and_metric_thresholds_patch_only_criteria(self):
        """数値・ログの双方で、scopeやアクションを変えずcriteriaだけを送る。"""
        for kind, rule, collector in (("log", "appi-ingestion-high", None),
                                      ("metric", "apim-capacity-high", None),
                                      ("metric", "audit-platform-blob-availability", "collectPlatform"),
                                      ("metric", "audit-document-intelligence-blob-availability", "collectDocumentIntelligence")):
            with self.subTest(rule=rule):
                context = Context()
                target = getattr(context, kind)
                if collector:
                    target = context.metric.replace("apim-capacity-high", rule)
                    alert = copy.deepcopy(context.resources[context.metric])
                    alert["id"] = target
                    alert["properties"]["scopes"] = [context.state["storage"][collector]["id"] + "/blobServices/default"]
                    alert["properties"]["criteria"]["allOf"][0].update(name=rule, metricName="Availability", operator="LessThan")
                    context.resources[target] = alert
                previous_actions = copy.deepcopy(context.resources[target]["properties"]["actions"])
                result = monitoring.operate(context, "threshold", rule_kind=kind, rule=rule, threshold=90, execute=True)
                self.assertEqual(context.resources[target]["properties"]["actions"], previous_actions)
                write = context.mutations()[0]
                self.assertEqual(write[0], "PATCH")
                self.assertEqual(set(write[3]["properties"]), {"criteria"})
                self.assertEqual(write[3]["properties"]["criteria"]["allOf"][0]["threshold"], 90)
                self.assertEqual(write[4], {"If-Match": '"first"'})
                self.assertEqual(result["status"], "applied")

    def test_regional_archive_threshold_requires_the_configured_alert_and_exact_blob_scope(self):
        for case in ("verified", "unknown-region", "missing-state", "foreign-state", "foreign-alert", "same-region-role", "wrong-metric"):
            with self.subTest(case=case):
                context = Context()
                context.config.update(documentIntelligenceLocation="eastus2", foundryLocations={
                    **dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "eastus2"), "foundryAudio": "westus3", "foundryCreative": "westus3",
                })
                archives = {row["role"]: row for row in foundry_audit_collectors(context.config)}
                archive = archives["audio"]
                account = context.scope("monitor") + "/providers/Microsoft.Storage/storageAccounts/" + archive["name"]
                context.state["storage"][archive["key"]] = {"id": account, "location": "westus3"}
                rule = "audit-foundry-audio-westus3-blob-availability"
                target = context.metric.replace("apim-capacity-high", rule)
                alert = copy.deepcopy(context.resources[context.metric])
                alert["id"] = target
                alert["properties"]["scopes"] = [account + "/blobServices/default"]
                alert["properties"]["criteria"]["allOf"][0].update(name=rule, metricName="Availability", operator="LessThan")
                context.resources[target] = alert
                if case == "unknown-region":
                    rule = "audit-foundry-audio-westus2-blob-availability"
                elif case == "missing-state":
                    context.state["storage"] = None
                elif case == "foreign-state":
                    context.state["storage"][archive["key"]]["id"] += "-other"
                elif case == "foreign-alert":
                    alert["properties"]["scopes"] = [context.state["storage"]["collectDocumentIntelligence"]["id"] + "/blobServices/default"]
                elif case == "same-region-role":
                    alert["properties"]["scopes"] = [account.replace(archive["name"], archives["creative"]["name"]) + "/blobServices/default"]
                elif case == "wrong-metric":
                    alert["properties"]["criteria"]["allOf"][0]["metricName"] = "SuccessE2ELatency"
                if case != "verified":
                    with self.assertRaises(OperationError):
                        monitoring.operate(context, "threshold", rule_kind="metric", rule=rule, threshold=90, execute=True)
                    self.assertFalse(context.mutations())
                    continue
                result = monitoring.operate(context, "threshold", rule_kind="metric", rule=rule, threshold=90, execute=True)
                write, = context.mutations()
                self.assertEqual(result["status"], "applied")
                self.assertEqual(write[1], target)
                self.assertEqual(set(write[3]["properties"]), {"criteria"})
                self.assertEqual(write[3]["properties"]["criteria"]["allOf"][0]["threshold"], 90)

    def test_wrong_scope_unknown_rule_and_ambiguous_criteria_stop_before_write(self):
        """別scope・未知規則・複数条件を、通常一条件の更新へ広げない。"""
        for case in ("scope", "rule", "criteria"):
            with self.subTest(case=case):
                context = Context()
                props = context.resources[context.log]["properties"]
                if case == "scope":
                    props["scopes"] = [context.apim]
                if case == "criteria":
                    props["criteria"]["allOf"] *= 2
                with self.assertRaises(OperationError):
                    monitoring.operate(context, "threshold", rule_kind="log", rule="unknown" if case == "rule" else "appi-ingestion-high", threshold=90, execute=True)
                self.assertFalse(context.mutations())

    def test_invalid_etag_and_changed_snapshot_do_not_use_unconditional_put(self):
        """不正なETagや直前変更を、ETag不提供APIの代替へ流さない。"""
        for bad_etag in (True, False):
            context = Context()
            if bad_etag:
                context.headers = {"ETag": ""}
            else:
                context.get_hook = lambda c, t, n: c.resources[t]["tags"].update(other="changed") if n == 2 else None
            with self.assertRaises(OperationError):
                monitoring.operate(context, "recipients", execute=True)
            self.assertFalse(context.mutations())

    def test_nonfinite_threshold_and_missing_action_group_are_rejected(self):
        """不正な数値と目的外の通知先を持つ規則を更新しない。"""
        for value in (float("nan"), float("inf"), -1, True):
            context = Context()
            with self.assertRaises(OperationError):
                monitoring.operate(context, "threshold", rule_kind="log", rule="appi-ingestion-high", threshold=value, execute=True)
            self.assertFalse(context.mutations())
        context = Context()
        context.resources[context.log]["properties"]["actions"] = {"actionGroups": [context.group + "-other"]}
        with self.assertRaises(OperationError):
            monitoring.operate(context, "threshold", rule_kind="log", rule="appi-ingestion-high", threshold=90, execute=True)
        self.assertFalse(context.mutations())

    def test_readback_difference_stays_incomplete_without_write_retry(self):
        """設定保持が読戻しと一致しなければ成功とせず、PUTを繰り返さない。"""
        context = Context()
        context.write_hook = lambda c, t: c.resources[t]["tags"].update(unexpected="changed")
        with self.assertRaises(OperationError):
            monitoring.operate(context, "recipients", execute=True, sleep=lambda _: None, monotonic=lambda: 0)
        self.assertEqual(len(context.mutations()), 1)

    def test_monitoring_pending_states_wait_and_initial_pending_still_blocks(self):
        """更新後の既知pendingだけを待ち、実行前の未完了資源は変更しない。"""
        context = Context()
        current = copy.deepcopy(context.resources[context.group])
        current["properties"]["provisioningState"] = "Updating"
        context.mutation_headers = {"Retry-After": "3"}
        context.readback_sequence = [{"statusCode": 200, "body": current, "headers": {"Retry-After": "8"}}]
        clock = Clock()
        result = monitoring.operate(context, "recipients", execute=True, sleep=clock.sleep, monotonic=clock.now)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(clock.sleeps, [3, 8])
        self.assertEqual(len(context.mutations()), 1)
        context = Context()
        context.resources[context.group]["properties"]["provisioningState"] = "Updating"
        with self.assertRaises(OperationError):
            monitoring.operate(context, "recipients", execute=True)
        self.assertFalse(context.mutations())

    def test_monitoring_old_values_do_not_extend_the_deadline(self):
        """旧設定が続く場合も待機期限で停止し、通知先PUTを再送しない。"""
        context = Context()
        current = copy.deepcopy(context.resources[context.group])
        context.readback_sequence = [{"statusCode": 200, "body": current, "headers": {}}] * 10
        clock = Clock()
        with self.assertRaises(OperationError):
            monitoring.operate(context, "recipients", execute=True, sleep=clock.sleep, monotonic=clock.now, timeout=12)
        self.assertLessEqual(clock.value, 12)
        self.assertEqual(len(context.mutations()), 1)

    def test_cli_locks_execute_and_hides_private_details(self):
        """CLIのexecuteは共通ロックを使い、実値や外部本文を表示しない。"""
        context = Context()
        for module, argv in ((model, ["--config", "fixture.json", "--name", "fixture-model", "--intent", "update", "--execute"]),
                             (monitoring, ["--config", "fixture.json", "--action", "recipients", "--action-group", "ops", "--execute"])):
            output = io.StringIO()
            with patch.object(module.OperationContext, "load", return_value=context), patch("sys.stdout", output):
                self.assertEqual(module.main(argv), 0)
            self.assertNotIn("example.com", output.getvalue())
            self.assertNotIn("PRIVATE_SENTINEL", output.getvalue())
            self.assertNotIn(context.foundry, output.getvalue())
        self.assertEqual(context.lock_count, 2)


if __name__ == "__main__":
    unittest.main()
