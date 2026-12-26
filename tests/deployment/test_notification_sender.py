"""送信の権限と実行環境、連携先、障害通知を合成データだけで検査する。"""

import json
import unittest

from tests.deployment.test_notification_runtime import RuntimeExpression
from tests.support.bicep_helpers import compile_bicep, template_resources


class SenderExpression(RuntimeExpression):
    def evaluate(self, parameters, index=0, tree=None, bindings=None):
        tree = self.tree if tree is None else tree
        if tree[:2] == ("call", "extensionResourceId"):
            return "outbox-deployment"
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
        modules = [r for r in cls.resources if r["type"] == "Microsoft.Resources/deployments"]
        cls.access, = [r for r in modules if "-notification-outbox" in r["name"]]
        cls.delivery, = [r for r in modules if "-notification-sender-job" in r["name"]]
        cls.arguments = cls.delivery["properties"]["parameters"]
        cls.child = cls.delivery["properties"]["template"]
        cls.access_template = cls.access["properties"]["template"]
        cls.items = cls.access_template["resources"]
        cls.job_assets = {r["type"]: r for r in template_resources(cls.child)}
        cls.job = cls.job_assets["Microsoft.App/jobs"]

    def setUp(self):
        self.params = {
            "stem": "dev-example", "serviceGroupName": "rg-dev-example-svc",
            "subscriptionScope": "synthetic", "registryName": "crdevexampleapp",
            "tags": {"azd-product": "example", "azd-env-name": "sample", "module": "monitor"},
            "portalResources": {"gateway": "sample-gateway", "auditFoundry": ["sample-east", "sample-west"]},
            "storageAccountName": "stdevexamplecert",
            "settings": {"phase": "live", "holdDelivery": True, "domainName": "alerts.example.com", "dataLocation": "Japan"},
            "contact": {"operatorEmailAddresses": ["ops@example.com"]},
        }
        self.reader = SenderExpression("[true()]", self.root["variables"])
        self.params["senderSubnetId"] = self.reader.resolve(self.root["variables"]["expectedSubnet"], self.params)
        suffix = self.reader.resolve(self.root["variables"]["suffix"], self.params)
        self.hostname = f"acs-dev-example-{suffix}.communication.azure.com"
        self.acs = {"hostName": self.hostname, "dataLocation": "Japan", "disableLocalAuth": True,
                    "linkedDomains": [self.reader.resolve(self.root["variables"]["expectedDomain"], self.params)]}
        self.acs_id = f"Microsoft.Communication/communicationServices/acs-dev-example-{suffix}"
        base = "rg-dev-example-id/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-dev-example-"
        self.sender_id = base + "notify-send"
        self.params["senderIdentity"] = {"id": self.sender_id, "principalId": "<SENDER_PRINCIPAL_ID>",
                                         "clientId": "<SENDER_CLIENT_ID>"}
        self.params["pullIdentity"] = {"id": base + "mail-pull", "principalId": "<MAIL_PULL_PRINCIPAL_ID>"}
        self.params["monitorPrincipalId"] = "<MONITOR_PRINCIPAL_ID>"
        self.params["__references"] = {self.acs_id: self.acs}
        self.access_params = self.reader.resolve(
            {k: entry["value"] for k, entry in self.access["properties"]["parameters"].items()}, self.params)
        self.access_params["__references"] = {"registry": {"loginServer": "registry.example.com"}}
        self.access_reader = SenderExpression("[true()]", self.access_template["variables"])
        self.params["__references"]["outbox-deployment"] = {"outputs": {
            key: {"value": self.access_reader.resolve(output["value"], self.access_params)}
            for key, output in self.access_template["outputs"].items()}}

        self.job_params = {
            "stem": "dev-example", "profile": "dev",
            "tags": self.argument("tags"), "portalResources": self.argument("portalResources"),
            "registryServer": self.argument("registryServer"), "queueUrl": self.argument("queueUrl"),
            "senderIdentity": self.argument("senderIdentity"), "pullIdentityId": self.argument("pullIdentityId"),
            "recipientsJson": "synthetic-secret", "acsHost": self.hostname, "domainName": "alerts.example.com",
            "senderUsername": "ops",
        }
        self.configuration = self.child_value(self.job["properties"]["configuration"])

    def child_value(self, value, index=0):
        return SenderExpression("[true()]", self.child["variables"]).resolve(
            value, self.job_params, index)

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
        self.assertTrue(any(grant["name"][1:-1] in item for item in self.access["dependsOn"]))
        self.assertTrue(any(self.access["name"][1:-1] in item for item in self.delivery["dependsOn"]))
        self.assertEqual(self.access["resourceGroup"], "[parameters('serviceGroupName')]")
        self.assertNotIn("resourceGroup", self.delivery)
        self.assertEqual(self.argument("tags")["module"], "monitor")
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
        self.params["settings"]["phase"] = "link"
        with self.assertRaisesRegex(ValueError, "dedicated mail service"):
            self.argument("acsHost")

    def test_sender_has_dedicated_internal_environment_and_cannot_use_monitor_subnet(self):
        env = self.job_assets["Microsoft.App/managedEnvironments"]["properties"]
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
        params = {**self.job_params, "imageDigest": digest}
        reader = SenderExpression("[true()]", self.child["variables"])
        self.assertEqual(reader.resolve(container["image"], params),
                         "registry.example.com/notification-worker@" + digest)
        with self.assertRaisesRegex(ValueError, "reviewed notification image"):
            SenderExpression("[true()]", self.child["variables"]).resolve(
                container["image"], {**params, "imageDigest": "sha256:" + "g" * 64})
        env = {item["name"]: item.get("value", item.get("secretRef"))
               for item in reader.resolve(container["env"], params)}
        self.assertEqual(json.loads(env.pop("NOTIFICATION_PORTAL_RESOURCES")), self.params["portalResources"])
        self.assertEqual(env, {
            "NOTIFICATION_PRODUCT_NAME": "example", "NOTIFICATION_ENVIRONMENT_NAME": "sample",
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
        self.assertEqual(send["identity"], self.sender_id)
        self.assertEqual(pull["identity"], self.params["pullIdentity"]["id"])
        self.assertEqual(self.access_reader.resolve(self.items["pullGrant"]["properties"]["principalId"], self.access_params),
                         "<MAIL_PULL_PRINCIPAL_ID>")
        self.assertEqual(self.configuration["registries"][0]["identity"], pull["identity"])
        self.assertIn("notification-worker", self.items["pullGrant"]["properties"]["condition"])
        actions = self.items["outboxRole"]["properties"]["permissions"]
        self.assertEqual(actions, [{
            "actions": ["Microsoft.Storage/storageAccounts/blobServices/containers/read"],
            "dataActions": [
                "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read",
                "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write",
            ],
        }])
        grants = self.items["outboxGrants"]
        self.assertIn("'notification-outbox'", grants["scope"])
        params = self.access_params
        reader = self.access_reader
        count = reader.resolve(grants["copy"]["count"], params)
        self.assertEqual([reader.resolve(grants["properties"]["principalId"], params, i)
                          for i in range(count)], ["<MONITOR_PRINCIPAL_ID>", "<SENDER_PRINCIPAL_ID>"])
        self.assertEqual({k for k, r in self.items.items() if r["type"] == "Microsoft.Authorization/roleAssignments"},
                         {"outboxGrants", "pullGrant"})

    def test_pause_is_explicit_and_only_the_monitor_and_sender_access_the_private_outbox(self):
        self.assertEqual(self.access_params["monitorPrincipalId"], "<MONITOR_PRINCIPAL_ID>")
        self.assertEqual(self.access_template["parameters"]["holdDelivery"], {"type": "bool"})
        for pause, mode in ((True, "paused"), (False, "live")):
            self.params["settings"]["holdDelivery"] = pause
            entry = self.access["properties"]["parameters"]["holdDelivery"]
            self.access_params["holdDelivery"] = self.reader.resolve(entry["value"], self.params)
            properties = self.access_reader.resolve(self.items["outbox"]["properties"], self.access_params)
            self.assertEqual(properties, {"publicAccess": "None", "metadata": {"delivery": mode}})

    def test_scheduler_separates_sender_and_watch_without_an_extra_identity(self):
        jobs, = [r for r in self.job_assets.values() if r["type"] == "Microsoft.App/jobs"]
        self.assertEqual(self.child_value(jobs["copy"]["count"]), 2)
        for i, (name, container, mode) in enumerate((("mail", "sender", "send"), ("watch", "watch", "watch"))):
            self.assertEqual(self.child_value(jobs["name"], i), f"caj-dev-example-{name}")
            config = self.child_value(jobs["properties"]["configuration"], i)
            self.assertEqual(config, {**self.configuration, "scheduleTriggerConfig": {
                "cronExpression": f"{i + 1}-59/5 * * * *", "parallelism": 1, "replicaCompletionCount": 1}})
            definition, = jobs["properties"]["template"]["containers"]
            self.assertEqual(self.child_value(definition["name"], i), "notification-" + container)
            env = {entry["name"]: entry.get("value", entry.get("secretRef"))
                   for entry in self.child_value(definition["env"], i)}
            self.assertEqual((env["AZURE_CLIENT_ID"], env["NOTIFICATION_MODE"]), ("<SENDER_CLIENT_ID>", mode))
            self.assertEqual(env["NOTIFICATION_RECIPIENTS"], "recipients")
            self.assertTrue(env["NOTIFICATION_OUTBOX_URL"].endswith("/notification-outbox/queue.json"))
            self.assertEqual(env["NOTIFICATION_PRODUCT_NAME"], "example")
            self.assertEqual(env["NOTIFICATION_ENVIRONMENT_NAME"], "sample")
            self.assertEqual(json.loads(env["NOTIFICATION_PORTAL_RESOURCES"]), self.params["portalResources"])

    def test_sender_and_watch_health_are_recorded_independently_of_acs(self):
        health, = [r for r in self.resources if r["type"] == "Microsoft.Insights/scheduledQueryRules"]
        self.assertEqual(health["identity"]["type"], "SystemAssigned")
        self.assertEqual(self.reader.resolve(health["copy"]["count"], self.params), 2)
        props = health["properties"]
        self.assertEqual((props["evaluationFrequency"], props["windowSize"]), ("PT5M", "PT15M"))
        self.assertEqual(props["actions"], {"actionGroups": []})
        self.params["__references"]["Microsoft.Resources/deployments/dev-example-notification-sender-job"] = {"outputs": {
            "environmentId": {"value": "/synthetic/mail"},
            "jobNames": {"value": ["caj-dev-example-mail", "caj-dev-example-watch"]},
        }}
        for i, (key, job) in enumerate((("sender", "mail"), ("watch", "watch"))):
            self.assertEqual(self.reader.resolve(health["name"], self.params, i), f"la-dev-example-{key}-health")
            query = self.reader.resolve(props["criteria"]["allOf"][0]["query"], self.params, i)
            for part in (f"notification-{key}:failed", f"notification-{key}:healthy", "Failed > 0 or Healthy == 0",
                         f'JobName =~ "caj-dev-example-{job}"', '_ResourceId =~ "/synthetic/mail"'):
                self.assertIn(part, query)
        grant, = [r for r in self.resources if "OperationalInsights/workspaces" in r.get("scope", "")]
        self.assertEqual(self.reader.resolve(grant["copy"]["count"], self.params), 2)
        self.assertEqual(grant["properties"]["roleDefinitionId"], "[parameters('readerRoleId')]")
        self.assertIn("scheduledQueryRules", grant["properties"]["principalId"])
        self.assertIn("ContainerAppConsoleLogs", grant["properties"]["condition"])
        self.assertEqual(self.job_assets["Microsoft.Insights/diagnosticSettings"]["properties"]["workspaceId"], "[parameters('workspaceId')]")


if __name__ == "__main__":
    unittest.main()
