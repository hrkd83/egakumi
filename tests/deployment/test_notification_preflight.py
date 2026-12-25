"""Notification reconfiguration is checked before changing shared infrastructure."""
import unittest
from unittest.mock import Mock, patch

from deployment.helpers import notification_preflight as gate
from tests.deployment.test_notification_cleanup import NotificationTransport, resource


STEM = "test-egakumi"
STORAGE = "st" + STEM.replace("-", "") + "cert"
BLOB = f"https://{STORAGE}.blob.core.windows.net/"
TRIAL = BLOB + "notification-probe/queue.json"
REGULAR = BLOB + "notification-outbox/queue.json"


def job(name, trigger, **settings):
    env = [{"name": "NOTIFICATION_" + key, "value": value} for key, value in settings.items()]
    return {"provisioningState": "Succeeded", "configuration": {"triggerType": trigger},
            "template": {"containers": [{"name": name, "env": env}]}}


def mail(probe=False, trigger="Manual", **changes):
    settings = {"MODE": "send", "ENABLED": "true", "PROBE_ONLY": "true" if probe else "false",
                "OUTBOX_URL": TRIAL if probe else REGULAR}
    return job("notification-sender", trigger, **{**settings, **changes})


def registration(**changes):
    settings = {"MODE": "probe", "ENABLED": "true", "OUTBOX_URL": TRIAL}
    return job("notification-probe", "Manual", **{**settings, **changes})


def monitor(mode, **changes):
    settings = {"STATE_URL": BLOB + "notifications/state.json", "ENABLED": "false"}
    if mode is not None:
        settings["MODE"] = mode
    if mode == "monitor":
        settings.update(ENABLED="true", OUTBOX_URL=REGULAR)
    return job("notification-worker", "Schedule", **{**settings, **changes})


class NotificationPreflightTests(unittest.TestCase):
    def test_initial_live_resumption_and_complete_schedules(self):
        active = {"notify": monitor("monitor"), "mail": mail(trigger="Schedule"),
                  "watch": job("notification-watch", "Schedule", MODE="watch", ENABLED="true", OUTBOX_URL=REGULAR)}
        for existing in ({}, {"mail": mail()}, {"notify": active["notify"]}, active):
            gate.check_transition("live", existing, stem=STEM)
            if existing != active:
                with self.assertRaises(gate.NotificationConflict):
                    gate.deployed("live", existing, stem=STEM)
        gate.deployed("live", active, stem=STEM)
        for phase in (None, "prepare", "link"):
            gate.check_transition(phase, {}, stem=STEM)
            with self.assertRaises(gate.NotificationConflict):
                gate.check_transition(phase, active, stem=STEM)

    def test_unverified_resources_or_queues_cannot_be_adopted(self):
        duplicate = mail()
        env = duplicate["template"]["containers"][0]["env"]
        env.append(env[0])
        for existing in ({"probe": registration()}, {"mail": mail(True)}, {"notify": monitor(None)},
                         {"notify": monitor("monitor", STATE_URL=TRIAL)},
                         {"watch": mail(trigger="Schedule")}, {"mail": mail(OUTBOX_URL=TRIAL)},
                         {"mail": mail(OUTBOX_URL=REGULAR + "?other")}, {"mail": mail(ENABLED="false")},
                         {"mail": mail(trigger="Event")}, {"mail": duplicate},
                         {"mail": {**mail(), "provisioningState": "Failed"}}):
            with self.subTest(existing=existing), self.assertRaises(gate.NotificationConflict):
                gate.check_transition("live", existing, stem=STEM)

    def test_live_checks_resource_ownership_and_completion_of_probe_cleanup(self):
        config = {"resourceStem": STEM, "subscriptionId": "<AZURE_SUBSCRIPTION_ID>",
                  "resourceGroupNames": {"monitor": "monitor", "svc": "svc", "nw": "nw"},
                  "productName": "egakumi", "environmentName": "test", "location": "japaneast",
                  "monitoring": {"notificationSettings": {"phase": "live"}}}
        svc, monitoring = (gate.cleanup._rg_id(config, role) for role in ("svc", "monitor"))
        app = svc + "/providers/Microsoft.App/"
        environment = app + "managedEnvironments/cae-test-egakumi-mail"
        delivery = app + "jobs/job-test-egakumi-mail"
        base = "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-test-egakumi-"
        identity = monitoring + base + "notify-probe"
        storage = svc + "/providers/Microsoft.Storage/storageAccounts/sttestegakumicert/blobServices/default/containers/"
        trial, normal = storage + "notification-probe", storage + "notification-outbox"
        domain = "/domains/alerts.example.com"
        subnet = gate.cleanup.subnet_resource_id(config, "mail")
        checks = {key: {"status": "Verified"} for key in ("Domain", "SPF", "DKIM", "DKIM2")}
        resources = {
            environment: resource(environment, "Microsoft.App/managedEnvironments", {
                "vnetConfiguration": {"infrastructureSubnetId": subnet}}, location=config["location"], module="svc"),
            delivery: resource(delivery, "Microsoft.App/jobs", {**mail(), "environmentId": environment},
                               location=config["location"], module="svc"),
            domain: {"properties": {"verificationStates": checks}},
            normal: resource(normal, "Microsoft.Storage/storageAccounts/blobServices/containers", {"publicAccess": "None"}),
        }
        resources[delivery]["identity"] = {"type": "UserAssigned", "userAssignedIdentities": {
            svc + base + "mail-pull": {}, monitoring + base + "notify-send": {},
        }}
        grants = "/providers/Microsoft.Authorization/roleAssignments"
        unrelated = normal + grants + "/unrelated"
        resources[unrelated] = {"id": unrelated, "properties": {"scope": normal}}
        with patch.object(gate.cleanup, "_notification_mail", return_value=["/communicationServices/fixture", domain]), \
                patch.object(gate.diagnostics, "_read_setting", return_value=None):
            transport = NotificationTransport(resources)
            gate.verify(config, transport)
            self.assertEqual(transport.mutations(), [])
            for case in ("probe-id", "probe-container", "grant", "access", "missing", "unreadable", "foreign-job",
                         "foreign-environment", "subnet", "identity"):
                transport = NotificationTransport(resources)
                current = transport.resources
                if case == "probe-id":
                    current[identity] = {"id": identity}
                elif case == "probe-container":
                    current[trial] = {"id": trial}
                elif case == "grant":
                    grant = trial + grants + "/probe"
                    current[grant] = {"id": grant, "properties": {"scope": trial.upper()}}
                elif case == "access":
                    current[normal]["properties"]["publicAccess"] = "Blob"
                elif case == "missing":
                    del current[normal]
                elif case == "unreadable":
                    transport.forced["GET", svc + grants] = 403
                elif case == "foreign-job":
                    current[delivery]["properties"]["environmentId"] += "-other"
                elif case == "foreign-environment":
                    current[environment]["tags"]["azd-env-name"] = "other"
                elif case == "subnet":
                    current[environment]["properties"]["vnetConfiguration"]["infrastructureSubnetId"] += "-other"
                elif case == "identity":
                    current[delivery]["identity"]["userAssignedIdentities"].clear()
                with self.subTest(case=case), self.assertRaises(gate.NotificationConflict):
                    gate.verify(config, transport)
                self.assertEqual(transport.mutations(), [])

    def test_container_apps_null_destination_requires_both_logs_and_owned_workspace(self):
        workspace = "/subscriptions/test/resourceGroups/demo/providers/Microsoft.OperationalInsights/workspaces/example"
        props = {"workspaceId": workspace, "logAnalyticsDestinationType": None,
                 "logs": [{"category": name, "enabled": True}
                          for name in ("ContainerAppConsoleLogs", "ContainerAppSystemLogs")]}
        transport = Mock()
        transport.request.return_value = {"statusCode": 200, "body": {
            "id": "/settings/example", "type": "Microsoft.Insights/diagnosticSettings",
            "name": "example", "properties": props}}

        def verify():
            setting = gate.diagnostics._read_setting(transport, "/settings/example", preserve_destination_type=True)
            gate._delivery_settings(setting, workspace)

        verify()
        for change in ({"workspaceId": workspace + "-other"}, {"logAnalyticsDestinationType": "AzureDiagnostics"},
                       {"logs": props["logs"][:1]}, {"storageAccountId": workspace + "-other"}):
            with patch.dict(props, change), self.assertRaises(gate.NotificationConflict):
                verify()

    def test_existing_extra_diagnostic_destinations_and_categories_are_preserved(self):
        expected = {"workspaceId": "/example", "logAnalyticsDestinationType": "Dedicated",
                    "logs": [{"category": "ContainerAppConsoleLogs", "enabled": True}]}
        gate._delivery_settings(expected, "/example")
        for changed in [{"storageAccountId": "/another"}, {"workspaceId": "/another"},
                        {"metrics": [{"category": "AllMetrics", "enabled": True}]},
                        {"logs": [{"category": "AdditionalLogs", "enabled": True}]}]:
            with self.subTest(changed=changed), self.assertRaises(gate.NotificationConflict):
                gate._delivery_settings({**expected, **changed}, "/example")

    def test_domain_ownership_and_all_four_verifications_are_required(self):
        config = {"resourceStem": "fixture", "subscriptionId": "<AZURE_SUBSCRIPTION_ID>",
                  "resourceGroupNames": {"monitor": "monitor", "svc": "svc"},
                  "monitoring": {"notificationSettings": {"phase": "live"}}}
        domain = "/domains/alerts.example.com"
        keys = ("Domain", "SPF", "DKIM", "DKIM2")
        checks = {key: {"status": "Verified"} for key in keys}
        def read(transport, path, api):
            return {"properties": {"verificationStates": checks}} if path == domain else None
        with patch.object(gate.cleanup, "_notification_read", side_effect=read), patch.object(
                gate.cleanup, "_notification_mail", return_value=[domain]) as owned:
            transport = NotificationTransport({})
            with self.assertRaises(gate.NotificationConflict):
                gate.verify(config, transport)
            owned.return_value = ["/communicationServices/fixture", domain]
            gate.verify(config, transport)
            for key in keys:
                checks[key]["status"] = "NotStarted"
                with self.subTest(key=key), self.assertRaises(gate.NotificationConflict):
                    gate.verify(config, transport)
                checks[key]["status"] = "Verified"
            self.assertEqual(transport.mutations(), [])
