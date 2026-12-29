"""Exercise the Foundry entry point with synthetic catalog, quota and ARM responses."""
from copy import deepcopy
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from apps.foundry import deploy
from deployment.helpers.foundry_accounts import FOUNDRY_DEPLOYMENT_LIMIT, foundry_account_ids, published_foundry_models
from deployment.helpers.foundry_receipt import publication_inventory
from deployment.helpers.private_permissions import protect_new_path
from operations.common import OperationError
from tests.deployment.test_capacity import Runner, automatic_model, fixtures


class FoundryDeploymentTests(unittest.TestCase):
    def setUp(self):
        if os.name == "nt":
            self.enterContext(patch("deployment.helpers.private_permissions._windows_owner_acl"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        config, self.responses = fixtures()
        config.update(tenantId="22222222-2222-2222-2222-222222222222", resourceStem="test-egakumi",
                      capacityProfile="dev")
        self.candidate = automatic_model(config)
        config["services"]["modelDeployments"].append({**self.candidate, "name": "shared-new",
                                                       "foundry": "foundryAudio"})
        self.accounts = foundry_account_ids(config)
        self.config = config
        state = {**config, "serviceResourceIds": self.accounts,
                 "serviceLocations": dict.fromkeys(self.accounts, "eastus2")}
        self.existing = self.accounts["foundryLanguage"] + "/deployments/" + self.candidate["name"]
        self.new = self.accounts["foundryAudio"] + "/deployments/shared-new"
        self.resources = {self.existing: {
            "id": self.existing, "type": deploy.model.TYPE, "name": self.candidate["name"],
            "sku": {"name": "GlobalStandard", "capacity": 3}, "etag": '"fixture"',
            "properties": {"provisioningState": "Succeeded", "raiPolicyName": "fixture-filter",
                           "versionUpgradeOption": "NoAutoUpgrade",
                           "model": {"format": "OpenAI", "name": "gpt-4.1-mini", "version": "2025-04-14"}},
        }}
        self.responses["model-usage"][0].update(currentValue=3, limit=10)
        self.records, self.writes, self.saved = [], [], []
        self.context = SimpleNamespace(
            config=config, state=state, service_id=self.accounts.__getitem__, verify_resource=self.verify_resource,
            request=self.request, transport=SimpleNamespace(request=self.collection),
            workspace=deploy.LocalPaths(root, config["environmentName"]), record=self.record, save_private=self.save,
        )

    def verify_resource(self, resource_id, api, *, expected_type):
        self.assertIn(resource_id, self.accounts.values())
        return {"id": resource_id, "type": expected_type, "location": "East US 2",
                "tags": {"azd-product": "egakumi", "azd-env-name": "test"}, "kind": "AIServices", "sku": {"name": "S0"},
                "properties": {"provisioningState": "Succeeded"}}

    def collection(self, method, path, **_):
        self.assertEqual(method, "GET")
        parent, _, query = path.partition("/deployments?")
        self.assertIn(parent, self.accounts.values())
        self.assertEqual(query, "api-version=" + deploy.model.API)
        return {"statusCode": 200, "body": {"value": [
            deepcopy(resource) for key, resource in self.resources.items() if key.startswith(parent + "/deployments/")
        ]}}

    def request(self, method, resource_id, api, *, body=None, headers=None):
        self.assertEqual(api, deploy.model.API)
        if method == "GET":
            current = self.resources.get(resource_id)
            return {"statusCode": 200 if current is not None else 404, "body": deepcopy(current)}
        self.writes.append((method, resource_id, deepcopy(body), headers))
        if method == "PUT":
            self.resources[resource_id] = {"id": resource_id, "type": deploy.model.TYPE,
                                           "name": resource_id.rsplit("/", 1)[1], **deepcopy(body)}
        elif method == "PATCH":
            self.resources[resource_id]["sku"] = deepcopy(body["sku"])
        else:
            self.fail(method)
        self.resources[resource_id]["properties"]["provisioningState"] = "Succeeded"
        return {"statusCode": 200}

    def record(self, kind, payload):
        self.records.append((kind, deepcopy(payload)))

    def save(self, path, value, *, overwrite):
        self.assertTrue(overwrite)
        self.saved.append((path, deepcopy(value)))

    def add_catalog_model(self, name, *, lifecycle="GenerallyAvailable"):
        self.config["services"]["modelDeployments"].append({
            **self.candidate, "name": name, "modelName": name, "foundry": "foundryCreative",
        })
        catalog = deepcopy(self.responses["models"][0])
        catalog["model"].update(name=name, lifecycleStatus=lifecycle)
        catalog["model"]["skus"][0]["usageName"] = name
        self.responses["models"].append(catalog)
        self.responses["model-usage"].append({"name": {"value": name}, "currentValue": 0, "limit": 5})
        reported = deepcopy(self.responses["model-capacities"]["value"][0])
        reported["properties"]["model"]["name"] = name
        self.responses["model-capacities"]["value"].append(reported)
        return self.accounts["foundryCreative"] + "/deployments/" + name

    def apply(self, runner=None):
        return deploy.deploy(self.context, apply=True, run_json=runner or Runner(self.responses))

    def assert_inventory(self, expected_models, expected_skipped):
        self.assertEqual(len(self.saved), 1)
        path, receipt = self.saved[0]
        self.assertEqual(path.name, "foundry-deployment.json")
        self.assertEqual(receipt["status"], "deployed")
        self.assertCountEqual(receipt["skippedFoundryModels"], [
            {"name": name, "reason": reason} for name, reason in expected_skipped.items()
        ])
        inventory = publication_inventory(self.config, self.context.state, receipt)
        self.assertEqual({row["name"]: row["capacity"] for row in published_foundry_models(self.config, inventory)},
                         expected_models)

    def test_plan_writes_no_azure_resources_then_apply_creates_and_patches(self):
        runner = Runner(self.responses)
        result = deploy.deploy(self.context, run_json=runner)
        self.assertEqual(result, {"status": "planned", "created": 1, "increased": 1, "unchanged": 0, "skipped": 0})
        self.assertFalse(self.writes)
        self.assertFalse(self.saved)
        result = self.apply(runner)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual([(verb, model_id, payload["sku"]["capacity"], condition)
                          for verb, model_id, payload, condition in self.writes],
                         [("PUT", self.new, 1, {"If-None-Match": "*"}),
                          ("PATCH", self.existing, 9, {"If-Match": '"fixture"'})])
        self.assertEqual(set(self.writes[1][2]), {"sku"})
        self.assertEqual(self.resources[self.existing]["properties"]["raiPolicyName"], "fixture-filter")
        self.assertEqual(self.saved[0][0].name, "foundry-deployment.json")
        self.assertEqual([row["capacity"] for row in self.saved[0][1]["foundryModels"]], [9, 1])
        self.responses["model-usage"][0]["currentValue"] = 10
        result = self.apply(runner)
        self.assertEqual(result["unchanged"], 2)
        self.assertEqual(len(self.writes), 2)

        receipt = deepcopy(self.saved[0][1])
        self.assertEqual(receipt.pop("foundryLocations"), dict.fromkeys(self.accounts, "eastus2"))
        receipt["foundryLocation"] = "eastus2"
        inventory = publication_inventory(self.config, self.context.state, receipt)
        self.assertEqual(inventory["foundryModels"], receipt["foundryModels"])

    def test_cli_uses_current_ownership_scope_without_saved_foundation(self):
        workspace = self.context.workspace
        workspace.ensure()
        workspace.params.touch()
        protect_new_path(workspace.params)
        self.config["services"]["apimInstanceId"] = "abc123"
        self.config["resourceGroupNames"] = {key: "rg-test-egakumi-" + key for key in ("svc", "id", "monitor", "maint", "nw")}
        with patch.dict(os.environ, {"AZURE_ENV_NAME": "test"}, clear=True), \
                patch("operations.common.load_configuration", return_value=self.config), \
                patch("operations.common.ArmTransport") as transport, patch.object(deploy, "azure_preflight"), \
                patch.object(deploy, "deploy", return_value={"status": "deployed"}) as apply, \
                patch("sys.stdout", new=io.StringIO()):
            self.assertEqual(deploy.main(["--runtime-root", str(workspace.repository), "--environment", "test", "--apply"]), 0)
        self.assertFalse((workspace.state / "latest.json").exists())
        current = apply.call_args.args[0]
        self.assertTrue(apply.call_args.kwargs["apply"])
        self.assertIs(current.transport, transport.return_value)
        self.assertEqual({key: current.service_id(key) for key in self.accounts}, self.accounts)

    def test_apply_verifies_receipt_destination_but_does_not_consume_old_contents(self):
        workspace = self.context.workspace
        workspace.ensure()
        receipt = workspace.state / "foundry-deployment.json"
        receipt.touch()
        protect_new_path(receipt)
        receipt.write_text("{", encoding="utf-8")
        with patch.object(deploy, "check_private_permissions", side_effect=ValueError("unsafe")) as check:
            with self.assertRaisesRegex(ValueError, "unsafe"):
                self.apply()
            check.assert_called_once_with(receipt)
        self.assertFalse(self.writes)
        self.assertFalse(self.saved)
        self.assertEqual(self.apply()["status"], "deployed")
        self.assertEqual(self.saved[0][0], receipt)

    def test_foreign_foundry_account_stops_before_writes(self):
        def foreign(*args, **kwargs):
            return {**self.verify_resource(*args, **kwargs), "tags": {}}

        self.context.verify_resource = foreign
        with self.assertRaisesRegex(OperationError, "ownership"):
            self.apply()
        self.assertFalse(self.writes)
        self.assertFalse(self.saved)

    def test_apply_uses_each_accounts_catalog_quota_and_physical_capacity_region(self):
        self.config["foundryLocations"]["foundryLanguage"] = "japaneast"
        locations = {**dict.fromkeys(self.accounts, "eastus2"), "foundryLanguage": "japaneast"}
        self.context.state["serviceLocations"] = locations

        def verify_regional_account(resource_id, api, *, expected_type):
            resource = self.verify_resource(resource_id, api, expected_type=expected_type)
            if resource_id == self.accounts["foundryLanguage"]:
                resource["location"] = "Japan East"
            return resource

        self.context.verify_resource = verify_regional_account
        japan = deepcopy(self.responses)
        japan["model-usage"][0].update(currentValue=3, limit=8)
        us = deepcopy(self.responses)
        us["model-usage"][0].update(currentValue=0, limit=9)
        us["models"][0]["model"]["skus"][0]["capacity"]["maximum"] = 5

        japan_capacity = deepcopy(self.responses["model-capacities"]["value"][0])
        japan_capacity["location"] = "japaneast"
        japan_capacity["properties"]["availableCapacity"] = 2
        us_capacity = deepcopy(self.responses["model-capacities"]["value"][0])
        us_capacity["properties"]["availableCapacity"] = 7
        capacity_runner = Runner({"model-capacities": {"value": [us_capacity, japan_capacity]}})
        region_runners = {"japaneast": Runner(japan), "eastus2": Runner(us)}

        def regional_read(command):
            if command[:2] == ["az", "cognitiveservices"]:
                region = command[command.index("--location") + 1]
                runner = region_runners[region]
                if region == "eastus2" and command[2] == "usage" and any(call[2] == "usage" for call in runner.calls):
                    us["model-usage"][0]["limit"] = 4
                return runner(command)
            return capacity_runner(command)

        result = self.apply(regional_read)

        self.assertEqual(result, {"status": "deployed", "created": 1, "increased": 1, "unchanged": 0, "skipped": 0})
        planned = next(record for _, record in self.records if record["status"] == "planned")
        self.assertCountEqual(planned["changes"], [
            {"name": self.candidate["name"], "fromCapacity": 3, "toCapacity": 5},
            {"name": "shared-new", "fromCapacity": 0, "toCapacity": 5},
        ])
        self.assertEqual([(method, target, payload["sku"]["capacity"]) for method, target, payload, _ in self.writes],
                         [("PUT", self.new, 4), ("PATCH", self.existing, 5)])
        for region, runner in region_runners.items():
            with self.subTest(region=region):
                self.assertCountEqual([command[2] for command in runner.calls], ["model", "usage", "usage"])
        self.assertEqual(len(capacity_runner.calls), 3)
        self.assert_inventory({self.candidate["name"]: 5, "shared-new": 4}, {})
        receipt = self.saved[0][1]
        self.assertEqual(receipt["foundryLocations"], locations)

        mismatched = {**receipt, "foundryLocations": {**locations, "foundryLanguage": "eastus2"}}
        with self.assertRaisesRegex(ValueError, "does not match the selected foundation accounts"):
            publication_inventory(self.config, self.context.state, mismatched)

        legacy_receipt = deepcopy(receipt)
        legacy_receipt.pop("foundryLocations")
        legacy_receipt["foundryLocation"] = "eastus2"
        with self.assertRaisesRegex(ValueError, "does not match the selected foundation accounts"):
            publication_inventory(self.config, self.context.state, legacy_receipt)

    def test_missing_quota_and_preview_are_skipped_while_other_models_deploy(self):
        other = self.add_catalog_model("valid-new")
        self.add_catalog_model("preview-new", lifecycle="Preview")
        self.responses["model-usage"].pop(0)

        plan = deploy.deploy(self.context, run_json=Runner(self.responses))
        self.assertEqual(plan, {"status": "planned", "created": 1, "increased": 0, "unchanged": 1, "skipped": 2})
        self.assertFalse(self.writes)
        self.assertFalse(self.saved)

        result = self.apply()
        self.assertEqual(result, {**plan, "status": "deployed"})
        self.assertEqual([(method, target) for method, target, _, _ in self.writes], [("PUT", other)])
        self.assert_inventory({self.candidate["name"]: 3, "valid-new": 5},
                              {"shared-new": "quota-unverified", "preview-new": "no-ga-version"})

    def test_existing_lifecycle_decides_publication_without_changing_the_live_deployment(self):
        other = self.add_catalog_model("valid-new")
        catalog = self.responses["models"][0]["model"]
        prior = deepcopy(self.resources[self.existing])
        situations = (("Deprecating", "2099-01-01T00:00:00Z", True),
                      ("Legacy", "2099-01-01T00:00:00Z", True),
                      ("Deprecating", "2000-01-01T00:00:00Z", False),
                      ("Preview", None, False))
        for lifecycle, inference_deadline, publish_existing in situations:
            with self.subTest(lifecycle=lifecycle, deadline=inference_deadline):
                catalog.update(lifecycleStatus=lifecycle, deprecation={"inference": inference_deadline})
                self.resources.pop(other, None)
                self.writes.clear()
                self.saved.clear()

                result = self.apply()

                existing = self.candidate["name"]
                models, skipped = {"valid-new": 5}, {"shared-new": "no-ga-version"}
                if publish_existing:
                    models[existing] = 3
                    self.assertEqual(self.records[-1][1]["retainedModels"], [
                        {"name": existing, "reason": "existing-version-not-ga"}
                    ])
                else:
                    skipped[existing] = "no-ga-version"
                self.assertEqual(result, {"status": "deployed", "created": 1, "increased": 0,
                                          "unchanged": int(publish_existing), "skipped": len(skipped)})
                self.assertEqual([(method, target) for method, target, _, _ in self.writes], [("PUT", other)])
                self.assertEqual(self.resources[self.existing], prior)
                self.assert_inventory(models, skipped)

    def test_current_usage_at_or_above_limit_keeps_existing_and_skips_new(self):
        for used in (10, 12):
            with self.subTest(current_usage=used):
                self.responses["model-usage"][0]["currentValue"] = used
                self.saved.clear()
                result = self.apply()
                self.assertEqual(result, {"status": "deployed", "created": 0, "increased": 0,
                                          "unchanged": 1, "skipped": 1})
                self.assertFalse(self.writes)
                self.assert_inventory({self.candidate["name"]: 3}, {"shared-new": "insufficient-quota"})

    def test_missing_or_zero_physical_capacity_keeps_existing_and_skips_new(self):
        available = self.responses["model-capacities"]["value"][0]
        for amount, reason in ((None, "deployment-capacity-unverified"), (0, "insufficient-deployment-capacity")):
            with self.subTest(available=amount):
                self.responses["model-capacities"]["value"] = [] if amount is None else [available]
                available["properties"]["availableCapacity"] = amount
                self.saved.clear()
                result = self.apply()
                self.assertEqual(result, {"status": "deployed", "created": 0, "increased": 0,
                                          "unchanged": 1, "skipped": 1})
                self.assertFalse(self.writes)
                self.assert_inventory({self.candidate["name"]: 3}, {"shared-new": reason})

    def test_unmanaged_deployments_count_toward_slots_and_remain_untouched(self):
        unmanaged = {}
        for index in range(FOUNDRY_DEPLOYMENT_LIMIT):
            name = f"fixture-manual-{index:02d}"
            target = self.accounts["foundryAudio"] + "/deployments/" + name
            row = deepcopy(self.resources[self.existing])
            row.update(id=target, name=name)
            row["sku"]["capacity"] = 1
            unmanaged[target] = row
        self.resources.update(deepcopy(unmanaged))
        used = FOUNDRY_DEPLOYMENT_LIMIT + 3
        self.responses["model-usage"][0].update(currentValue=used, limit=used + 5)

        result = self.apply()

        self.assertEqual(result, {"status": "deployed", "created": 0, "increased": 1, "unchanged": 0, "skipped": 1})
        self.assertEqual([(method, target, body["sku"]["capacity"]) for method, target, body, _ in self.writes],
                         [("PATCH", self.existing, 8)])
        self.assertEqual({key: self.resources[key] for key in unmanaged}, unmanaged)
        self.assert_inventory({self.candidate["name"]: 8}, {"shared-new": "deployment-limit-reached"})

    def test_lost_fresh_quota_keeps_existing_and_publishes_the_created_model(self):
        runner = Runner(self.responses)

        def refresh(command):
            if len(self.writes) == 1:
                self.responses["model-usage"][0]["currentValue"] = 10
            return runner(command)

        result = self.apply(refresh)

        self.assertEqual(result, {"status": "deployed", "created": 1, "increased": 0, "unchanged": 1, "skipped": 0})
        self.assertEqual([method for method, _, _, _ in self.writes], ["PUT"])
        self.assert_inventory({self.candidate["name"]: 3, "shared-new": 1}, {})

    def test_lower_fresh_quota_still_increases_existing_by_the_available_amount(self):
        runner = Runner(self.responses)

        def refresh(command):
            if self.writes:
                self.responses["model-usage"][0]["currentValue"] = 8
            return runner(command)

        result = self.apply(refresh)

        self.assertEqual(result, {"status": "deployed", "created": 1, "increased": 1, "unchanged": 0, "skipped": 0})
        self.assertEqual([(method, target, body["sku"]["capacity"]) for method, target, body, _ in self.writes],
                         [("PUT", self.new, 1), ("PATCH", self.existing, 5)])
        self.assert_inventory({self.candidate["name"]: 5, "shared-new": 1}, {})

    def test_lost_fresh_quota_skips_new_without_blocking_an_independent_create(self):
        other = self.add_catalog_model("valid-new")
        runner = Runner(self.responses)
        quota_queries = 0

        def refresh(command):
            nonlocal quota_queries
            if command[:4] == ["az", "cognitiveservices", "usage", "list"]:
                quota_queries += 1
                if quota_queries > 1:
                    self.responses["model-usage"][0]["currentValue"] = 10
            return runner(command)

        result = self.apply(refresh)

        self.assertEqual(result, {"status": "deployed", "created": 1, "increased": 0, "unchanged": 1, "skipped": 1})
        self.assertEqual([(method, target) for method, target, _, _ in self.writes], [("PUT", other)])
        self.assert_inventory({self.candidate["name"]: 3, "valid-new": 5}, {"shared-new": "insufficient-quota"})

    def test_changed_identity_or_pending_child_halts_without_saving_a_receipt(self):
        for change in ({"model": {"name": "fixture-other-model"}}, {"provisioningState": "Creating"}):
            with self.subTest(change=change):
                self.writes.clear()
                self.resources.pop(self.new, None)

                def changed_request(method, target, api, **options):
                    response = self.request(method, target, api, **options)
                    if method == "GET" and target == self.existing:
                        response["body"]["properties"].update(change)
                    return response

                self.context.request = changed_request
                with self.assertRaises(OperationError):
                    self.apply()
                self.assertNotIn(self.existing, [target for _, target, _, _ in self.writes])
                self.assertFalse(self.saved)

    def test_known_inactive_version_does_not_hide_a_preexisting_identity_or_readiness_issue(self):
        self.responses["models"][0]["model"]["lifecycleStatus"] = "Preview"
        self.add_catalog_model("valid-new")
        prior = deepcopy(self.resources[self.existing])
        for change in ({"model": {"name": "fixture-other-model"}}, {"provisioningState": "Creating"}):
            with self.subTest(change=change):
                self.resources[self.existing] = deepcopy(prior)
                self.resources[self.existing]["properties"].update(change)
                with self.assertRaises(OperationError):
                    self.apply()
                self.assertFalse(self.writes)
                self.assertFalse(self.saved)

    def test_foundation_account_mismatch_is_rejected_before_quota_queries(self):
        self.context.state["serviceLocations"] = dict.fromkeys(self.accounts, "westus")
        runner = Runner(self.responses)
        with self.assertRaisesRegex(OperationError, "differs from"):
            deploy.deploy(self.context, run_json=runner)
        self.assertFalse(runner.calls)
        self.assertFalse(self.writes)
