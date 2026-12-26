"""Inspect the two opt-in development templates offline, without deploying to Azure."""
from collections import Counter
import json
import unittest

from deployment.helpers.payload_audit import index_job_name
from tests.support.arm_helpers import PolicyExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


CONTAINER = "Microsoft.Storage/storageAccounts/blobServices/containers"
ROLE = "Microsoft.Authorization/roleAssignments"
JOB = "Microsoft.App/jobs"


class ParallelJobTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep("infra/modules/audit/parallel.bicep")
        cls.resources = [r for r in template_resources(cls.template) if not r.get("existing")]
        cls.job, = [r for r in cls.resources if r["type"] == JOB]
        cls.config = cls.job["properties"]["configuration"]
        cls.container, = cls.job["properties"]["template"]["containers"]

    def test_only_history_has_new_storage_and_retention(self):
        self.assertEqual(Counter(r["type"] for r in self.resources), {
            CONTAINER: 1, CONTAINER + "/immutabilityPolicies": 1, ROLE: 3, JOB: 1,
        })
        history, = [r for r in self.resources if r["type"] == CONTAINER]
        policy, = [r for r in self.resources if r["type"] == CONTAINER + "/immutabilityPolicies"]
        self.assertIn("gateway-audit-history", history["name"])
        self.assertIn("'None'", history["properties"]["publicAccess"])
        self.assertIn("gateway-audit-history", policy["name"])
        self.assertEqual(policy["properties"], {
            "immutabilityPeriodSinceCreationInDays": 22, "allowProtectedAppendWrites": False,
        })

    def test_existing_indexer_gets_only_container_scoped_rights(self):
        indexer = self.template["resources"]["indexer"]
        self.assertTrue(indexer["existing"])
        self.assertEqual(indexer["type"], "Microsoft.ManagedIdentity/userAssignedIdentities")
        self.assertIn("id-{0}-audit-index", indexer["name"])
        self.assertIn("identityGroup", indexer["resourceGroup"])
        grants = [r for r in self.resources if r["type"] == ROLE]
        variables = self.template["variables"]
        self.assertIn("ba92f5b4-2d11-453d-a403-e96b0029c9fe", variables["blobContributorRole"])
        self.assertIn("acdd72a7-3385-48ef-bd42-f606fba81ae7", variables["readerRole"])
        actual = []
        for grant in grants:
            props = grant["properties"]
            self.assertIn(CONTAINER, grant["scope"])
            self.assertEqual(props["principalType"], "ServicePrincipal")
            self.assertIn("reference('indexer').principalId", props["principalId"])
            self.assertIn("reference('indexer').clientId", props["principalId"])
            self.assertIn("parameters('plan').indexer.principalId", props["principalId"])
            self.assertIn("parameters('plan').indexer.clientId", props["principalId"])
            self.assertIn("fail(", props["principalId"])
            container, = [c for c in ("gateway-audit-payload", "gateway-audit-history") if c in grant["scope"]]
            actual.append((container, props["roleDefinitionId"]))
        self.assertCountEqual(actual, [
            ("gateway-audit-payload", "[variables('readerRole')]"),
            ("gateway-audit-history", "[variables('readerRole')]"),
            ("gateway-audit-history", "[variables('blobContributorRole')]"),
        ])
        self.assertCountEqual([identifier for identifier in self.job["dependsOn"]
                               if self.template["resources"][identifier]["type"] == ROLE],
                              ["archiveReader", "historyReader", "historyWriter"])

    def test_plan_is_bound_to_the_deployment_subscription_and_development_profile(self):
        variables = self.template["variables"]
        target = variables["validTarget"]
        for check in ("subscription().subscriptionId", "rg-{0}-monitor", "azd-env-name", "azd-product",
                      "indexEnvironmentId", "indexer.id", "pullIdentityId", "storageUrl", "expectedAccount",
                      "eventHubNamespace", "registryServer", "jobName", "profiles.dev.auditRelay"):
            self.assertIn(check, target)
        self.assertIn("profiles.dev.auditEventHubs", variables["developmentHub"])
        history, = [r for r in self.resources if r["type"] == CONTAINER]
        self.assertIn("developmentHub", history["properties"]["publicAccess"])
        self.assertIn("sku.name", history["properties"]["publicAccess"])
        for check in ("validTarget", "validImage", "validStart", "fail("):
            self.assertIn(check, history["name"])
        self.assertIn("sha256:", variables["validImage"])
        self.assertIn(":00Z", variables["validStart"])
        self.assertIn("dateTimeToEpoch", variables["validStart"])

    def test_index_job_name_matches_core_and_parallel_guard_through_the_longest_stem(self):
        core = compile_bicep("infra/modules/audit/index-environment.bicep")
        job = core["outputs"]["plan"]["value"]["jobName"]
        guard = self.template["variables"]["expectedIndexJobName"]
        self.assertIn("equals(parameters('plan').jobName, variables('expectedIndexJobName'))",
                      self.template["variables"]["validTarget"])
        for length, suffix in ((3, "audit-index"), (15, "audit-index"), (16, "index"), (17, "index")):
            with self.subTest(length=length):
                stem = "a-b" if length == 3 else "test-" + "p" * (length - 5)
                expected = f"caj-{stem}-{suffix}"
                self.assertLessEqual(len(expected), 31)
                self.assertEqual(index_job_name(stem), expected)
                self.assertEqual(PolicyExpression(job, {}, functions=core["functions"]).evaluate({"stem": stem}),
                                 expected)
                self.assertEqual(PolicyExpression(guard, {"stem": stem}, functions=self.template["functions"])
                                 .evaluate({}), expected)

    def test_job_uses_a_digest_and_the_existing_pull_and_runtime_identities(self):
        self.assertIn("caj-{0}-history", self.template["variables"]["jobName"])
        self.assertEqual(self.job["properties"]["environmentId"],
                         "[resourceId('Microsoft.App/managedEnvironments', format('cae-{0}-audit-index', variables('stem')))]")
        self.assertEqual(self.config["triggerType"], "Manual")
        self.assertEqual(self.config["manualTriggerConfig"],
                         {"parallelism": 1, "replicaCompletionCount": 1})
        self.assertLess(self.config["replicaTimeout"], 300)
        registry, = self.config["registries"]
        self.assertIn("id-{0}-audit-pull", registry["identity"])
        lifecycles = {e["lifecycle"]: e["identity"] for e in self.config["identitySettings"]}
        self.assertEqual(registry["identity"], lifecycles["None"])
        self.assertIn("id-{0}-audit-index", lifecycles["Main"])
        assigned = self.job["identity"]["userAssignedIdentities"]
        self.assertEqual(len(assigned), 2)
        for identity in lifecycles.values():
            # Bicep may wrap an expression used as an object key in ARM format().
            self.assertEqual(sum(identity[1:-1] in key for key in assigned), 1)
        self.assertIn("/gateway-audit-index@", self.container["image"])
        self.assertIn("parameters('indexDigest')", self.container["image"])
        self.assertEqual(self.container["command"], ["python", "-I", "-B", "/app/parallel_job.py"])

    def test_history_key_is_only_passed_via_secret_reference(self):
        params = self.template["parameters"]
        self.assertEqual(set(params), {"plan", "indexDigest", "storageAccountName", "historyKey", "startUtc"})
        key = params["historyKey"]
        self.assertEqual(key["type"].lower(), "securestring")
        self.assertEqual((key["minLength"], key["maxLength"]), (44, 44))
        self.assertNotIn("defaultValue", key)
        self.assertEqual(json.dumps(self.template).count("parameters('historyKey')"), 1)
        self.assertEqual(self.config["secrets"], [{"name": "history-key", "value": "[parameters('historyKey')]"}])
        env = {item["name"]: item for item in self.container["env"]}
        self.assertEqual(env["AUDIT_HISTORY_KEY"], {"name": "AUDIT_HISTORY_KEY", "secretRef": "history-key"})
        for name, value in {
            "ARCHIVE_CONTAINER": "gateway-audit-payload", "INDEX_CONTAINER": "gateway-audit-index",
            "CHECKPOINT_CONTAINER": "gateway-audit-state", "HISTORY_CONTAINER": "gateway-audit-history",
            "STORAGE_ACCOUNT_URL": "[parameters('plan').storageUrl]",
            "CAPTURE_NAMESPACE": "[parameters('plan').eventHubNamespace]",
            "EVENT_HUB_NAME": "[parameters('plan').eventHubName]",
            "REPLAY_DAYS": "[string(parameters('plan').replayDays)]",
            "RETENTION_DAYS": "21", "START_UTC": "[parameters('startUtc')]",
        }.items():
            self.assertEqual(env["AUDIT_" + name]["value"], value)
        self.assertIn("Microsoft.Storage/storageAccounts", env["AUDIT_STORAGE_ID"]["value"])
        self.assertEqual(env["AUDIT_AZURE_CLIENT_ID"]["value"], "[reference('indexer').clientId]")


class ParallelNetworkTests(unittest.TestCase):
    def test_only_the_existing_index_subnet_can_reach_public_azure_arm_over_https(self):
        template = compile_bicep("infra/modules/audit/parallel-network.bicep")
        self.assertEqual(set(template["parameters"]), {"plan"})
        rcg, = template_resources(template)
        self.assertEqual(rcg["type"], "Microsoft.Network/firewallPolicies/ruleCollectionGroups")
        self.assertIn("rcg-audit-history-arm", rcg["name"])
        collection, = rcg["properties"]["ruleCollections"]
        self.assertEqual(collection["action"], {"type": "Allow"})
        rule, = collection["rules"]
        self.assertEqual(rule["ruleType"], "ApplicationRule")
        self.assertEqual(rule["protocols"], [{"protocolType": "Https", "port": 443}])
        self.assertEqual(rule["targetFqdns"], ["[split(environment().resourceManager, '/')[2]]"])
        self.assertFalse(rule["terminateTLS"])
        source, = rule["sourceAddresses"]
        self.assertRegex(source, r"rg-\{0\}-monitor[^)]*\).*?cae-\{0\}-audit-index")
        for check in ("AzureCloud", "rg-{0}-nw", "subscription().subscriptionId", "indexEnvironmentId",
                      "infrastructureSubnetId", "Microsoft.Network/virtualNetworks/subnets",
                      "variables('subnetNames').index", "addressPrefix", "developmentHub", "fail("):
            self.assertIn(check, source)
