"""個別配備の公開候補は選択中の Foundry の照会結果から決める。"""
import copy
import unittest
from unittest.mock import Mock

from deployment.helpers.cleanup import AI_ACCOUNT_API
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS, foundry_account_ids, model_account
from deployment.helpers.foundry_receipt import current_foundry_receipt, missing_foundry_inventory, publication_inventory


def candidate(name, key="foundryLanguage"):
    return {"name": name, "foundry": key, "modelName": name, "modelFormat": "OpenAI",
            "versionUpgradeOption": "NoAutoUpgrade", "capacity": 1}


def deployment(account, name):
    return {"name": name, "id": account + "/deployments/" + name,
            "type": "Microsoft.CognitiveServices/accounts/deployments",
            "sku": {"name": "GlobalStandard", "capacity": 5},
            "properties": {"provisioningState": "Succeeded", "versionUpgradeOption": "NoAutoUpgrade",
                           "model": {"name": name, "format": "OpenAI", "version": "2"}}}


class CurrentFoundryTests(unittest.TestCase):
    def setUp(self):
        self.models = [candidate("speech", "foundryAudio"), candidate("text"), candidate("missing")]
        self.config = {"subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "tenantId": "<ENTRA_TENANT_ID>",
                       "resourceStem": "test-sample", "environmentName": "test", "productName": "sample",
                       "capacityProfile": "small", "services": {"modelDeployments": self.models},
                       "foundryLocations": {**dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "eastus2"),
                                            "foundryAudio": "japaneast"}}
        self.accounts = foundry_account_ids(self.config)
        self.state = {key: self.config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile")}
        self.state.update(serviceResourceIds=self.accounts.copy(), serviceLocations=self.config["foundryLocations"].copy())
        self.routes = {}
        self.pages = {}
        self.parents = {}
        self.suffix = "?api-version=" + AI_ACCOUNT_API
        for key, account in self.accounts.items():
            parent = {"id": account.upper(), "type": "Microsoft.CognitiveServices/accounts",
                      "kind": "AIServices", "sku": {"name": "S0"}, "tags": {"azd-product": "sample", "azd-env-name": "test"},
                      "properties": {"provisioningState": "Succeeded"},
                      "location": "Japan East" if key == "foundryAudio" else "East US 2"}
            page = {"value": [deployment(account, m["name"]) for m in self.models[:2] if model_account(m) == key]}
            self.parents[key] = parent
            self.pages[key] = page
            self.routes[account + self.suffix] = {"statusCode": 200, "body": parent}
            self.routes[account + "/deployments" + self.suffix] = {"statusCode": 200, "body": page}
        self.arm = Mock()
        self.arm.request.side_effect = lambda method, path, **kwargs: self.routes[path]

    def resolve(self):
        return current_foundry_receipt(self.config, self.state, self.arm)

    def test_reads_all_pages_and_ignores_stale_records_and_unrelated_deployments(self):
        account = self.accounts["foundryLanguage"]
        page = self.pages["foundryLanguage"]
        next_path = account + "/deployments" + self.suffix + "&$skiptoken=synthetic"
        self.routes[next_path] = {"statusCode": 200, "body": page.copy()}
        page.update(value=[deployment(account, "manual")], nextLink="https://management.azure.com" + next_path)
        self.pages["foundryWorkflow"]["value"].append(deployment(self.accounts["foundryWorkflow"], "missing"))
        self.state["foundryModels"] = [{"name": "retired"}]
        original = copy.deepcopy((self.config, self.state))
        receipt = self.resolve()
        self.assertEqual(publication_inventory(self.config, self.state, receipt), {
            "foundryModels": [{**model, "modelVersion": "2", "skuName": "GlobalStandard", "capacity": 5}
                              for model in self.models[:2]],
            "skippedFoundryModels": [{"name": "missing", "reason": "model-not-listed"}]})
        self.assertEqual((self.config, self.state), original)
        self.assertCountEqual([call.args for call in self.arm.request.call_args_list],
                              [("GET", path) for path in self.routes])

    def test_concrete_configuration_does_not_need_online_resolution(self):
        for model in self.models:
            model.update(skuName="Standard", modelVersion="1")
        self.assertFalse(missing_foundry_inventory(self.config, self.state, None))
        self.assertIsNone(self.resolve())
        self.arm.request.assert_not_called()

    def test_local_plan_only_fills_absent_inventory(self):
        self.assertTrue(missing_foundry_inventory(self.config, self.state, None))
        self.assertFalse(missing_foundry_inventory(self.config, self.state, {}))
        for models in ([], None, [{"name": "unverified"}]):
            with self.subTest(models=models):
                state = {**self.state, "foundryModels": models}
                self.assertFalse(missing_foundry_inventory(self.config, state, None))
        for state in ([], {**self.state, "skippedFoundryModels": []}):
            with self.subTest(state=state), self.assertRaises(ValueError):
                missing_foundry_inventory(self.config, state, None)

    def test_foundation_scope_must_match_before_any_request(self):
        for key, value in (("tenantId", "<OTHER_TENANT_ID>"), ("capacityProfile", "other"),
                           ("serviceResourceIds", {}), ("serviceLocations", dict.fromkeys(FOUNDRY_ACCOUNT_KEYS, "westus"))):
            with self.subTest(key=key), self.assertRaises(ValueError):
                current_foundry_receipt(self.config, {**self.state, key: value}, self.arm)
        self.arm.request.assert_not_called()

    def test_rejects_unverified_parent_before_reading_children(self):
        path = self.accounts["foundryLanguage"] + self.suffix
        for change in ({"id": "other"}, {"type": "other"}, {"kind": "other"}, {"tags": {}},
                       {"sku": None}, {"location": "westus"}, {"properties": {"provisioningState": "Updating"}}):
            self.arm.reset_mock()
            self.routes[path]["body"] = {**self.parents["foundryLanguage"], **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.resolve()
            self.arm.request.assert_called_once_with("GET", path)

    def test_failed_reads_and_ambiguous_children_are_not_treated_as_missing(self):
        self.state["foundryModels"] = []
        path = self.accounts["foundryLanguage"]
        listing = path + "/deployments" + self.suffix
        row = self.pages["foundryLanguage"]["value"][0]
        foreign = deployment(self.accounts["foundryAudio"], "text")
        for target, result in ((path + self.suffix, {"statusCode": 404}), (listing, {"statusCode": 403}),
                               (listing, {"statusCode": 200, "body": {}}),
                               (listing, {"statusCode": 200, "body": {"value": [row, row]}}),
                               (listing, {"statusCode": 200, "body": {"value": [foreign]}})):
            original = self.routes[target]
            self.routes[target] = result
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.resolve()
            self.routes[target] = original

    def test_current_candidate_must_have_matching_metadata_and_be_ready(self):
        page = self.pages["foundryLanguage"]
        row = page["value"][0]
        props = row["properties"]
        for change in ({"sku": None}, {"sku": {**row["sku"], "capacity": True}},
                       {"sku": {**row["sku"], "name": "other"}},
                       {"properties": {**props, "provisioningState": "Creating"}},
                       {"properties": {**props, "versionUpgradeOption": "other"}},
                       {"properties": {**props, "model": {**props["model"], "name": "other"}}},
                       {"properties": {**props, "model": {**props["model"], "version": "latest"}}}):
            page["value"] = [{**row, **change}]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.resolve()
