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
    def test_first_deployment_and_resuming_the_same_phase(self):
        trial = {"mail": mail(True), "probe": registration()}
        ready = {"mail": mail()}
        active = {"mail": mail(trigger="Schedule")}
        for phase, existing in [
            (None, {}), ("prepare", {}), ("link", {}), ("job", {}), ("probe", {}),
            ("probe", trial), ("probe", {"probe": registration()}), ("probe", {"mail": mail(True)}),
            ("standby", trial), ("standby", {**ready, "probe": registration()}), ("standby", ready),
            ("live", ready), ("live", active), ("live", {**active, "notify": monitor("monitor")}),
        ]:
            with self.subTest(phase=phase, jobs=list(existing)):
                gate.check_transition(phase, existing, stem=STEM)

    def test_pending_probe_or_running_schedule_cannot_be_abandoned(self):
        trial = {"mail": mail(True), "probe": registration()}
        ready = {"mail": mail()}
        active = {"mail": mail(trigger="Schedule"), "notify": monitor("monitor")}
        for phase, existing in [
            ("live", {}), ("live", trial), ("live", {"mail": mail(True)}),
            ("live", {**ready, "probe": registration()}), ("standby", {}), ("standby", {"mail": mail(True)}),
            ("job", ready), ("prepare", ready), ("link", trial), ("probe", ready),
            ("probe", active), ("standby", active), (None, active), ("job", active),
            ("standby", {"mail": mail(trigger="Schedule")}), ("probe", {"mail": mail(True, "Schedule")}),
            ("probe", {"notify": monitor("monitor")}), ("standby", {**ready, "notify": monitor("monitor")}),
        ]:
            with self.subTest(phase=phase, jobs=list(existing)), self.assertRaises(gate.NotificationConflict):
                gate.check_transition(phase, existing, stem=STEM)

    def test_old_and_current_read_only_trials_must_be_retired_before_probe(self):
        for mode in (None, "trial"):
            existing = {"notify": monitor(mode)}
            gate.check_transition("job", existing, stem=STEM)
            for phase, rest in [("probe", {}), ("standby", {"mail": mail()}), ("live", {"mail": mail()})]:
                with self.subTest(phase=phase, mode=mode), self.assertRaises(gate.NotificationConflict):
                    gate.check_transition(phase, {**existing, **rest}, stem=STEM)
        for trial in [monitor(None, ENABLED="true"), monitor("trial", OUTBOX_URL=REGULAR), monitor("monitor")]:
            with self.assertRaises(gate.NotificationConflict):
                gate.check_transition("job", {"notify": trial}, stem=STEM)

    def test_flags_alone_cannot_authorize_a_queue_change(self):
        duplicate = mail()
        env = duplicate["template"]["containers"][0]["env"]
        env.append(env[0])
        for candidate in [
            mail(OUTBOX_URL=TRIAL), mail(OUTBOX_URL=REGULAR.replace("testegakumi", "other")),
            mail(OUTBOX_URL=REGULAR + "?other"), mail(PROBE_ONLY=None), mail(ENABLED="false"),
            mail(MODE="probe"), mail(trigger="Event"), duplicate, {**mail(), "provisioningState": "Failed"},
            job("notification-sender", "Manual"), {**mail(), "template": {}},
        ]:
            with self.subTest(candidate=candidate), self.assertRaises(gate.NotificationConflict):
                gate.check_transition("live", {"mail": candidate}, stem=STEM)
        for phase, existing in [
            ("probe", {"probe": registration(OUTBOX_URL=REGULAR)}),
            ("standby", {"mail": mail(True), "probe": registration(MODE="send")}),
            ("live", {"mail": mail(), "notify": monitor("monitor", OUTBOX_URL=TRIAL)}),
            ("live", {"mail": mail(), "notify": monitor("monitor", STATE_URL=TRIAL)}),
        ]:
            with self.subTest(phase=phase), self.assertRaises(gate.NotificationConflict):
                gate.check_transition(phase, existing, stem=STEM)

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

    def test_probe_redeploy_does_not_adopt_an_existing_container_or_identity(self):
        config = {"resourceStem": STEM, "subscriptionId": "<AZURE_SUBSCRIPTION_ID>",
                  "resourceGroupNames": {"monitor": "monitor", "svc": "svc"},
                  "productName": "egakumi", "environmentName": "test", "location": "japaneast",
                  "monitoring": {"notificationSettings": {"phase": "probe"}}}
        service, monitoring = (gate.cleanup._rg_id(config, role) for role in ("svc", "monitor"))
        kind = "Microsoft.ManagedIdentity/userAssignedIdentities"
        identity = monitoring + f"/providers/{kind}/id-{STEM}-notify-probe"
        storage = service + "/providers/Microsoft.Storage/storageAccounts/" + STORAGE
        trial = storage + "/blobServices/default/containers/notification-probe"
        domain = "/domains/alerts.example.com"
        resources = {
            identity: resource(identity, kind, {}, location="japaneast"),
            storage: resource(storage, "Microsoft.Storage/storageAccounts", {}, module="svc", location="japaneast"),
            trial: resource(trial, "Microsoft.Storage/storageAccounts/blobServices/containers", {
                "metadata": {"purpose": "notification-probe"}, "publicAccess": "None"}),
            domain: {"properties": {"verificationStates": {
                key: {"status": "Verified"} for key in ("Domain", "SPF", "DKIM", "DKIM2")}}},
        }
        with patch.object(gate.cleanup, "_notification_mail", return_value=["/communicationServices/fixture", domain]):
            gate.verify(config, NotificationTransport(resources))
            for target, section, change in [
                (identity, "tags", {"azd-env-name": "other"}), (storage, "tags", {"module": "other"}),
                (trial, "properties", {"metadata": {}}), (trial, "properties", {"publicAccess": "Blob"}),
                (trial, "properties", {"hasLegalHold": True}),
            ]:
                transport = NotificationTransport(resources)
                transport.resources[target][section].update(change)
                with self.subTest(change=change), self.assertRaises(gate.NotificationConflict):
                    gate.verify(config, transport)
                self.assertEqual(transport.mutations(), [])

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
                  "monitoring": {"notificationSettings": {"phase": "probe"}}}
        domain = "/domains/alerts.example.com"
        keys = ("Domain", "SPF", "DKIM", "DKIM2")
        checks = {key: {"status": "Verified"} for key in keys}
        def read(transport, path, api):
            return {"properties": {"verificationStates": checks}} if path == domain else None
        with patch.object(gate.cleanup, "_notification_read", side_effect=read), patch.object(
                gate.cleanup, "_notification_mail", return_value=[domain]) as owned:
            transport = Mock()
            with self.assertRaises(gate.NotificationConflict):
                gate.verify(config, transport)
            owned.return_value = ["/communicationServices/fixture", domain]
            gate.verify(config, transport)
            for key in keys:
                checks[key]["status"] = "NotStarted"
                with self.subTest(key=key), self.assertRaises(gate.NotificationConflict):
                    gate.verify(config, transport)
                checks[key]["status"] = "Verified"
            transport.request.assert_not_called()
