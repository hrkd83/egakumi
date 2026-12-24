"""送信の権限と実行環境、連携先、障害通知を合成データだけで検査する。"""

import json
import unittest

from tests.deployment.test_notification_runtime import RuntimeExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


class SenderExpression(RuntimeExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[:2] == ("call", "resourceId") or tree[:2] == ("call", "guid"):
            values = [self.evaluate(parameters, index, item, bindings) for item in tree[2]]
            if tree[1] == "guid":
                return "guid(" + ",".join(values) + ")"
            return "/".join(values)
        return super().evaluate(parameters, index, tree, bindings)


class SenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = compile_bicep("infra/modules/monitoring/notification-sender.bicep")
        cls.resources = list(template_resources(cls.root))
        deployment, = [r for r in cls.resources if r["type"] == "Microsoft.Resources/deployments"]
        cls.arguments = deployment["properties"]["parameters"]
        cls.child = deployment["properties"]["template"]
        cls.items = cls.child["resources"]
        cls.job = cls.items["senderJob"]

    def setUp(self):
        self.params = {
            "stem": "dev-example", "serviceGroupName": "rg-dev-example-svc",
            "subscriptionScope": "synthetic", "registryName": "acrdevexample",
            "storageAccountName": "stdevexamplecert",
            "settings": {"phase": "live", "domainName": "alerts.example.com", "dataLocation": "Japan"},
            "contact": {"operatorEmailAddresses": ["ops@example.com"]},
        }
        self.reader = SenderExpression("[true()]", self.root["variables"])
        self.params["senderSubnetId"] = self.reader.resolve(self.root["variables"]["expectedSubnet"], self.params)
        suffix = self.reader.resolve(self.root["variables"]["suffix"], self.params)
        self.hostname = f"acs-dev-example-{suffix}.communication.azure.com"
        self.acs = {"hostName": self.hostname, "dataLocation": "Japan", "disableLocalAuth": True,
                    "linkedDomains": [self.reader.resolve(self.root["variables"]["expectedDomain"], self.params)]}
        self.group = {"enabled": True}
        self.acs_id = f"Microsoft.Communication/communicationServices/acs-dev-example-{suffix}"
        self.sender_id = "Microsoft.ManagedIdentity/userAssignedIdentities/id-dev-example-notify-send"
        self.params["__references"] = {
            self.acs_id: self.acs,
            self.sender_id: {"principalId": "<SENDER_PRINCIPAL_ID>"},
            "Microsoft.Insights/actionGroups/ag-dev-example-notification-health": self.group,
        }

        self.job_params = {
            "stem": "dev-example", "profile": "dev",
            "storageAccountName": "stdevexamplecert",
            "senderIdentity": {"id": "synthetic-send-id", "clientId": "<SENDER_CLIENT_ID>"},
            "producer": {"id": "synthetic-probe-id", "clientId": "<PROBE_CLIENT_ID>"},
            "recipientsJson": "synthetic-secret", "acsHost": self.hostname, "domainName": "alerts.example.com",
            "senderUsername": "ops", "__references": {"registry": {"loginServer": "registry.example.com"}},
        }
        self.configuration = self.child_value(self.job["properties"]["configuration"])

    def child_value(self, value, *, phase="live"):
        return SenderExpression("[true()]", self.child["variables"]).resolve(
            value, {**self.job_params, "phase": phase})

    def argument(self, key):
        return self.reader.resolve(self.arguments[key], self.params)["value"]

    def test_email_write_is_scoped_to_the_verified_acs_and_sender_only(self):
        role, = [r for r in self.resources if r["type"] == "Microsoft.Authorization/roleDefinitions"]
        self.assertEqual(role["properties"]["assignableScopes"], ["[resourceGroup().id]"])
        self.assertEqual(role["properties"]["permissions"], [{"actions": [
            "Microsoft.Communication/CommunicationServices/read",
            "Microsoft.Communication/CommunicationServices/write",
        ]}])
        name = f"guid({self.acs_id},notification-email-delivery)"
        self.assertEqual(self.reader.resolve(role["name"], self.params), name)
        role_id = "Microsoft.Authorization/roleDefinitions/" + name
        grant, = [r for r in self.resources if "Microsoft.Communication/communicationServices" in r.get("scope", "")]
        self.assertEqual(self.reader.resolve(grant["scope"], self.params), self.acs_id)
        self.assertEqual(self.reader.resolve(grant["name"], self.params),
                         f"guid({self.acs_id},{self.sender_id},{role_id})")
        self.assertEqual(self.reader.resolve(grant["properties"], self.params), {
            "principalId": "<SENDER_PRINCIPAL_ID>", "principalType": "ServicePrincipal",
            "roleDefinitionId": role_id,
        })
        deployment, = [r for r in self.resources if r["type"] == "Microsoft.Resources/deployments"]
        self.assertTrue(any(grant["name"][1:-1] in item for item in deployment["dependsOn"]))
        self.acs["linkedDomains"] = ["unowned"]
        with self.assertRaisesRegex(ValueError, "before granting access"):
            self.reader.resolve(grant["properties"], self.params)

    def test_fixed_acs_uses_the_only_linked_domain_and_disables_local_auth(self):
        self.assertEqual(self.argument("acsHost"), self.hostname)
        self.assertEqual(self.argument("senderUsername"), "DoNotReply")
        for key, value in (
                ("disableLocalAuth", False), ("dataLocation", "Europe"),
                ("linkedDomains", []), ("linkedDomains", ["unowned"]),
                ("linkedDomains", self.acs["linkedDomains"] + ["another"]),
                ("hostName", "another.communication.azure.com"), ("hostName", self.hostname + ".invalid")):
            with self.subTest(key=key):
                previous = self.acs[key]
                self.acs[key] = value
                with self.assertRaisesRegex(ValueError, "dedicated mail service"):
                    self.argument("acsHost")
                self.acs[key] = previous
        self.group["enabled"] = False
        with self.assertRaisesRegex(ValueError, "dedicated mail service"):
            self.argument("acsHost")

    def test_sender_has_dedicated_internal_environment_and_cannot_use_monitor_subnet(self):
        env = self.items["senderEnvironment"]["properties"]
        self.assertEqual(env["publicNetworkAccess"], "Disabled")
        self.assertEqual(env["vnetConfiguration"], {
            "infrastructureSubnetId": "[parameters('senderSubnetId')]", "internal": True})
        self.assertIn("cae-{0}-mail", self.job["properties"]["environmentId"])
        self.params["senderSubnetId"] = self.params["senderSubnetId"].replace(
            "NotificationSenderSubnet", "CertificateJobSubnet")
        with self.assertRaisesRegex(ValueError, "dedicated mail service"):
            self.argument("acsHost")

    def test_recipients_stay_in_secure_parameters_and_job_secret(self):
        self.assertEqual(self.root["parameters"]["contact"]["type"], "secureObject")
        self.assertEqual(self.child["parameters"]["recipientsJson"]["type"], "securestring")
        self.assertEqual(json.loads(self.argument("recipientsJson")), ["ops@example.com"])
        self.assertEqual(self.configuration["secrets"], [
            {"name": "recipients", "value": "synthetic-secret"}])
        self.params["contact"]["operatorEmailAddresses"] = []
        with self.assertRaisesRegex(ValueError, "approved notification"):
            self.argument("recipientsJson")
        self.assertEqual(set(self.root["outputs"]), {"senderEnvironmentId", "senderJobId"})

    def test_worker_receives_only_delivery_inputs(self):
        self.assertEqual(self.configuration["triggerType"], "Schedule")
        self.assertEqual(self.configuration["replicaRetryLimit"], 0)
        self.assertEqual(self.configuration["scheduleTriggerConfig"], {
            "cronExpression": "1-59/5 * * * *", "parallelism": 1, "replicaCompletionCount": 1})
        container, = self.job["properties"]["template"]["containers"]
        digest = "sha256:" + "b" * 64
        params = {"__references": {"registry": {"loginServer": "registry.example.com"}},
                  "phase": "live", "profile": "dev", "imageDigest": digest, "storageAccountName": "stdevexamplecert",
                  "senderIdentity": {"clientId": "<SENDER_CLIENT_ID>"}, "acsHost": self.hostname,
                  "domainName": "alerts.example.com", "senderUsername": "ops"}
        reader = SenderExpression("[true()]", self.child["variables"])
        self.assertEqual(reader.resolve(container["image"], params),
                         "registry.example.com/notification-worker@" + digest)
        with self.assertRaisesRegex(ValueError, "reviewed notification image"):
            SenderExpression("[true()]", self.child["variables"]).resolve(
                container["image"], {**params, "imageDigest": "sha256:" + "g" * 64})
        env = {item["name"]: item.get("value", item.get("secretRef"))
               for item in reader.resolve(container["env"], params)}
        self.assertEqual(env, {
            "NOTIFICATION_PROBE_ONLY": "false",
            "AZURE_CLIENT_ID": "<SENDER_CLIENT_ID>", "NOTIFICATION_MODE": "send", "NOTIFICATION_ENABLED": "true",
            "NOTIFICATION_PROFILE": "dev", "NOTIFICATION_DOMAIN": "alerts.example.com",
            "NOTIFICATION_ACS_HOST": self.hostname, "NOTIFICATION_SENDER_USERNAME": "ops",
            "NOTIFICATION_OUTBOX_URL": "https://stdevexamplecert.blob.storage.example.com/notification-outbox/queue.json",
            "NOTIFICATION_RECIPIENTS": "recipients",
        })
        self.assertIn({"name": "NOTIFICATION_RECIPIENTS", "secretRef": "recipients"}, container["env"])

    def test_managed_identities_and_outbox_are_separate_from_monitoring(self):
        pull, send = self.configuration["identitySettings"]
        self.assertEqual((pull["lifecycle"], send["lifecycle"]), ("None", "Main"))
        self.assertEqual(send["identity"], self.job_params["senderIdentity"]["id"])
        self.assertEqual(self.configuration["registries"][0]["identity"], pull["identity"])
        self.assertIn("notification-worker", self.items["pullGrant"]["properties"]["condition"])
        properties = self.items["outbox"]["properties"]
        self.assertEqual(self.child_value(properties), {"publicAccess": "None"})
        self.assertEqual(self.child_value(properties, phase="standby"), {"publicAccess": "None"})
        self.assertEqual(self.child_value(properties, phase="probe"), {
            "publicAccess": "None", "metadata": {"purpose": "notification-probe"}})
        actions = self.items["outboxRole"]["properties"]["permissions"]
        self.assertEqual(actions, [{"dataActions": [
            "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read",
            "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write",
        ]}])
        grants = self.items["outboxGrants"]
        self.assertIn("'notification-outbox'", grants["scope"])
        for phase, expected in (("live", ["judge", "<SENDER_PRINCIPAL_ID>"]), ("probe", ["probe", "<SENDER_PRINCIPAL_ID>"]), ("standby", ["<SENDER_PRINCIPAL_ID>"])):
            with self.subTest(phase=phase):
                params = {"phase": phase, "senderIdentity": {"principalId": "<SENDER_PRINCIPAL_ID>"},
                          "producer": {} if phase == "standby" else {"principalId": expected[0]}}
                reader = SenderExpression("[true()]", self.child["variables"])
                count = reader.resolve(grants["copy"]["count"], params)
                self.assertEqual([reader.resolve(grants["properties"]["principalId"], params, i)
                                  for i in range(count)], expected)
        self.assertEqual({k for k, r in self.items.items() if r["type"] == "Microsoft.Authorization/roleAssignments"},
                         {"outboxGrants", "pullGrant"})

    def test_probe_uses_a_separate_identity_with_no_monitor_permissions(self):
        base = "Microsoft.ManagedIdentity/userAssignedIdentities/id-dev-example-notify"
        for phase, suffix in (("probe", "-probe"), ("live", "")):
            with self.subTest(phase=phase):
                params = {"stem": "dev-example", "settings": {"phase": phase},
                          "__references": {base + suffix: {"principalId": phase, "clientId": phase + "-client"}}}
                reader = SenderExpression("[true()]", self.root["variables"])
                selected = reader.resolve(self.arguments["producer"], params)["value"]
                self.assertEqual(selected["principalId"], phase)
                if phase == "probe":
                    self.assertEqual(selected["id"], base + suffix)
                    self.assertEqual(selected["clientId"], "probe-client")

    def test_standby_is_manual_with_the_normal_outbox_and_no_probe_or_health_reader(self):
        self.params["settings"]["phase"] = "standby"
        self.assertEqual(self.argument("phase"), "standby")
        self.assertEqual(self.argument("producer"), {})
        self.assertEqual(self.argument("acsHost"), self.hostname)
        active = [r for r in self.resources if self.reader.resolve(r.get("condition", True), self.params)]
        identity, = [r for r in active if r["type"].endswith("/userAssignedIdentities")]
        self.assertEqual(self.reader.resolve(identity["name"], self.params), "id-dev-example-notify-send")
        self.assertFalse(any(r["type"].endswith("/scheduledQueryRules") for r in active))
        grant, = [r for r in active if r["type"].endswith("/roleAssignments")]
        self.assertEqual(self.reader.resolve(grant["scope"], self.params), self.acs_id)
        self.assertFalse(self.child_value(self.items["probeJob"]["condition"], phase="standby"))
        config = self.child_value(self.job["properties"]["configuration"], phase="standby")
        self.assertEqual(config["triggerType"], "Manual")
        self.assertNotIn("scheduleTriggerConfig", config)
        container, = self.job["properties"]["template"]["containers"]
        env = {v["name"]: v.get("value") for v in self.child_value(container["env"], phase="standby")}
        self.assertEqual(env["NOTIFICATION_MODE"], "send")
        self.assertEqual(env["NOTIFICATION_PROBE_ONLY"], "false")
        self.assertTrue(env["NOTIFICATION_OUTBOX_URL"].endswith("/notification-outbox/queue.json"))
        self.assertTrue(self.child_value(self.items["outboxGrants"]["scope"], phase="standby")
                        .endswith("/notification-outbox"))

    def test_manual_probe_and_delivery_are_isolated_from_live_notifications(self):
        job = self.items["probeJob"]
        self.assertFalse(self.child_value(job["condition"]))
        self.assertTrue(self.child_value(job["condition"], phase="probe"))
        self.assertIn("certificate", job["properties"]["environmentId"])
        for target, mode, client in ((job, "probe", "<PROBE_CLIENT_ID>"),
                                     (self.job, "send", "<SENDER_CLIENT_ID>")):
            config = self.child_value(target["properties"]["configuration"], phase="probe")
            self.assertEqual(config["triggerType"], "Manual")
            self.assertEqual(config["manualTriggerConfig"]["parallelism"], 1)
            self.assertNotIn("scheduleTriggerConfig", config)
            container, = target["properties"]["template"]["containers"]
            env = {v["name"]: v.get("value") for v in self.child_value(container["env"], phase="probe")}
            self.assertEqual(env["NOTIFICATION_MODE"], mode)
            self.assertEqual(env["AZURE_CLIENT_ID"], client)
            self.assertEqual(env["NOTIFICATION_ENABLED"], "true")
            self.assertTrue(env["NOTIFICATION_OUTBOX_URL"].endswith("/notification-probe/queue.json"))
            if mode == "probe":
                self.assertEqual(set(env), {"AZURE_CLIENT_ID", "NOTIFICATION_MODE", "NOTIFICATION_PROFILE",
                                            "NOTIFICATION_ENABLED", "NOTIFICATION_OUTBOX_URL"})
                self.assertNotIn("secrets", config)
            else:
                self.assertEqual(env["NOTIFICATION_PROBE_ONLY"], "true")
        grant = self.items["outboxGrants"]
        self.assertTrue(self.child_value(grant["scope"], phase="probe").endswith("/notification-probe"))
        self.assertTrue(self.child_value(grant["scope"]).endswith("/notification-outbox"))

    def test_sender_health_does_not_depend_on_acs(self):
        health, = [r for r in self.resources if r["type"] == "Microsoft.Insights/scheduledQueryRules"]
        self.assertTrue(self.reader.resolve(health["condition"], self.params))
        self.assertFalse(SenderExpression("[true()]", self.root["variables"]).resolve(
            health["condition"], {"settings": {"phase": "probe"}}))
        self.assertEqual(health["identity"]["type"], "SystemAssigned")
        props = health["properties"]
        self.assertEqual((props["evaluationFrequency"], props["windowSize"]), ("PT5M", "PT15M"))
        self.assertIn("notification-health", props["actions"]["actionGroups"][0])
        query = props["criteria"]["allOf"][0]["query"]
        for part in ("notification-sender:failed", "notification-sender:healthy", "Failed > 0 or Healthy == 0"):
            self.assertIn(part, query)
        grant, = [r for r in self.resources if "OperationalInsights/workspaces" in r.get("scope", "")]
        self.assertEqual(grant["properties"]["roleDefinitionId"], "[parameters('readerRoleId')]")
        self.assertIn("scheduledQueryRules", grant["properties"]["principalId"])
        self.assertIn("ContainerAppConsoleLogs", grant["properties"]["condition"])
        self.assertEqual(self.items["logs"]["properties"]["workspaceId"], "[parameters('workspaceId')]")


if __name__ == "__main__":
    unittest.main()
