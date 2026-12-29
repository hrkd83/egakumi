"""監査先の配備履歴に依存せず、現在の保存先と保持を確認する読取専用の合成試験。"""
import copy
import unittest
from unittest.mock import Mock

from deployment import lifecycle
from deployment.helpers import log_privacy
from tests.support.lifecycle_fixtures import LifecycleFixture, response_policy


class MonitoringCheckpointTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        config = self.config
        config["monitoring"]["auditImmutabilityMode"] = "Unlocked"
        ids = self.ids = log_privacy.resource_ids(config)
        self.previous = ids["workspace"].rsplit("/", 1)[0] + "/other-workspace"
        self.deployment = {
            "id": (f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Resources/deployments/"
                   f"{config['resourceStem']}-monitoring"),
            "tags": {"azd-env-name": config["environmentName"]},
            "properties": {"provisioningState": "Succeeded", "outputs": {
                "monitoring": {"value": {"workspaceId": self.previous, "auditCollectionEnabled": False}},
                "auditStorage": {"value": {"immutabilityPolicyIds": ["unverified-history"]}},
            }},
        }
        self.policies = []
        prefix = ids["storage"].rsplit("/", 1)[0]
        self.responses = {self.previous: {"statusCode": 404}}
        keys = ["collectPlatform", "collectDocumentIntelligence",
                *(item["key"] for item in log_privacy.foundry_audit_collectors(config))]
        for key in keys:
            name = log_privacy.audit_storage_account_name(
                config["resourceStem"], key, document_region=config["documentIntelligenceLocation"])
            containers = log_privacy.audit_collector_containers(key) - {"gateway-audit-index", "gateway-audit-payload"}
            for container in sorted(containers):
                identifier = f"{prefix}/{name}/blobServices/default/containers/{container}/immutabilityPolicies/default"
                self.policies.append(identifier)
                response = response_policy(days=config["monitoring"]["auditRetentionDays"])
                response["body"]["id"] = identifier
                self.responses[identifier] = response
        self.policy = self.policies[0]
        for key in ("workspace", "dcr", "storage"):
            path = ids[key]
            self.responses[path] = {"statusCode": 200, "body": {
                "id": path, "type": path.split("/providers/")[1].rsplit("/", 1)[0],
                "location": config["location"],
                "tags": {"module": "monitor", "azd-env-name": config["environmentName"],
                         "azd-product": config["productName"]},
                "properties": {"provisioningState": "Succeeded"},
            }}
        self.responses[ids["workspace"]]["body"]["properties"].update(
            customerId="11111111-1111-1111-1111-111111111111", defaultDataCollectionRuleResourceId=ids["dcr"],
            retentionInDays=config["monitoring"]["retentionInDays"])
        rule = self.responses[ids["dcr"]]["body"]
        rule.update(log_privacy.desired_dcr(config))
        rule["properties"]["provisioningState"] = "Succeeded"
        self.responses[ids["export"]] = {"statusCode": 200, "body": {"id": ids["export"], "properties": {
            "destination": {"resourceId": ids["storage"]}, "enable": True,
            "tableNames": list(reversed(log_privacy.EXPORT_TABLES)),
        }}}
        self.transport = Mock()

    def prepare(self, responses):
        def read(method, path):
            self.assertEqual(method, "GET")
            return responses[path.split("?")[0]]

        self.transport.request.side_effect = read
        return lifecycle._monitoring_preservation(self.config, self.transport, self.deployment)

    def test_bicep_workspace_transform_and_link_need_no_update(self):
        rule = self.responses[self.ids["dcr"]]["body"]
        rule["tags"]["deployment"] = "bicep"
        self.prepare(self.responses)
        steps = log_privacy.workspace_plan(self.config, self.transport)
        self.assertEqual([(step["label"], step["required"]) for step in steps],
                         [("workspace-transform", False), ("workspace-link", False)])

    def test_preserve_current_collection_and_optional_content_export(self):
        self.assertEqual(self.prepare(self.responses), ([], True, False))
        self.responses[self.ids["export"]]["body"]["properties"]["tableNames"].append(
            log_privacy.ARCHIVE["agentContentTable"])
        self.assertEqual(self.prepare(self.responses), ([], True, True))
        self.config["monitoring"]["auditImmutabilityMode"] = "Locked"
        for path in self.policies:
            self.responses[path]["body"]["properties"]["state"] = "Locked"
        self.assertEqual(self.prepare(self.responses), (self.policies, True, True))

    def test_untrusted_history_never_selects_a_read_target(self):
        prior = self.deployment["properties"]["outputs"]["monitoring"]["value"]
        for path in (self.previous.replace(self.config["subscriptionId"], "wrong"),
                     self.previous.replace(self.config["resourceGroupNames"]["monitor"], "wrong"),
                     self.previous.replace("/workspaces/", "/other/"), self.previous + "/children/item",
                     self.previous + "?query", self.previous + "%2fchild"):
            prior["workspaceId"] = path
            with self.subTest(path=path), self.assertRaises(lifecycle.DeploymentError):
                self.prepare(self.responses)
        prior["workspaceId"] = self.previous
        self.deployment["tags"]["azd-env-name"] = "another"
        with self.assertRaises(lifecycle.DeploymentError):
            self.prepare(self.responses)
        self.transport.request.assert_not_called()

    def test_current_policy_scope_is_independent_of_missing_or_stale_outputs(self):
        self.deployment = {}
        self.assertEqual(self.prepare(self.responses), ([], True, False))
        self.deployment = {"properties": {"outputs": {"auditStorage": {
            "value": {"immutabilityPolicyIds": ["/unrelated"]}}}}}
        self.assertEqual(self.prepare(self.responses), ([], True, False))
        self.assertTrue(any(call.args[1].startswith(self.policy + "?") for call in self.transport.request.call_args_list))

    def test_payload_audit_requires_its_own_retention_policy(self):
        self.config["network"]["subnetPrefixes"]["relay"] = "192.0.2.0/24"
        policy = (self.ids["storage"] +
                  "/blobServices/default/containers/gateway-audit-payload/immutabilityPolicies/default")
        with self.assertRaises(lifecycle.DeploymentError):
            self.prepare({**self.responses, policy: {"statusCode": 404}})
        self.responses[policy] = response_policy(days=self.config["monitoring"]["auditRetentionDays"])
        self.responses[policy]["body"]["id"] = policy
        self.assertEqual(self.prepare(self.responses), ([], True, False))
        self.responses[policy]["body"]["properties"]["allowProtectedAppendWrites"] = False
        with self.assertRaises(lifecycle.DeploymentError):
            self.prepare(self.responses)

    def test_refuse_missing_unreadable_or_active_conflicts(self):
        for path, code in ((self.previous, 200), (self.previous, 403), (self.ids["workspace"], 404),
                           (self.ids["dcr"], 403), (self.policy, 404), (self.ids["export"], 404)):
            with self.subTest(path=path, code=code), self.assertRaises(lifecycle.DeploymentError):
                self.prepare({**self.responses, path: {"statusCode": code}})

    def test_missing_history_cannot_bypass_current_retention_and_export_access(self):
        self.deployment = {}
        for path in (self.policy, self.ids["export"]):
            with self.subTest(path=path), self.assertRaises(lifecycle.DeploymentError):
                self.prepare({**self.responses, path: {"statusCode": 403}})
        blocked = copy.deepcopy(self.responses)
        blocked[self.policy]["body"]["properties"]["state"] = "Locked"
        with self.assertRaisesRegex(lifecycle.DeploymentError, "cannot weaken"):
            self.prepare(blocked)

    def test_require_current_identity_complete_privacy_export_and_retention(self):
        tables = list(log_privacy.EXPORT_TABLES)
        for path, patch in (
            (self.ids["workspace"], {"customerId": "invalid"}),
            (self.ids["workspace"], {"retentionInDays": 1}),
            (self.ids["workspace"], {"defaultDataCollectionRuleResourceId": "wrong"}),
            (self.ids["dcr"], {"dataFlows": []}),
            (self.ids["dcr"], {"destinations": {}}),
            (self.ids["export"], {"enable": False}),
            (self.ids["export"], {"destination": {"resourceId": "wrong"}}),
            (self.ids["export"], {"tableNames": tables[:-1]}),
            (self.ids["export"], {"tableNames": tables + tables[:1]}),
            (self.policy, {"allowProtectedAppendWrites": False}),
            (self.policy, {"immutabilityPeriodSinceCreationInDays": 1}),
            (self.policy, {"state": "Locked"}),
        ):
            responses = copy.deepcopy(self.responses)
            responses[path]["body"]["properties"].update(patch)
            with self.subTest(path=path, patch=patch), self.assertRaises(lifecycle.DeploymentError):
                self.prepare(responses)
        for key in ("workspace", "dcr", "storage"):
            responses = copy.deepcopy(self.responses)
            responses[self.ids[key]]["body"]["tags"]["module"] = "svc"
            with self.subTest(key=key), self.assertRaises(lifecycle.DeploymentError):
                self.prepare(responses)
