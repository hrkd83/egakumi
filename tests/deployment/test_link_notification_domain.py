"""専用ドメイン接続の実行前照合、増分配備、結果確認を合成 ARM 応答で試験する。"""
import copy
import io
import json
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from operations import link_notification_domain as cli
from tests.deployment.test_notification_cleanup import NotificationTransport, resource
from tests.support.bicep_helpers import compile_bicep


class LinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = compile_bicep("infra/modules/monitoring/notification-email-link.bicep")

    def setUp(self):
        self.settings = {"phase": "link", "dataLocation": "Japan", "domainName": "alerts.example.com"}
        config = {
            "subscriptionId": "<AZURE_SUBSCRIPTION_ID>", "resourceStem": "test-egakumi",
            "resourceGroupNames": {"monitor": "rg-test-egakumi-monitor"},
            "environmentName": "test", "productName": "egakumi", "monitoring": {"notificationSettings": self.settings},
        }
        self.group = cli.cleanup._rg_id(config, "monitor")
        prefix = self.group + "/providers/Microsoft.Communication/"
        self.email = prefix + "emailServices/email-test-egakumi-abcdefghijklm"
        self.acs = prefix + "communicationServices/acs-test-egakumi-abcdefghijklm"
        self.domain = self.email + "/domains/alerts.example.com"
        deployment = self.group + "/providers/Microsoft.Resources/deployments/test-egakumi-notification-"
        self.prepared, self.target = deployment + "domain", deployment + "link"
        self.transport = NotificationTransport()
        self.data = self.transport.resources
        self.data.update({
            self.group: resource(self.group, "Microsoft.Resources/resourceGroups", {}),
            self.prepared: resource(self.prepared, "Microsoft.Resources/deployments", {
                "provisioningState": "Succeeded", "outputResources": [{"id": self.email}, {"id": self.domain}]}),
            self.email: resource(self.email, "Microsoft.Communication/emailServices", {"dataLocation": "Japan"}),
            self.domain: resource(self.domain, "Microsoft.Communication/emailServices/domains", {
                "domainManagement": "CustomerManaged", "provisioningState": "Succeeded",
                "verificationStates": {key: {"status": "Verified"} for key in ("Domain", "SPF", "DKIM", "DKIM2")},
                "verificationRecords": {"token": "PRIVATE_SENTINEL"},
            }),
        })
        self.args = ["--config", "params.example.json", "--runtime-root", "synthetic-root"]
        self.ctx = cli.OperationContext(Path("params.example.json"), config, {}, object(), self.transport)
        self.locked = False
        self.load = self.enterContext(patch.object(cli.OperationContext, "for_deployment", return_value=self.ctx))
        self.enterContext(patch.object(self.ctx, "locked", side_effect=self.lock))
        self.record = self.enterContext(patch.object(self.ctx, "record"))
        self.compile = self.enterContext(patch.object(cli, "run", return_value=self.template))
        self.sleep = self.enterContext(patch.object(cli.time, "sleep"))
        self.original = self.transport.request
        self.transport.request = self.request
        self.puts = []
        self.after_put = self.finish
        self.statuses = []

    @contextmanager
    def lock(self):
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def values(self):
        return {
            "emailServiceName": self.email.split("/")[-1], "communicationServiceName": self.acs.split("/")[-1],
            "domainName": "alerts.example.com", "dataLocation": "Japan",
            "senderUsername": self.settings.get("senderUsername", "DoNotReply"),
            "tags": self.data[self.domain]["tags"],
        }

    def deployment(self, status):
        self.data[self.target] = resource(self.target, "Microsoft.Resources/deployments", {
            "mode": "Incremental", "provisioningState": status,
            "parameters": {key: {"value": v} for key, v in self.values().items()},
        })

    def finish(self):
        self.deployment("Succeeded")
        self.data[self.acs] = resource(self.acs, "Microsoft.Communication/communicationServices", {
            "provisioningState": "Succeeded", "dataLocation": "Japan", "disableLocalAuth": True,
            "linkedDomains": [self.domain],
        })
        outputs = [{"id": self.acs}]
        if "senderUsername" in self.settings:
            name = self.settings["senderUsername"]
            username = self.domain + "/senderUsernames/" + name
            self.data[username] = {"id": username, "properties": {"username": name}}
            outputs.append({"id": username})
        self.data[self.target]["properties"]["outputResources"] = outputs

    def request(self, method, path, *, body=None, headers=None):
        self.assertTrue(self.locked)
        self.assertEqual(self.load.call_count % 2, 0)
        if method == "PUT":
            self.puts.append((path, body))
            self.after_put()
            return {"statusCode": 201, "headers": {"Retry-After": "8"}}
        self.assertEqual(method, "GET")
        if path.split("?")[0] == self.target and self.statuses:
            status = self.statuses.pop(0)
            if status == "Succeeded":
                self.finish()
            else:
                self.deployment(status)
        return self.original(method, path, body=body, headers=headers)

    def invoke(self, *, execute=False, status="failed"):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main([*self.args, *(["--execute"] if execute else [])])
        self.assertFalse(self.locked)
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], status)
        self.assertEqual(code, int(status not in ("linked", "ready")))
        self.assertTrue(result.keys() <= {"status", "verified", "changed"})
        if status != "failed":
            self.assertIs(type(result["verified"]), int)
            self.assertIs(type(result["changed"]), bool)
        return result

    def test_validation_is_read_only_and_requires_four_verified_records(self):
        self.assertEqual(self.invoke(status="ready"), {"status": "ready", "changed": False, "verified": 4})
        states = self.data[self.domain]["properties"]["verificationStates"]
        for key in ("Domain", "SPF", "DKIM", "DKIM2"):
            with self.subTest(key=key), patch.dict(states, {key: {"status": "VerificationInProgress"}}):
                self.assertEqual(self.invoke(execute=True, status="unverified")["verified"], 3)
        del states["SPF"]
        self.invoke(execute=True, status="unverified")
        self.assertFalse(self.puts)
        self.compile.assert_not_called()
        self.record.assert_not_called()

    def test_submit_once_then_read_back_and_skip_existing_link(self):
        self.data[self.domain]["tags"]["fixture"] = "registration"
        result = self.invoke(execute=True, status="linked")
        self.assertEqual(result, {"status": "linked", "changed": True, "verified": 4})
        self.record.assert_called_once_with("notification-domain-link", result)
        self.sleep.assert_called_once_with(8)
        self.compile.assert_called_once()
        self.assertEqual(self.compile.call_args.args[0], ["az", "bicep", "build", "--file", str(cli.TEMPLATE), "--stdout"])
        self.assertEqual(cli.TEMPLATE.name, "notification-email-link.bicep")
        (path, body), = self.puts
        self.assertEqual(path, self.target + "?api-version=" + cli.DEPLOYMENT_API)
        self.assertEqual(body, {"properties": {
            "mode": "Incremental", "template": self.template,
            "parameters": {key: {"value": value} for key, value in self.values().items()},
        }})
        self.assertNotIn("PRIVATE_SENTINEL", json.dumps(body))
        self.assertFalse(self.invoke(execute=True, status="linked")["changed"])
        self.assertFalse(self.invoke(status="linked")["changed"])
        self.assertEqual(len(self.puts), 1)
        self.compile.assert_called_once()

    def test_custom_sender_is_confirmed_before_reporting_success(self):
        self.settings["senderUsername"] = "alerts"
        self.invoke(execute=True, status="linked")
        self.assertEqual(self.puts[0][1]["properties"]["parameters"]["senderUsername"], {"value": "alerts"})
        del self.data[self.domain + "/senderUsernames/alerts"]
        self.invoke(execute=True)
        self.assertEqual(len(self.puts), 1)

    def test_existing_unowned_or_shared_service_is_never_relinked(self):
        self.finish()
        for key, props in ((self.acs, {"disableLocalAuth": False}), (self.acs, {"linkedDomains": []}),
                           (self.acs, {"linkedDomains": [self.domain, "other"]}),
                           (self.acs, {"dataLocation": "Europe"}), (self.email, {"dataLocation": "Europe"})):
            with self.subTest(key=key, props=props), patch.dict(self.data[key]["properties"], props):
                self.invoke(execute=True)
        for key in (self.group, self.email, self.domain, self.acs):
            with self.subTest(key=key), patch.dict(self.data[key]["tags"], {"azd-product": "other"}):
                self.invoke(execute=True)
        self.data[self.acs + "-other"] = {}
        self.invoke(execute=True)
        self.assertFalse(self.puts)
        self.compile.assert_not_called()

    def test_existing_domain_and_link_use_live_ownership_without_previous_records(self):
        self.finish()
        del self.data[self.prepared]
        for state in ("Succeeded", "Failed", "Canceled"):
            self.data[self.target]["properties"] = {"provisioningState": state, "parameters": {"old": {}}}
            with self.subTest(state=state):
                self.assertFalse(self.invoke(execute=True, status="linked")["changed"])
        del self.data[self.target]
        self.assertFalse(self.invoke(execute=True, status="linked")["changed"])
        self.assertFalse(self.puts)
        self.compile.assert_not_called()

    def test_stale_link_success_does_not_prevent_creating_missing_service(self):
        del self.data[self.prepared]
        self.deployment("Succeeded")
        self.data[self.target]["properties"]["parameters"] = {"old": {}}
        self.assertTrue(self.invoke(execute=True, status="linked")["changed"])
        self.assertEqual(len(self.puts), 1)

    def test_completed_link_must_match_the_submitted_request_while_polling(self):
        def other_inputs():
            self.finish()
            self.data[self.target]["properties"]["parameters"]["domainName"]["value"] = "other.invalid"
        self.after_put = other_inputs
        self.invoke(execute=True)
        self.assertEqual(len(self.puts), 1)
        self.record.assert_not_called()

    def test_wait_skips_stale_result_and_rejects_a_competing_submission(self):
        def reply(correlation, values):
            return {"statusCode": 200, "body": {"id": self.target, "properties": {
                "mode": "Incremental", "provisioningState": "Succeeded", "correlationId": correlation,
                "parameters": {key: {"value": value} for key, value in values.items()}}}}
        values = self.values()
        accepted = reply("new", values)
        old = reply("old", {"other": "stale"})
        ctx = Mock()
        ctx.request.side_effect = [old, accepted, reply("competing", values)]
        cli._wait(ctx, self.target, values, accepted, previous="old")
        self.assertEqual(ctx.request.call_count, 2)
        with self.assertRaisesRegex(cli.OperationError, "changed"):
            cli._wait(ctx, self.target, values, accepted, previous="old")
        self.assertTrue(all(call.args[0] == "GET" for call in ctx.request.call_args_list))

    def test_resume_same_pending_deployment_and_reject_different_inputs(self):
        self.deployment("Running")
        self.invoke(status="pending")
        with patch.dict(self.data[self.target]["properties"]["parameters"]["domainName"], {"value": "other"}):
            self.invoke(execute=True)
        self.statuses = ["Running", "Running", "Succeeded"]
        self.assertFalse(self.invoke(execute=True, status="linked")["changed"])
        self.assertFalse(self.puts)
        self.compile.assert_not_called()

    def test_successful_deployment_requires_correct_readback(self):
        def replace_link():
            self.finish()
            self.data[self.acs]["properties"]["linkedDomains"] = ["other"]
        self.after_put = replace_link
        self.invoke(execute=True)
        self.assertEqual(len(self.puts), 1)
        self.record.assert_not_called()

    def test_failed_or_unknown_submission_is_never_retried(self):
        self.after_put = lambda: self.deployment("Failed")
        self.invoke(execute=True)
        self.assertEqual(len(self.puts), 1)
        self.after_put = Mock(side_effect=TimeoutError("PRIVATE_SENTINEL"))
        self.invoke(execute=True)
        self.assertEqual(len(self.puts), 2)
        self.record.assert_not_called()

    def test_timeout_honours_retry_after_without_resubmission(self):
        self.deployment("Running")
        with patch.object(cli, "poll_delay", return_value=901):
            self.invoke(execute=True)
        self.sleep.assert_not_called()
        self.assertFalse(self.puts)

    def test_recheck_prevents_mutation_after_a_change(self):
        def change(*args, **kwargs):
            self.data[self.domain]["properties"]["verificationStates"].clear()
            return self.template
        self.compile.side_effect = change
        self.invoke(execute=True)
        self.assertFalse(self.puts)

    def test_changed_config_phase_or_unexpected_argument_cannot_trigger_a_write(self):
        self.args.append("--exe")
        self.invoke()
        self.args.pop()
        self.load.assert_not_called()
        with patch.dict(self.settings, {"phase": "prepare"}):
            self.invoke(execute=True)
        changed = copy.copy(self.ctx)
        changed.state = {"other": "PRIVATE_SENTINEL"}
        self.load.side_effect = [self.ctx, changed]
        self.invoke(execute=True)
        self.assertFalse(self.transport.calls)
        self.assertFalse(self.puts)
