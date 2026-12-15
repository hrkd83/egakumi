"""配備前のVM・モデル利用枠確認を、合成したAzure応答で検証する。

VMサイズとイメージの互換性、空きクォータ、既存モデルへの割当を照合する。情報を取得できない場合に利用可能と判定しないことが中心で、利用枠の予約は行わない。
"""

import copy
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from scripts.deployment.helpers import capacity
from scripts.deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS


def fixtures():
    """Azureから返るメタデータの正常例を作り、各ケースが必要な差分だけを変更できるようにする。"""
    config = {
        "productName": "egakumi", "environmentName": "test",
        "subscriptionId": "11111111-1111-4111-8111-111111111111", "location": "japaneast",
        "documentIntelligenceLocation": "eastus2", "foundryLocations": dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "eastus2"),
        "management": {"vmSize": "Standard_D2as_v6", "diskControllerType": "NVMe", "encryptionAtHost": True,
                       "enableAcceleratedNetworking": True,
                       "imageReference": {"publisher": "MicrosoftWindowsServer", "offer": "WindowsServer", "sku": "2022-datacenter-azure-edition-hotpatch", "version": "20348.1000.1024"}},
        "services": {"modelDeployments": [{"name": "gpt-4.1-mini", "modelName": "gpt-4.1-mini", "modelVersion": "2025-04-14",
                                           "modelFormat": "OpenAI", "skuName": "GlobalStandard", "capacity": 1,
                                           "versionUpgradeOption": "NoAutoUpgrade"}]},
        "apiDefinitions": [{"operations": [{"name": "chat", "urlTemplate": "/chat/completions"}, {"name": "responses", "urlTemplate": "/responses"}],
                            "authorization": {"operationConstraints": {"chat": {"kind": "bodyModel", "allowedModels": ["gpt-4.1-mini"]},
                                                                          "responses": {"kind": "statelessResponses", "allowedModels": ["gpt-4.1-mini"]}}}}],
    }
    responses = {
        "skus": [{"name": "Standard_D2as_v6", "resourceType": "virtualMachines", "family": "standardDav6Family", "locations": ["japaneast"],
                  "restrictions": [{"type": "Zone", "reasonCode": "NotAvailableForSubscription", "values": ["japaneast"],
                                    "restrictionInfo": {"locations": ["japaneast"], "zones": ["1"]}}],
                  "capabilities": [{"name": key, "value": value} for key, value in {
                      "vCPUs": "2", "HyperVGenerations": "V2", "DiskControllerTypes": "NVMe", "EncryptionAtHostSupported": "True",
                      "AcceleratedNetworkingEnabled": "True", "CpuArchitectureType": "x64"}.items()]}],
        "vm-usage": [{"name": {"value": "standardDav6Family"}, "currentValue": 0, "limit": 10},
                     {"name": {"value": "cores"}, "currentValue": 0, "limit": 10}],
        "image-versions": [
            {**config["management"]["imageReference"], "version": version}
            for version in ("20348.9.9999", "20348.1000.1024")
        ],
        "image": {"name": "20348.1000.1024", "hyperVGeneration": "V2", "architecture": "x64", "osDiskImage": {"operatingSystem": "Windows"},
                  "features": [{"name": "DiskControllerTypes", "value": "SCSI,NVMe"}, {"name": "IsAcceleratedNetworkSupported", "value": "True"}]},
        "models": [{"kind": "AIServices", "skuName": "S0", "model": {"format": "OpenAI", "name": "gpt-4.1-mini", "version": "2025-04-14",
                     "lifecycleStatus": "GenerallyAvailable",
                     "capabilities": {"chatCompletion": "true", "responses": "true"},
                     "skus": [{"name": "GlobalStandard", "usageName": "OpenAI.GlobalStandard.gpt4.1-mini", "capacity": {"minimum": 1, "maximum": 1000, "step": 1}}]}}],
        "model-usage": [{"name": {"value": "OpenAI.GlobalStandard.gpt4.1-mini"}, "currentValue": 0, "limit": 16000}],
        "model-capacities": {"value": [{"location": "eastus2", "properties": {
            "model": {"format": "OpenAI", "name": name, "version": "2025-04-14"},
            "skuName": "GlobalStandard", "availableCapacity": 16000, "availableFinetuneCapacity": 500,
        }} for name in ("gpt-4.1-mini", "gpt-other")]},
    }
    return config, responses


def regional_skus(responses, names):
    """Azureの返却順と、同じモデルのSKU別制約を再現する。"""
    model = responses["models"][0]["model"]
    minima = {"Standard": 1, "GlobalStandard": 2, "DataZoneStandard": 3}
    model["skus"] = [{"name": name, "usageName": f"OpenAI.{name}.gpt4.1-mini",
                      "capacity": {"minimum": minima[name], "maximum": 100, "step": 1}} for name in names]
    responses["model-usage"] = [{"name": {"value": sku["usageName"]}, "currentValue": 0, "limit": 100}
                                for sku in model["skus"]]
    seed = responses["model-capacities"]["value"][0]
    responses["model-capacities"]["value"] = [
        {**seed, "properties": {**seed["properties"], "skuName": name}} for name in names
    ]


def regional_versions(responses, revisions):
    """同じモデルの提供SKU・ライフサイクルが版によって異なる場合を再現する。"""
    regional_skus(responses, ("DataZoneStandard", "GlobalStandard", "Standard"))
    account = responses["models"][0]
    available = responses["model-capacities"]["value"]
    responses["models"], responses["model-capacities"]["value"] = [], []
    for version, lifecycle, skus in revisions:
        row = copy.deepcopy(account)
        row["model"].update(version=version, lifecycleStatus=lifecycle)
        row["model"]["skus"] = [option for option in row["model"]["skus"] if option["name"] in skus]
        responses["models"].append(row)
        for value in available:
            if value["properties"]["skuName"] in skus:
                entry = copy.deepcopy(value)
                entry["properties"]["model"]["version"] = version
                responses["model-capacities"]["value"].append(entry)


def automatic_model(config):
    candidate = config["services"]["modelDeployments"][0]
    del candidate["skuName"]
    del candidate["modelVersion"]
    return candidate


class Runner:
    """Azure CLIの代わりに合成応答を返す。要求内容を記録し、読み取りだけの手順を確かめる。"""
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    def __call__(self, arguments):
        self.calls.append(arguments)
        prefix = arguments[:4]
        if prefix[:3] == ["az", "vm", "list-skus"]:
            key = "skus"
            assert "--all" in arguments and "--size" in arguments
        elif prefix[:3] == ["az", "vm", "list-usage"]:
            key = "vm-usage"
        elif prefix == ["az", "vm", "image", "list"]:
            key = "image-versions"
        elif prefix == ["az", "vm", "image", "show"]:
            key = "image"
            assert arguments[arguments.index("--urn") + 1].endswith(":20348.1000.1024")
        elif prefix == ["az", "cognitiveservices", "model", "list"]:
            key = "models"
        elif prefix == ["az", "cognitiveservices", "usage", "list"]:
            key = "model-usage"
        elif prefix == ["az", "rest", "--method", "get"]:
            uri = urlparse(arguments[arguments.index("--url") + 1])
            query = parse_qs(uri.query)
            assert uri.scheme == "https" and uri.netloc == "management.azure.com"
            if uri.path.endswith("/providers/Microsoft.Sql/locations/japaneast/capabilities"):
                key = "sql-capabilities"
                assert query == {"api-version": ["2025-01-01"]}
                assert uri.path.startswith("/subscriptions/" + arguments[arguments.index("--subscription") + 1] + "/")
            else:
                key = "model-capacities"
                assert uri.path.endswith("/providers/Microsoft.CognitiveServices/modelCapacities")
                assert query == {"api-version": ["2025-06-01"]}
                offset = arguments.index("--uri-parameters") + 1
                parameters = dict(value.split("=", 1) for value in arguments[offset:offset + 3])
                assert parameters["modelFormat"] == "OpenAI"
                assert parameters["modelName"] and parameters["modelVersion"]
        else:
            raise AssertionError("A non-read-only command was requested")
        assert "--subscription" in arguments and arguments[-2:] == ["-o", "json"]
        response = self.responses[key]
        if isinstance(response, Exception):
            raise response
        return copy.deepcopy(response)


class CapacityTests(unittest.TestCase):
    """配備前のVM・モデル利用枠確認を、合成したAzure応答で検証するためのケースをまとめる。正常系と拒否・失敗系を分け、実機確認と混同しない。"""
    def check(self, config, responses, existing=None, *, initialize_models=False):
        runner = Runner(responses)
        result = capacity.verify_capacity(config, runner, existing_resources=existing, initialize_models=initialize_models)
        self.assertEqual(result["operations"], "read-only")
        self.assertEqual(result["additionalAzureCostJPY"], 0)
        return result, runner

    def codes(self, report):
        return {issue["code"] for issue in report["issues"]}

    def test_explicit_sql_zone_denial_blocks_before_other_capacity_calls(self):
        for keys in (("credentialBroker",), ("portalAuthentication",), ("credentialBroker", "portalAuthentication")):
            with self.subTest(databases=keys):
                config, responses = fixtures()
                config.update({key: {"zoneRedundant": True} for key in keys})
                responses["sql-capabilities"] = {"isZoneResilientProvisioningAllowed": False}
                result, runner = self.check(config, responses)
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(self.codes(result), {"SQL_ZONE_REDUNDANCY_UNAVAILABLE"})
                self.assertEqual(result["vm"]["status"], "not-checked")
                self.assertEqual(result["modelStatus"], "not-checked")
                self.assertEqual(result["sqlZoneRedundancy"], {
                    "status": "unavailable", "location": "japaneast", "databases": list(keys),
                })
                self.assertEqual(len(runner.calls), 1)
                self.assertTrue(all(config[key]["zoneRedundant"] for key in keys))

    def test_sql_zone_capability_distinguishes_allowed_unknown_and_not_requested(self):
        for capabilities, expected in (({"isZoneResilientProvisioningAllowed": True}, "allowed"),
                                       ({}, "unknown"), (RuntimeError("private details"), "unknown")):
            with self.subTest(expected=expected):
                config, responses = fixtures()
                config["credentialBroker"] = {"zoneRedundant": True}
                config["portalAuthentication"] = {"zoneRedundant": False}
                responses["sql-capabilities"] = capabilities
                result, _ = self.check(config, responses)
                self.assertEqual(result["status"], "verified")
                self.assertEqual(result["sqlZoneRedundancy"]["status"], expected)
                self.assertEqual(result["sqlZoneRedundancy"]["databases"], ["credentialBroker"])
                self.assertNotIn("private details", json.dumps(result))
        config, responses = fixtures()
        config["credentialBroker"] = {"zoneRedundant": False}
        config["portalAuthentication"] = {"zoneRedundant": False}
        result, runner = self.check(config, responses)
        self.assertEqual(result["sqlZoneRedundancy"]["status"], "not-requested")
        self.assertFalse(any("/providers/Microsoft.Sql/" in argument for call in runner.calls for argument in call))

    def test_automatic_broker_sql_decides_only_for_the_exact_supported_sku(self):
        cases = (
            (True, True, {}, True),
            (False, True, {}, False),
            (True, False, {}, False),
            (True, None, {}, None),
            (None, True, {}, None),
            (False, True, {"capacity": 4}, None),
            (True, True, {"name": "GP_Standard"}, None),
            (True, True, {"family": "different"}, None),
        )
        for subscription_allowed, sku_allowed, sku_overrides, expected in cases:
            with self.subTest(subscription=subscription_allowed, sku=sku_allowed, overrides=sku_overrides):
                config, responses = fixtures()
                config["credentialBroker"] = {"zoneRedundant": "auto", "sqlTier": "GeneralPurpose",
                                              "sqlSkuName": "GP_Gen5_2", "sqlCapacity": 2}
                sku = {"name": "GP_Gen5", "family": "Gen5", "capacity": 2, **sku_overrides}
                objective = {"name": "GP_Gen5_2", "status": "Default", "sku": sku}
                if sku_allowed is not None:
                    objective["zoneRedundant"] = sku_allowed
                capabilities = {"supportedServerVersions": [{"name": "12.0", "supportedEditions": [
                    {"name": "GeneralPurpose", "supportedServiceLevelObjectives": [objective]},
                ]}]}
                if subscription_allowed is not None:
                    capabilities["isZoneResilientProvisioningAllowed"] = subscription_allowed
                responses["sql-capabilities"] = capabilities
                report, runner = self.check(config, responses)
                result = report["sqlZoneRedundancy"]
                self.assertIs(result.get("brokerZoneRedundant"), expected)
                if expected is None:
                    self.assertEqual(report["status"], "blocked")
                    self.assertEqual(self.codes(report), {"SQL_BROKER_ZONE_REDUNDANCY_UNVERIFIED"})
                    self.assertEqual(len(runner.calls), 1)
                else:
                    self.assertEqual(report["status"], "verified")
                    self.assertEqual(result["brokerDecisionSource"], "subscription-location-capabilities")

    def test_automatic_broker_sql_preserves_known_live_mode(self):
        for live_mode in (True, False):
            with self.subTest(live_mode=live_mode):
                config, responses = fixtures()
                config["credentialBroker"] = {"zoneRedundant": "auto"}
                runner = Runner(responses)
                report = capacity.verify_capacity(config, runner, existing_broker_sql_zone_redundant=live_mode)
                self.assertEqual(report["status"], "verified")
                result = report["sqlZoneRedundancy"]
                self.assertIs(result["brokerZoneRedundant"], live_mode)
                self.assertEqual(result["brokerDecisionSource"], "existing-database")
                self.assertFalse(any("/providers/Microsoft.Sql/" in argument for call in runner.calls for argument in call))

    def allocated(self, config):
        prefix = "/subscriptions/" + config["subscriptionId"] + "/resourceGroups/rg-test-egakumi"
        deployment = config["services"]["modelDeployments"][0]
        return {
            "vm": {"id": prefix + "-maint/providers/Microsoft.Compute/virtualMachines/vm-test-egakumi-management",
                   "name": "vm-test-egakumi-management", "type": "Microsoft.Compute/virtualMachines", "location": "japaneast",
                   "properties": {"hardwareProfile": {"vmSize": "Standard_D2as_v6"},
                                  "storageProfile": {"imageReference": copy.deepcopy(config["management"]["imageReference"])}}},
            "modelDeployments": [{"id": prefix + "-svc/providers/Microsoft.CognitiveServices/accounts/aif-test-egakumi-language/deployments/" + deployment["name"],
                                  "name": deployment["name"], "type": "Microsoft.CognitiveServices/accounts/deployments",
                                  "sku": {"name": deployment["skuName"], "capacity": deployment["capacity"]},
                                  "properties": {"provisioningState": "Succeeded", "versionUpgradeOption": "NoAutoUpgrade",
                                                 "model": {"format": deployment["modelFormat"], "name": deployment["modelName"], "version": deployment["modelVersion"]}}}],
        }

    def test_reapplying_same_allocations_does_not_need_duplicate_quota(self):
        config, responses = fixtures()
        existing = self.allocated(config)
        for value in responses["vm-usage"] + responses["model-usage"]:
            value["currentValue"] = value["limit"]
        report, _ = self.check(config, responses, existing)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["vm"]["additionalVcpus"], 0)
        self.assertEqual(report["models"][0]["additionalCapacity"], 0)
        self.assertTrue(all(item["requested"] == 0 for item in report["vm"]["quota"]))

    def test_initial_models_use_the_lowest_positive_capacity_allowed_by_the_sku(self):
        cases = (
            ({}, 1),
            ({"minimum": 3, "maximum": 20, "step": 2, "default": 11}, 3),
            ({"minimum": 0, "maximum": 20, "step": 5}, 5),
            ({"minimum": 1, "step": 2, "allowedValues": [4, 7, 9]}, 7),
        )
        for limits, expected in cases:
            with self.subTest(limits=limits):
                config, responses = fixtures()
                responses["models"][0]["model"]["skus"][0]["capacity"] = limits
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["models"][0]["action"], "create")
                self.assertEqual(report["models"][0]["quota"]["requested"], expected)
                self.assertEqual(report["models"][0]["availability"]["requested"], expected)
                self.assertEqual(report["modelDeploymentsToCreate"][0]["capacity"], expected)
                self.assertEqual(config["services"]["modelDeployments"][0]["capacity"], 1)

    def test_standard_initial_model_selects_global_standard_and_its_quota(self):
        for offered in (
            ("Standard", "GlobalStandard", "DataZoneStandard"),
            ("DataZoneStandard", "Standard", "GlobalStandard"),
            ("GlobalStandard",),
        ):
            with self.subTest(offered=offered):
                config, responses = fixtures()
                desired = automatic_model(config)
                regional_skus(responses, offered)
                report, runner = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["resolvedModelDeployments"], report["modelDeploymentsToCreate"])
                row = report["resolvedModelDeployments"][0]
                self.assertEqual((row["skuName"], row["capacity"], row["quotaUsageName"]),
                                 ("GlobalStandard", 2, "OpenAI.GlobalStandard.gpt4.1-mini"))
                self.assertNotIn("skuName", desired)
                self.assertNotIn("quotaUsageName", desired)
                self.assertEqual(desired["capacity"], 1)
                self.assertIn(["az", "cognitiveservices", "model", "list", "--location", config["foundryLocations"]["foundryLanguage"],
                               "--subscription", config["subscriptionId"], "-o", "json"], runner.calls)

    def test_standard_selection_does_not_use_another_account_kind_or_tier(self):
        config, responses = fixtures()
        automatic_model(config)
        regional_skus(responses, ("DataZoneStandard", "GlobalStandard", "Standard"))
        account = responses["models"][0]
        other_tier, other_kind = copy.deepcopy(account), copy.deepcopy(account)
        other_kind["kind"] = "OpenAI"
        other_tier["skuName"] = "F0"
        other_kind["model"]["version"] = "2026-02-01"
        other_tier["model"]["version"] = "2026-03-01"
        account["model"]["skus"] = account["model"]["skus"][1:]
        responses["models"] = [other_kind, other_tier, account]
        report, _ = self.check(config, responses, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        row = report["resolvedModelDeployments"][0]
        self.assertEqual((row["skuName"], row["modelVersion"]), ("GlobalStandard", "2025-04-14"))

    def test_standard_initial_models_skip_only_verified_catalogue_misses(self):
        for change, reason in (("model", "model-not-listed"), ("version", "no-ga-version"),
                               ("other-payg-skus", "configured-sku-not-listed"),
                               ("provisioned-sku", "configured-sku-not-listed")):
            with self.subTest(change=change):
                config, responses = fixtures()
                allocated = self.allocated(config)
                installed = allocated["modelDeployments"][0]
                installed["name"] = "manual-fixture"
                installed["id"] = installed["id"].rsplit("/", 1)[0] + "/manual-fixture"
                automatic_model(config)
                regional_skus(responses, ("GlobalStandard",))
                model = responses["models"][0]["model"]
                if change == "model":
                    responses["models"] = []
                elif change == "version":
                    model["lifecycleStatus"] = "Preview"
                elif change == "other-payg-skus":
                    regional_skus(responses, ("DataZoneStandard", "Standard"))
                else:
                    model["skus"][0]["name"] = "GlobalProvisionedManaged"
                with patch.object(capacity, "FOUNDRY_DEPLOYMENT_LIMIT", 1):
                    report, runner = self.check(config, responses, allocated, initialize_models=True)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["resolvedModelDeployments"], [])
                self.assertEqual(report["modelDeploymentsToCreate"], [])
                self.assertEqual((report["models"][0]["action"], report["models"][0]["status"]), ("skip", "skipped"))
                self.assertEqual(report["models"][0]["catalog"]["reason"], reason)
                self.assertFalse(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))

    def test_standard_catalogue_failures_do_not_mark_models_skipped(self):
        for change in ("read", "partial", "invalid-continuation", "invalid-row", "missing-scope", "missing-skus",
                       "invalid-sku", "invalid-version"):
            with self.subTest(change=change):
                config, responses = fixtures()
                automatic_model(config)
                catalog = responses["models"]
                if change == "read":
                    responses["models"] = RuntimeError("SENTINEL_TOKEN_ERROR_RAW")
                elif change == "partial":
                    responses["models"] = {"value": catalog, "nextLink": "next-page"}
                elif change == "invalid-continuation":
                    responses["models"] = {"value": catalog, "nextLink": False}
                elif change == "invalid-row":
                    catalog.append({"invalid": True})
                elif change == "missing-scope":
                    del catalog[0]["skuName"]
                elif change == "missing-skus":
                    del catalog[0]["model"]["skus"]
                elif change == "invalid-version":
                    catalog[0]["model"]["version"] = "latest"
                else:
                    catalog[0]["model"]["skus"].append({"broken": True})
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("MODEL_CATALOG_UNVERIFIED", self.codes(report))
                self.assertEqual(report["models"][0]["status"], "blocked")
                self.assertNotIn("resolvedModelDeployments", report)
                self.assertNotIn("SENTINEL", json.dumps(report))

    def test_standard_initial_model_stops_on_global_standard_quota_or_pool_shortage(self):
        for shortage, code in (("quota", "MODEL_QUOTA_INSUFFICIENT"),
                               ("pool", "MODEL_DEPLOYMENT_CAPACITY_INSUFFICIENT")):
            with self.subTest(shortage=shortage):
                config, responses = fixtures()
                automatic_model(config)
                regional_skus(responses, ("GlobalStandard", "DataZoneStandard", "Standard"))
                if shortage == "quota":
                    responses["model-usage"][0]["limit"] = 1
                else:
                    responses["model-capacities"]["value"][0]["properties"]["availableCapacity"] = 1
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["models"][0]["sku"], "GlobalStandard")
                self.assertIn(code, self.codes(report))
                self.assertNotIn("modelDeploymentsToCreate", report)

    def test_standard_reapply_requires_manual_migration_for_existing_other_sku(self):
        for sku in ("Standard", "DataZoneStandard"):
            for automatic in (True, False):
                with self.subTest(sku=sku, automatic=automatic):
                    config, responses = fixtures()
                    allocated = self.allocated(config)
                    allocated["modelDeployments"][0]["sku"] = {"name": sku, "capacity": 7}
                    if automatic:
                        automatic_model(config)
                    regional_skus(responses, ("Standard", "GlobalStandard", "DataZoneStandard"))
                    report, runner = self.check(config, responses, allocated, initialize_models=True)
                    self.assertEqual(report["status"], "blocked")
                    self.assertIn("EXISTING_MODEL_SKU_MIGRATION_REQUIRED", self.codes(report))
                    row = report["models"][0]
                    self.assertEqual((row["existingSku"], row["requiredSku"]), (sku, "GlobalStandard"))
                    self.assertNotIn("modelDeploymentsToCreate", report)
                    self.assertFalse(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))

    def test_standard_initial_model_rejects_an_explicit_other_sku(self):
        config, responses = fixtures()
        config["services"]["modelDeployments"][0]["skuName"] = "Standard"
        regional_skus(responses, ("GlobalStandard", "Standard"))
        report, runner = self.check(config, responses, initialize_models=True)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("MODEL_INITIAL_SKU_MISMATCH", self.codes(report))
        self.assertNotIn("modelDeploymentsToCreate", report)
        self.assertFalse(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))
        ordinary, _ = self.check(config, responses)
        self.assertEqual(ordinary["status"], "verified")
        self.assertEqual(ordinary["models"][0]["sku"], "Standard")

    def test_latest_ga_version_is_selected_within_global_standard(self):
        config, responses = fixtures()
        candidate = automatic_model(config)
        regional_versions(responses, (
            ("2026-06-01", "GenerallyAvailable", ("DataZoneStandard",)),
            ("2026-05-01", "Preview", ("GlobalStandard",)),
            ("2026-04-01", "GenerallyAvailable", ("GlobalStandard",)),
            ("2026-02-01", "GenerallyAvailable", ("DataZoneStandard", "GlobalStandard")),
        ))
        responses["models"][3]["model"]["isDefaultVersion"] = True
        report, runner = self.check(config, responses, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        row = report["resolvedModelDeployments"][0]
        self.assertEqual((row["skuName"], row["modelVersion"], row["capacity"]), ("GlobalStandard", "2026-04-01", 2))
        self.assertEqual(row["quotaUsageName"], "OpenAI.GlobalStandard.gpt4.1-mini")
        self.assertNotIn("modelVersion", candidate)
        evidence = report["models"][0]["catalog"]
        self.assertEqual(evidence["versionOrder"], "calendar-date")
        self.assertEqual(evidence["versionSelection"], "latest-ga-within-global-standard")
        self.assertEqual(evidence["eligibleVersionsBySku"], {"GlobalStandard": ["2026-02-01", "2026-04-01"]})
        calls = [arguments for arguments in runner.calls if arguments[:2] == ["az", "rest"]]
        self.assertEqual(len(calls), 1)
        self.assertIn("modelVersion=2026-04-01", calls[0])

    def test_latest_global_standard_excludes_expired_model_and_sku_versions(self):
        config, responses = fixtures()
        automatic_model(config)
        regional_versions(responses, (
            ("4", "GenerallyAvailable", ("GlobalStandard",)),
            ("3", "GenerallyAvailable", ("GlobalStandard",)),
            ("2", "GenerallyAvailable", ("DataZoneStandard",)),
            ("1", "GenerallyAvailable", ("GlobalStandard",)),
        ))
        responses["models"][0]["model"]["deprecation"] = {"inference": "2000-01-01T00:00:00Z"}
        responses["models"][1]["model"]["skus"][0]["deprecationDate"] = "2000-01-01T00:00:00+00:00"
        report, _ = self.check(config, responses, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        row = report["modelDeploymentsToCreate"][0]
        self.assertEqual((row["skuName"], row["modelVersion"]), ("GlobalStandard", "1"))
        self.assertEqual(report["models"][0]["catalog"]["versionOrder"], "sole-eligible-version")

    def test_latest_ga_compares_integer_versions_numerically(self):
        config, responses = fixtures()
        automatic_model(config)
        regional_versions(responses, [(version, "GenerallyAvailable", ("GlobalStandard",)) for version in ("2", "10", "1")])
        report, _ = self.check(config, responses, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["resolvedModelDeployments"][0]["modelVersion"], "10")
        self.assertEqual(report["models"][0]["catalog"]["versionOrder"], "integer")

    def test_model_selection_rejects_only_version_or_only_sku(self):
        for field in ("skuName", "modelVersion"):
            with self.subTest(field=field):
                config, responses = fixtures()
                del config["services"]["modelDeployments"][0][field]
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("MODEL_SELECTION_CONFIG_UNVERIFIED", self.codes(report))
                self.assertNotIn("resolvedModelDeployments", report)

    def test_latest_ga_blocks_unorderable_versions_in_global_standard(self):
        for versions in (("one", "two"), ("10", "2026-01-01"), ("1", "01"), ("2026-01-01", "2026-99-01")):
            with self.subTest(versions=versions):
                config, responses = fixtures()
                automatic_model(config)
                regional_versions(responses,
                                  [(version, "GenerallyAvailable", ("GlobalStandard",)) for version in versions]
                                  + [("2026-02-01", "GenerallyAvailable", ("DataZoneStandard",))])
                responses["models"][0]["model"]["isDefaultVersion"] = True
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("MODEL_VERSION_ORDER_UNVERIFIED", self.codes(report))
                self.assertNotIn("resolvedModelDeployments", report)

    def test_latest_ga_skips_confirmed_absence_but_blocks_uncertain_lifecycle(self):
        cases = (
            ([], "model-not-listed"),
            ([("a", "Preview", ("DataZoneStandard",)), ("b", "Deprecated", ())], "no-ga-version"),
            ([("1", "Stable", ("DataZoneStandard",)), ("2", "Legacy", ("GlobalStandard",))], "no-ga-version"),
            ([("1", "GenerallyAvailable", ())], "configured-sku-not-listed"),
        )
        for revisions, reason in cases:
            with self.subTest(reason=reason):
                config, responses = fixtures()
                automatic_model(config)
                regional_versions(responses, revisions)
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["resolvedModelDeployments"], [])
                self.assertEqual(report["models"][0]["catalog"]["reason"], reason)
        for lifecycle in (None, "unrecognized"):
            with self.subTest(lifecycle=lifecycle):
                config, responses = fixtures()
                automatic_model(config)
                regional_versions(responses, [
                    ("1", "GenerallyAvailable", ("GlobalStandard",)), ("2", lifecycle, ("GlobalStandard",)),
                ])
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("MODEL_LIFECYCLE_UNVERIFIED", self.codes(report))

    def test_repeat_preserves_live_global_standard_version_and_capacity_while_still_serving(self):
        for lifecycle, expires, blocked in (
            ("GenerallyAvailable", None, False),
            ("Deprecating", "2099-01-01T00:00:00Z", False),
            ("Legacy", "2099-01-01T00:00:00Z", False),
            ("Deprecating", "2000-01-01T00:00:00Z", True),
            ("Deprecated", None, True),
            ("Preview", None, True),
        ):
            with self.subTest(lifecycle=lifecycle, expires=expires):
                config, responses = fixtures()
                allocated = self.allocated(config)
                allocated["modelDeployments"][0]["sku"] = {"name": "GlobalStandard", "capacity": 7}
                automatic_model(config)
                regional_versions(responses, [
                    ("2025-04-14", lifecycle, ("GlobalStandard",)),
                    ("2026-01-01", "GenerallyAvailable", ("DataZoneStandard", "GlobalStandard")),
                ])
                if expires:
                    responses["models"][0]["model"]["deprecation"] = {"inference": expires}
                report, runner = self.check(config, responses, allocated, initialize_models=True)
                self.assertFalse(any(call[:2] == ["az", "rest"] for call in runner.calls))
                if blocked:
                    self.assertEqual(report["status"], "blocked")
                    self.assertIn("MODEL_EXISTING_VERSION_OR_SKU_INACTIVE", self.codes(report))
                    continue
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["modelDeploymentsToCreate"], [])
                row = report["resolvedModelDeployments"][0]
                self.assertEqual((row["modelVersion"], row["skuName"], row["capacity"]), ("2025-04-14", "GlobalStandard", 7))
                self.assertEqual(report["models"][0]["quota"]["requested"], 0)
                self.assertEqual(report["models"][0]["catalog"]["versionSelection"], "existing-deployment")

    def test_exact_ga_candidate_supports_explicit_model_operation(self):
        config, responses = fixtures()
        target = config["services"]["modelDeployments"][0]
        catalog = responses["models"]
        self.assertEqual(len(capacity.ga_foundry_sku_matches(catalog, target)), 1)
        catalog[0]["model"]["skus"][0]["deprecationDate"] = "2000-01-01T00:00:00Z"
        self.assertEqual(capacity.ga_foundry_sku_matches(catalog, target), [])
        catalog[0]["model"]["lifecycleStatus"] = "Deprecating"
        self.assertEqual(capacity.ga_foundry_sku_matches(catalog, target), [])
        catalog[0]["model"]["lifecycleStatus"] = None
        with self.assertRaises(capacity.Unverified):
            capacity.ga_foundry_sku_matches(catalog, target)
        with self.assertRaises(capacity.Unverified):
            capacity.ga_foundry_sku_matches({"value": catalog, "nextLink": "remaining"}, target)

    def test_standard_reapply_blocks_changed_or_missing_version_upgrade_policy(self):
        for option in (None, "OnceNewDefaultVersionAvailable"):
            with self.subTest(option=option):
                config, responses = fixtures()
                existing = self.allocated(config)
                properties = existing["modelDeployments"][0]["properties"]
                if option is None:
                    del properties["versionUpgradeOption"]
                else:
                    properties["versionUpgradeOption"] = option
                automatic_model(config)
                report, _ = self.check(config, responses, existing, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("EXISTING_MODEL_UPGRADE_POLICY_MISMATCH", self.codes(report))
                self.assertNotIn("resolvedModelDeployments", report)

    def test_unverified_minimum_or_insufficient_quota_does_not_produce_create_plan(self):
        for limits, quota, code in (
            ({"step": 5}, 100, "MODEL_MINIMUM_CAPACITY_UNVERIFIED"),
            ({"minimum": 2, "maximum": 10, "step": 2, "allowedValues": [3, 5]}, 100,
             "MODEL_MINIMUM_CAPACITY_UNVERIFIED"),
            ({"minimum": 8, "maximum": 20, "step": 2}, 7, "MODEL_QUOTA_INSUFFICIENT"),
        ):
            with self.subTest(limits=limits):
                config, responses = fixtures()
                responses["models"][0]["model"]["skus"][0]["capacity"] = limits
                responses["model-usage"][0]["limit"] = quota
                report, _ = self.check(config, responses, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn(code, self.codes(report))
                self.assertNotIn("modelDeploymentsToCreate", report)

    def test_standard_reapply_does_not_request_or_rewrite_portal_managed_capacity(self):
        config, responses = fixtures()
        existing = self.allocated(config)
        existing["modelDeployments"][0]["sku"]["capacity"] = 17
        responses["model-usage"][0]["currentValue"] = responses["model-usage"][0]["limit"]
        report, runner = self.check(config, responses, existing, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["modelDeploymentsToCreate"], [])
        row = report["models"][0]
        self.assertEqual((row["action"], row["capacity"], row["quota"]["requested"]), ("preserve", 17, 0))
        self.assertFalse(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))

    def test_capacity_credit_is_only_given_for_the_selected_foundry(self):
        config, responses = fixtures()
        existing = self.allocated(config)
        deployment = config["services"]["modelDeployments"][0]
        deployment["foundry"] = "foundryWorkflow"
        report, _ = self.check(config, responses, existing, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["modelDeploymentsToCreate"], [
            {**deployment, "quotaUsageName": responses["models"][0]["model"]["skus"][0]["usageName"]},
        ])
        self.assertEqual(report["models"][0]["additionalCapacity"], 1)

        original = existing["modelDeployments"][0]
        moved = copy.deepcopy(original)
        moved["id"] = moved["id"].replace("/aif-test-egakumi-language/", "/aif-test-egakumi-workflow/")
        moved["sku"]["capacity"] = 7
        existing["modelDeployments"].append(moved)
        report, _ = self.check(config, responses, existing, initialize_models=True)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["modelDeploymentsToCreate"], [])
        self.assertEqual(report["models"][0]["capacity"], 7)

    def test_manual_deployments_count_against_target_accounts_slot_limit(self):
        config, responses = fixtures()
        existing = self.allocated(config)
        deployment = config["services"]["modelDeployments"][0]
        deployment["foundry"] = "foundryWorkflow"
        original = existing["modelDeployments"][0]
        workflow_id = original["id"].replace("/aif-test-egakumi-language/", "/aif-test-egakumi-workflow/")
        for index in range(32):
            name = f"manual-fixture-{index}"
            existing["modelDeployments"].append({
                **original, "name": name, "id": workflow_id.rsplit("/", 1)[0] + "/" + name,
            })
        report, _ = self.check(config, responses, existing, initialize_models=True)
        self.assertIn(
            {"target": "foundry.foundryWorkflow", "code": "MODEL_DEPLOYMENT_LIMIT_EXCEEDED"}, report["issues"],
        )
        self.assertNotIn("modelDeploymentsToCreate", report)

    def test_standard_reapply_stops_for_changed_or_incomplete_existing_models(self):
        for section, field, value in (("sku", "capacity", 0),
                                      ("properties", "provisioningState", "Creating"),
                                      ("properties", "model", {"name": "different"})):
            with self.subTest(field=field):
                config, responses = fixtures()
                existing = self.allocated(config)
                existing["modelDeployments"][0][section][field] = value
                report, _ = self.check(config, responses, existing, initialize_models=True)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("EXISTING_MODEL_DEPLOYMENT_UNVERIFIED", self.codes(report))
                self.assertNotIn("modelDeploymentsToCreate", report)

    def test_model_growth_uses_delta_but_different_sku_or_version_uses_full_capacity(self):
        for change in ("capacity", "sku", "version"):
            with self.subTest(change=change):
                config, responses = fixtures()
                existing = self.allocated(config)
                if change == "capacity":
                    config["services"]["modelDeployments"][0]["capacity"] = 3
                    responses["model-usage"][0].update(currentValue=15999, limit=16000)
                    expected = 2
                else:
                    if change == "sku":
                        existing["modelDeployments"][0]["sku"]["name"] = "DataZoneStandard"
                    else:
                        existing["modelDeployments"][0]["properties"]["model"]["version"] = "previous"
                    responses["model-usage"][0]["currentValue"] = 16000
                    expected = 1
                report, _ = self.check(config, responses, existing)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["models"][0]["additionalCapacity"], expected)
                self.assertIn("MODEL_QUOTA_INSUFFICIENT", self.codes(report))

    def test_unchanged_ready_model_does_not_require_new_capacity_read(self):
        """既存配備を同じ内容で再適用するとき、追加枠の応答欠落で止めない。"""
        for response in (RuntimeError("capacity endpoint unavailable"), {"value": []}):
            with self.subTest(response=type(response).__name__):
                config, responses = fixtures()
                existing = self.allocated(config)
                responses["model-capacities"] = response
                report, runner = self.check(config, responses, existing)
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["models"][0]["additionalCapacity"], 0)
                self.assertEqual(report["models"][0]["availability"]["status"], "not-required")
                self.assertEqual(report["models"][0]["availability"]["reason"], "existing-deployment-unchanged")
                self.assertFalse(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))

    def test_changed_model_still_requires_new_capacity_read(self):
        """増減量・SKU・版・形式の変更は既存モデルの再適用として扱わない。"""
        for change in ("growth", "reduction", "sku", "version", "format"):
            with self.subTest(change=change):
                config, responses = fixtures()
                existing = self.allocated(config)
                previous = existing["modelDeployments"][0]
                if change == "growth":
                    config["services"]["modelDeployments"][0]["capacity"] = 3
                elif change == "reduction":
                    previous["sku"]["capacity"] = 3
                elif change == "sku":
                    previous["sku"]["name"] = "DataZoneStandard"
                else:
                    previous["properties"]["model"][change] = "different"
                responses["model-capacities"] = {"value": []}
                report, runner = self.check(config, responses, existing)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("MODEL_DEPLOYMENT_CAPACITY_UNVERIFIED", self.codes(report))
                self.assertTrue(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))

    def test_existing_model_must_be_successfully_provisioned_before_crediting_capacity(self):
        """作成途中・失敗・状態不明の配備で、追加容量の検査を省略しない。"""
        for state in (None, "Failed", "Creating", "Deleting"):
            with self.subTest(state=state):
                config, responses = fixtures()
                existing = self.allocated(config)
                properties = existing["modelDeployments"][0]["properties"]
                if state is None:
                    properties.pop("provisioningState")
                else:
                    properties["provisioningState"] = state
                responses["model-capacities"] = {"value": []}
                report, _ = self.check(config, responses, existing)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["models"][0]["existingCapacity"], 0)
                self.assertEqual(report["models"][0]["additionalCapacity"], 1)
                self.assertIn("MODEL_DEPLOYMENT_CAPACITY_UNVERIFIED", self.codes(report))

    def test_existing_allocations_from_other_scope_or_type_are_never_credited(self):
        for target, change in (("vm", "scope"), ("model", "scope"), ("model", "type")):
            with self.subTest(target=target, change=change):
                config, responses = fixtures()
                existing = self.allocated(config)
                item = existing["vm"] if target == "vm" else existing["modelDeployments"][0]
                if change == "scope":
                    item["id"] = item["id"].replace("rg-test-egakumi", "rg-another-product-test")
                    config["resourceGroupNames"] = {"maint": "rg-another-product-test-maint", "svc": "rg-another-product-test-svc"}
                else:
                    item["type"] = "Microsoft.Compute/virtualMachines"
                report, _ = self.check(config, responses, existing)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("EXISTING_ALLOCATION_UNVERIFIED", self.codes(report))
                self.assertEqual(report["vm"]["additionalVcpus"], 2)
                self.assertEqual(report["models"][0]["additionalCapacity"], 1)

    def test_changed_vm_size_is_checked_at_full_new_size(self):
        config, responses = fixtures()
        existing = self.allocated(config)
        existing["vm"]["properties"]["hardwareProfile"]["vmSize"] = "Standard_D4as_v6"
        responses["vm-usage"][0]["currentValue"] = 10
        report, _ = self.check(config, responses, existing)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["vm"]["additionalVcpus"], 2)
        self.assertIn("VM_QUOTA_INSUFFICIENT", self.codes(report))

    def test_zone_only_restriction_does_not_reject_regional_vm(self):
        config, responses = fixtures()
        before = copy.deepcopy(config)
        report, runner = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["vm"]["zoneOnlyRestrictions"], ["1"])
        self.assertEqual(report["vm"]["quota"][0]["requested"], 2)
        self.assertEqual(report["models"][0]["quota"]["remaining"], 16000)
        self.assertEqual(len(runner.calls), 6)
        self.assertEqual(config, before)

    def test_exact_sku_not_prefix_or_ambiguous_match(self):
        for mode in ("different", "duplicate"):
            config, responses = fixtures()
            if mode == "different":
                responses["skus"][0]["name"] = "Standard_D2as_v6_other"
            else:
                responses["skus"].append(copy.deepcopy(responses["skus"][0]))
            report, _ = self.check(config, responses)
            self.assertEqual(report["status"], "blocked")
            self.assertIn("VM_AVAILABILITY_UNVERIFIED", self.codes(report))

    def test_location_and_requested_zone_restrictions_block(self):
        for kind in ("Location", "Zone"):
            with self.subTest(kind=kind):
                config, responses = fixtures()
                if kind == "Location":
                    responses["skus"][0]["restrictions"][0]["type"] = kind
                else:
                    config["management"]["zones"] = ["1"]
                report, _ = self.check(config, responses)
                self.assertIn("VM_" + kind.upper() + "_RESTRICTED", self.codes(report))

    def test_both_family_and_total_core_quota_are_required(self):
        for index in (0, 1):
            config, responses = fixtures()
            responses["vm-usage"][index]["currentValue"] = 9
            report, _ = self.check(config, responses)
            self.assertIn("VM_QUOTA_INSUFFICIENT", self.codes(report))
        config, responses = fixtures()
        responses["vm-usage"] = responses["vm-usage"][1:]
        report, _ = self.check(config, responses)
        self.assertIn("VM_AVAILABILITY_UNVERIFIED", self.codes(report))

    def test_requested_vm_capability_must_be_verified(self):
        for key in ("DiskControllerTypes", "HyperVGenerations", "EncryptionAtHostSupported", "AcceleratedNetworkingEnabled"):
            with self.subTest(capability=key):
                config, responses = fixtures()
                for entry in responses["skus"][0]["capabilities"]:
                    if entry["name"] == key:
                        entry["value"] = "False"
                report, _ = self.check(config, responses)
                self.assertEqual(report["status"], "blocked")

    def test_standard_d2s_v5_scsi_is_verified_when_controller_metadata_is_omitted(self):
        config, responses = fixtures()
        config["management"].update(vmSize="Standard_D2s_v5", diskControllerType="SCSI")
        sku = responses["skus"][0]
        sku.update(name="Standard_D2s_v5", family="standardDSv5Family")
        responses["vm-usage"][0]["name"]["value"] = sku["family"]
        sku["capabilities"] = [entry for entry in sku["capabilities"] if entry["name"] != "DiskControllerTypes"]
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["vm"]["diskControllerSource"], "documented-standard-d2s-v5")

        config["management"]["diskControllerType"] = "NVMe"
        report, _ = self.check(config, responses)
        self.assertIn("VM_AVAILABILITY_UNVERIFIED", self.codes(report))

    def test_fixed_image_must_support_nvme_and_same_generation(self):
        for field in ("generation", "controller", "network", "version"):
            config, responses = fixtures()
            if field == "generation":
                responses["image"]["hyperVGeneration"] = "V1"
            elif field == "version":
                responses["image"]["name"] = "other-version"
            else:
                name = "DiskControllerTypes" if field == "controller" else "IsAcceleratedNetworkSupported"
                responses["image"]["features"] = [value for value in responses["image"]["features"] if value["name"] != name]
            report, _ = self.check(config, responses)
            self.assertEqual(report["status"], "blocked")

    def test_windows_os_is_required_even_when_controller_and_generation_match(self):
        for operating_system in ("Linux", "", None):
            with self.subTest(operating_system=operating_system):
                config, responses = fixtures()
                responses["image"]["osDiskImage"]["operatingSystem"] = operating_system
                report, _ = self.check(config, responses)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("IMAGE_WINDOWS_REQUIRED", self.codes(report))
        config, responses = fixtures()
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        self.assertNotIn("IMAGE_WINDOWS_REQUIRED", self.codes(report))

    def test_image_architecture_must_match_vm(self):
        config, responses = fixtures()
        responses["image"]["architecture"] = "Arm64"
        report, _ = self.check(config, responses)
        self.assertIn("IMAGE_VM_ARCHITECTURE_MISMATCH", self.codes(report))

    def test_other_windows_skus_are_not_reported_ready_for_the_management_vm(self):
        for field, value in (("publisher", "RedHat"), ("offer", "ubuntu-22_04-lts"), ("sku", "server-arm64")):
            with self.subTest(field=field):
                config, responses = fixtures()
                config["management"]["imageReference"][field] = value
                report, _ = self.check(config, responses)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("IMAGE_WINDOWS_SERVER_DESKTOP_REQUIRED", self.codes(report))

    def test_missing_windows_architecture_or_gen1_image_is_not_ready(self):
        for change in ("architecture", "generation"):
            with self.subTest(change=change):
                config, responses = fixtures()
                if change == "architecture":
                    responses["image"].pop("architecture")
                else:
                    responses["image"]["hyperVGeneration"] = "V1"
                report, _ = self.check(config, responses)
                self.assertIn("IMAGE_WINDOWS_X64_GEN2_REQUIRED", self.codes(report))

    def test_explicit_image_id_is_not_supported(self):
        config, responses = fixtures()
        config["management"]["imageReference"] = {"id": "/subscriptions/example/resourceGroups/images/providers/Microsoft.Compute/images/approved"}
        report, runner = self.check(config, responses)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("IMAGE_COMPATIBILITY_UNVERIFIED", self.codes(report))
        self.assertFalse(any(call[:4] == ["az", "vm", "image", "show"] for call in runner.calls))

    def test_latest_resolves_numerically_and_reapply_reuses_the_vm_version(self):
        config, responses = fixtures()
        allocated = self.allocated(config)
        config["management"]["imageReference"]["version"] = "latest"
        image = config["management"]["imageReference"]
        responses["image-versions"].append({**image, "sku": image["sku"] + "-smalldisk", "version": "20348.9999.9999"})
        report, runner = self.check(config, responses)
        self.assertEqual(report["vm"]["image"]["version"], "20348.1000.1024")
        self.assertTrue(any(call[:4] == ["az", "vm", "image", "list"] for call in runner.calls))
        runner = Runner(responses)
        report = capacity.verify_capacity(config, runner, existing_resources=allocated)
        self.assertEqual(report["vm"]["image"]["version"], "20348.1000.1024")
        self.assertFalse(any(call[:4] == ["az", "vm", "image", "list"] for call in runner.calls))

    def test_linux_worker_and_windows_vm_share_the_aggregate_cpu_quota(self):
        from deployment.helpers.build_worker import BUILD_WORKER_IMAGE

        config, responses = fixtures()
        runner = Runner(responses)

        def catalogue(arguments):
            if arguments[:4] == ["az", "vm", "image", "show"] and "Canonical:" in arguments[arguments.index("--urn") + 1]:
                return {**responses["image"], "name": BUILD_WORKER_IMAGE["version"],
                        "osDiskImage": {"operatingSystem": "Linux"}}
            return runner(arguments)

        report = capacity.verify_capacity(config, catalogue, check_build_worker=True)
        self.assertEqual(report["buildWorker"]["status"], "verified")
        self.assertEqual([row["requested"] for row in report["buildWorker"]["quota"]], [4, 4])
        for row in responses["vm-usage"]:
            row["limit"] = 3
        report = capacity.verify_capacity(config, catalogue, check_build_worker=True)
        self.assertEqual(report["vm"]["status"], "verified")
        self.assertEqual(report["buildWorker"]["status"], "blocked")
        self.assertIn("BUILD_WORKER_CAPACITY_INCOMPATIBLE", self.codes(report))

    def test_selected_model_version_sku_and_quota_must_match(self):
        for field in ("version", "sku", "quota"):
            with self.subTest(field=field):
                config, responses = fixtures()
                if field == "version":
                    responses["models"][0]["model"]["version"] = "different"
                elif field == "sku":
                    responses["models"][0]["model"]["skus"][0]["name"] = "DataZoneStandard"
                else:
                    responses["model-usage"][0]["currentValue"] = 16000
                report, _ = self.check(config, responses)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["models"][0]["status"], "blocked")

    def test_sku_metadata_on_outer_or_inner_model_is_supported(self):
        config, responses = fixtures()
        model = responses["models"][0]
        model["skus"] = model["model"].pop("skus")
        responses["models"].append(copy.deepcopy(model))
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        responses["models"][1]["skus"][0]["usageName"] = "OpenAI.Other.pool"
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "blocked")

    def test_model_capacity_rules_and_requested_api_capabilities(self):
        config, responses = fixtures()
        responses["models"][0]["model"]["capabilities"]["responses"] = "false"
        report, _ = self.check(config, responses)
        self.assertIn("MODEL_API_UNSUPPORTED", self.codes(report))
        config, responses = fixtures()
        responses["models"][0]["model"]["skus"][0]["capacity"] = {"minimum": 2, "maximum": 100, "step": 2}
        report, _ = self.check(config, responses)
        self.assertIn("MODEL_CAPACITY_UNSUPPORTED", self.codes(report))

    def test_catalog_mismatch_reports_model_version_or_sku_without_deploying(self):
        """一覧の不一致を提供容量不足と混同せず、設定箇所を特定できる理由を返す。"""
        cases = (("modelName", "missing-model", "model-not-listed", []),
                 ("modelVersion", "2025-04-15", "configured-version-not-listed", ["2025-04-14"]),
                 ("skuName", "DataZoneStandard", "configured-sku-not-listed", ["2025-04-14"]))
        for field, value, reason, versions in cases:
            with self.subTest(field=field):
                config, responses = fixtures()
                config["services"]["modelDeployments"][0][field] = value
                report, runner = self.check(config, responses)
                self.assertEqual(report["status"], "blocked")
                self.assertIn("MODEL_AVAILABILITY_UNVERIFIED", self.codes(report))
                self.assertEqual(report["models"][0]["catalog"],
                                 {"status": "unmatched", "reason": reason, "availableVersions": versions})
                self.assertEqual(report["models"][0]["availability"]["status"], "unverified")
                self.assertFalse(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls))

    def test_null_bounds_do_not_turn_suggested_default_into_a_minimum(self):
        config, responses = fixtures()
        limits = responses["models"][0]["model"]["skus"][0]["capacity"]
        limits.update(minimum=None, step=None, allowedValues=None, default=10, maximum=1000000)
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        rules = report["models"][0]["capacityRules"]
        self.assertEqual(rules["status"], "partial")
        self.assertEqual(rules["default"], 10)
        self.assertIsNone(rules["minimum"])
        self.assertIsNone(rules["step"])
        self.assertEqual(rules["notProvided"], ["minimum", "step"])
        self.assertFalse(rules["stepAlignmentVerified"])
        self.assertTrue(rules["sufficient"])

    def test_router_selects_only_inference_quota_for_initial_and_existing_deployments(self):
        config, responses = fixtures()
        router = "model-router"
        deployment = config["services"]["modelDeployments"][0]
        deployment.update(name=router, modelName=router)
        constraints = config["apiDefinitions"][0]["authorization"]["operationConstraints"]
        constraints["chat"]["allowedModels"] = [router]
        existing = self.allocated(config)
        existing["modelDeployments"][0]["sku"]["capacity"] = 7
        automatic_model(config)
        inference = "OpenAI.GlobalStandard.ModelRouter"
        finetune = inference + "-finetune"
        metadata = responses["models"][0]["model"]
        base = {**metadata["skus"][0], "usageName": inference, "capacity": {"minimum": 2, "maximum": 100, "step": 1}}
        metadata.update(name=router, capabilities={"chatCompletion": "true"}, skus=[
            {**base, "usageName": finetune, "capacity": {"minimum": 100, "maximum": 100, "step": 1}}, base,
        ])
        responses["model-capacities"]["value"][0]["properties"]["model"]["name"] = router
        responses["model-usage"] = [
            {"name": {"value": finetune}, "currentValue": 100, "limit": 100},
            {"name": {"value": inference}, "currentValue": 0, "limit": 10},
        ]
        for action, allocations, requested, effective in (("create", None, 2, 2), ("preserve", existing, 0, 7)):
            with self.subTest(action=action):
                report, runner = self.check(config, responses, allocations, initialize_models=True)
                self.assertEqual(report["status"], "verified")
                row = report["models"][0]
                self.assertEqual((row["action"], row["usageName"], row["quota"]["requested"]), (action, inference, requested))
                resolved = report["resolvedModelDeployments"][0]
                self.assertEqual((resolved["quotaUsageName"], resolved["capacity"]), (inference, effective))
                self.assertEqual(report["modelDeploymentsToCreate"], [resolved] if action == "create" else [])
                self.assertEqual(any(call[:4] == ["az", "rest", "--method", "get"] for call in runner.calls), action == "create")

        alternate_inference = inference + "-alternative"
        metadata["skus"].append({**base, "usageName": alternate_inference})
        responses["model-usage"].append({"name": {"value": alternate_inference}, "currentValue": 0, "limit": 10})
        report, _ = self.check(config, responses, initialize_models=True)
        self.assertEqual(report["status"], "blocked")
        self.assertIn("MODEL_QUOTA_USAGE_AMBIGUOUS", self.codes(report))
        self.assertEqual(report["models"][0]["quota"]["candidates"], [inference, alternate_inference])
        self.assertNotIn("modelDeploymentsToCreate", report)

    def test_explicit_quota_usage_selects_one_of_multiple_inference_pools(self):
        config, responses = fixtures()
        metadata = responses["models"][0]["model"]
        base = metadata["skus"][0]
        metadata["skus"].append({**base, "usageName": base["usageName"] + "-alternative"})
        responses["models"].append(copy.deepcopy(responses["models"][0]))
        responses["models"][1]["kind"] = "OpenAI"
        report, _ = self.check(config, responses)
        self.assertEqual(report["models"][0]["quota"]["status"], "ambiguous")
        self.assertEqual(report["models"][0]["availability"]["status"], "verified")
        self.assertIn("MODEL_QUOTA_USAGE_AMBIGUOUS", self.codes(report))
        config["services"]["modelDeployments"][0]["quotaUsageName"] = base["usageName"]
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["models"][0]["usageName"], base["usageName"])
        self.assertEqual(report["models"][0]["quota"]["status"], "verified")

    def test_explicit_usage_must_exist_and_same_usage_metadata_must_agree(self):
        config, responses = fixtures()
        deployment = config["services"]["modelDeployments"][0]
        deployment["quotaUsageName"] = "OpenAI.Other.pool"
        report, _ = self.check(config, responses)
        self.assertIn("MODEL_QUOTA_USAGE_NOT_FOUND", self.codes(report))
        self.assertEqual(report["models"][0]["availability"]["status"], "verified")
        deployment["quotaUsageName"] = responses["models"][0]["model"]["skus"][0]["usageName"]
        responses["models"].append(copy.deepcopy(responses["models"][0]))
        responses["models"][1]["model"]["skus"][0]["capacity"]["maximum"] = 100
        report, _ = self.check(config, responses)
        self.assertIn("MODEL_CAPACITY_METADATA_CONFLICT", self.codes(report))

    def test_null_and_omitted_capacity_metadata_merge_and_allowed_values_are_checked(self):
        config, responses = fixtures()
        responses["models"][0]["model"]["skus"][0]["capacity"] = {"maximum": 100, "minimum": None, "step": None}
        responses["models"].append(copy.deepcopy(responses["models"][0]))
        responses["models"][1]["model"]["skus"][0]["capacity"] = {"maximum": 100}
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "verified")
        for item in responses["models"]:
            item["model"]["skus"][0]["capacity"]["allowedValues"] = [2, 4, 8]
        report, _ = self.check(config, responses)
        self.assertIn("MODEL_CAPACITY_UNSUPPORTED", self.codes(report))

    def test_model_pool_capacity_is_separate_from_quota_and_finetune_pool(self):
        config, responses = fixtures()
        responses["model-capacities"]["value"][0]["properties"].update(availableCapacity=0, availableFinetuneCapacity=500)
        report, _ = self.check(config, responses)
        self.assertEqual(report["models"][0]["capability"]["status"], "verified")
        self.assertEqual(report["models"][0]["quota"]["status"], "verified")
        self.assertEqual(report["models"][0]["availability"]["status"], "insufficient")
        self.assertIn("MODEL_DEPLOYMENT_CAPACITY_INSUFFICIENT", self.codes(report))
        responses["model-capacities"]["value"][0]["location"] = "westus"
        report, _ = self.check(config, responses)
        self.assertIn("MODEL_DEPLOYMENT_CAPACITY_UNVERIFIED", self.codes(report))

    def test_missing_quota_read_does_not_erase_verified_availability(self):
        config, responses = fixtures()
        responses["model-usage"] = RuntimeError("SENTINEL_TOKEN_ERROR_RAW")
        report, _ = self.check(config, responses)
        self.assertEqual(report["models"][0]["capability"]["status"], "verified")
        self.assertEqual(report["models"][0]["quota"]["status"], "unverified")
        self.assertEqual(report["models"][0]["availability"]["status"], "verified")
        self.assertIn("MODEL_QUOTA_UNVERIFIED", self.codes(report))
        self.assertNotIn("SENTINEL", json.dumps(report))

    def test_requested_models_sharing_quota_are_summed(self):
        config, responses = fixtures()
        config["services"]["modelDeployments"].append(dict(config["services"]["modelDeployments"][0], name="gpt-other", modelName="gpt-other"))
        responses["models"].append(copy.deepcopy(responses["models"][0]))
        responses["models"][1]["model"]["name"] = "gpt-other"
        responses["model-usage"][0]["limit"] = 1
        report, _ = self.check(config, responses)
        self.assertTrue(all(value["quota"]["requested"] == 2 for value in report["models"]))
        self.assertTrue(all(value["status"] == "blocked" for value in report["models"]))

    def test_unavailable_or_malformed_read_never_succeeds_or_leaks_error(self):
        for key in ("skus", "vm-usage", "image", "models", "model-usage", "model-capacities"):
            with self.subTest(command=key):
                config, responses = fixtures()
                responses[key] = RuntimeError("SENTINEL_TOKEN_ERROR_RAW")
                report, _ = self.check(config, responses)
                self.assertEqual(report["status"], "blocked")
                self.assertNotIn("SENTINEL", json.dumps(report))
        config, responses = fixtures()
        responses["model-usage"][0]["currentValue"] = "nan"
        report, _ = self.check(config, responses)
        self.assertEqual(report["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
