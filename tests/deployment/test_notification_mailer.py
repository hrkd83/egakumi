"""Offline tests for the two Blob stores, managed identity and fixed Japanese ACS Email."""
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from tests import REPOSITORY

with patch.object(sys, "path", [str(REPOSITORY / "apps/notification-worker"),
                               str(REPOSITORY / "scripts/operations"), *sys.path]):
    import activity
    import certificates
    import delivery
    import firewall_ca_shared
    import mailer
    import platform_health
    import worker


CHECK = datetime(2030, 4, 1, 1, tzinfo=timezone.utc)
STAMP = int(CHECK.timestamp())
DOMAIN = "alerts.example.com"
HOST = "acs-synthetic.japan." + urlsplit(mailer.ACS_AUDIENCE).hostname
def storage_base(account):
    return f"https://{account}.blob.core.windows.net"


BASE = storage_base("fixture")
QUEUE = BASE + "/notification-outbox/queue.json"
PROBE = BASE + "/notification-probe/queue.json"
CONTACT = "ops@example.com"


class Memory:
    def __init__(self):
        self.data = None
        self.locked = False

    def read(self, **kwargs):
        return firewall_ca_shared.Snapshot(deepcopy(self.data), "etag") if self.data else None

    def initialize(self, data):
        assert self.data is None
        self.data = deepcopy(data)

    @contextmanager
    def lease(self):
        assert not self.locked
        self.locked = True
        try:
            yield self
        finally:
            self.locked = False

    def verify_held(self):
        assert self.locked

    def replace(self, snapshot, data):
        self.verify_held()
        self.data = json.loads(json.dumps(data, allow_nan=False))
        return self.read()


class SenderTests(unittest.TestCase):
    def setUp(self):
        self.queue = Memory()
        self.common = dict(AZURE_CLIENT_ID=str(UUID(int=1)), IDENTITY_ENDPOINT="http://localhost/identity",
                           IDENTITY_HEADER="synthetic", NOTIFICATION_OUTBOX_URL=QUEUE,
                           NOTIFICATION_PROFILE="dev", NOTIFICATION_ENABLED="true")
        self.env = dict(self.common, NOTIFICATION_MODE="send", NOTIFICATION_ACS_HOST=HOST,
                        NOTIFICATION_PROBE_ONLY="true", NOTIFICATION_OUTBOX_URL=PROBE,
                        NOTIFICATION_DOMAIN=DOMAIN, NOTIFICATION_RECIPIENTS=json.dumps([CONTACT]))
        self.record = delivery.record(STAMP, "probe")
        self.sender = mailer.Sender(self.env)
        self.sender.http = Mock()
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.sleep = self.enterContext(patch.object(mailer.time, "sleep"))

    def enqueue(self):
        delivery.enqueue(self.queue, "dev", [self.record], single_probe=True)

    def test_one_probe_from_job_to_configured_acs_then_idle_no_resend(self):
        calls = []
        status_url = ""
        result = iter(("Running", "Succeeded"))

        def request(method, url, **opts):
            nonlocal status_url
            calls.append(method)
            if url.startswith("http://localhost/identity?"):
                query = parse_qs(urlsplit(url).query)
                self.assertEqual(query["resource"], ["https://communication.azure.com/"])
                self.assertEqual(query["client_id"], [self.common["AZURE_CLIENT_ID"]])
                self.assertEqual(opts["headers"], {"X-IDENTITY-HEADER": "synthetic"})
                return 200, {}, json.dumps(dict(access_token=self.common["IDENTITY_HEADER"])).encode()
            self.assertEqual(opts["headers"]["Authorization"], "Bearer synthetic")
            msg, = self.queue.data["messages"]
            self.assertEqual(msg["state"], "submitted")
            if method == "POST":
                self.assertEqual(url, "https://" + HOST + "/emails:send?api-version=2023-03-31")
                operation = opts["headers"]["Operation-Id"]
                self.assertEqual(operation, msg["notificationId"])
                status_url = "https://" + HOST + "/emails/operations/" + operation + "?api-version=2023-03-31"
                payload = json.loads(opts["body"])
                self.assertEqual(payload["senderAddress"], "DoNotReply@" + DOMAIN)
                self.assertEqual(payload["recipients"]["to"], [{"address": CONTACT}])
                self.assertEqual(payload["content"]["subject"], "【配信テスト】【開発】日本語の監視通知")
                self.assertIn("試験時刻", payload["content"]["plainText"])
                self.assertNotIn("html", payload["content"])
                return 202, {"operation-location": status_url, "retry-after": "5"}, b""
            self.assertEqual(url, status_url)
            return 200, {}, json.dumps({"id": msg["notificationId"], "status": next(result)}).encode()

        self.sender.http.request.side_effect = request
        with patch.object(worker, "BlobState", return_value=self.queue), patch.object(
                mailer, "AzureHttp", return_value=self.sender.http):
            worker.run(dict(self.common, NOTIFICATION_MODE="probe", NOTIFICATION_OUTBOX_URL=PROBE))
            self.assertFalse(calls)
            self.assertNotIn("subject", json.dumps(self.queue.data))
            worker.run(self.env)
            worker.run(self.env)
            with self.assertRaises(ValueError):
                worker.run(dict(self.common, NOTIFICATION_MODE="probe", NOTIFICATION_OUTBOX_URL=PROBE))
        self.assertEqual(calls, ["GET", "POST", "GET", "GET"])
        self.assertEqual(self.sleep.call_args_list[0].args, (5,))
        self.assertFalse(self.queue.data["messages"])
        self.assertEqual(self.output.getvalue().splitlines(), [
            "notification-worker:probe-queued", "notification-sender:accepted", "notification-sender:succeeded"])

    def test_probe_and_routine_deliveries_are_isolated(self):
        with patch.object(worker, "BlobState", return_value=self.queue):
            for env in [dict(self.common, NOTIFICATION_MODE="probe"),
                        dict(self.env, NOTIFICATION_OUTBOX_URL=QUEUE),
                        dict(self.env, NOTIFICATION_PROBE_ONLY="false"),
                        dict(self.env, NOTIFICATION_PROBE_ONLY="True")]:
                with self.assertRaises(ValueError):
                    worker.run(env)
            env = dict(self.common, NOTIFICATION_MODE="probe", NOTIFICATION_OUTBOX_URL=PROBE)
            worker.run(env)
            with self.assertRaises(ValueError):
                worker.run(env)
        self.assertEqual(len(self.queue.data["messages"]), 1)
        self.sender.probe_only = False
        with self.assertRaises(ValueError):
            mailer.drain(self.queue, self.sender)
        self.sender.probe_only = True
        for rows in [[self.record, delivery.record(STAMP, "probe")], [delivery.record(STAMP, "daily")]]:
            self.queue.data["messages"] = rows
            with self.assertRaises(ValueError):
                mailer.drain(self.queue, self.sender)
        self.sender.http.request.assert_not_called()

    def test_probe_requires_a_registration_and_delivery_mode_cannot_default_to_live(self):
        with self.assertRaises(ValueError):
            mailer.drain(self.queue, self.sender)
        normal = dict(self.env, NOTIFICATION_OUTBOX_URL=QUEUE)
        del normal["NOTIFICATION_PROBE_ONLY"]
        with self.assertRaises(ValueError):
            worker.run(normal)
        self.enqueue()
        self.queue.data["receipt"] = delivery.record(STAMP, "probe")["notificationId"]
        with self.assertRaises(ValueError):
            mailer.drain(self.queue, self.sender)
        self.sender.http.request.assert_not_called()

    def test_invalid_batches_never_poison_the_routine_queue(self):
        notice = delivery.record(STAMP, "daily")
        delivery.enqueue(self.queue, "dev", [notice])
        unchanged = deepcopy(self.queue.data)
        replacement = delivery.record(STAMP, "daily")
        for messages in [[notice], [replacement, replacement], [self.record], [notice, self.record], []]:
            with self.subTest(count=len(messages)), self.assertRaises(ValueError):
                delivery.enqueue(self.queue, "dev", messages)
            self.assertEqual(self.queue.data, unchanged)

    def test_an_uncertain_submission_allows_the_next_alert_and_is_never_posted_twice(self):
        self.sender.probe_only = False
        first = delivery.record(STAMP, "daily")
        second = delivery.record(STAMP, "platform.api-log", [], "警告")
        delivery.enqueue(self.queue, "dev", [first, second])
        self.sender.tokens[mailer.ACS_AUDIENCE] = "synthetic"
        self.sender.http.request.side_effect = [
            TimeoutError(), (202, {}, b""),
            (200, {}, json.dumps({"id": second["notificationId"], "status": "Succeeded"}).encode()),
            (200, {}, json.dumps({"id": first["notificationId"], "status": "Succeeded"}).encode())]
        with self.assertRaises(RuntimeError):
            mailer.drain(self.queue, self.sender)
        self.assertEqual(self.queue.data["messages"], [{**first, "state": "submitted"}])
        mailer.drain(self.queue, self.sender)
        calls = self.sender.http.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["POST", "POST", "GET", "GET"])
        self.assertEqual([call.kwargs["headers"]["Operation-Id"] for call in calls[:2]],
                         [first["notificationId"], second["notificationId"]])
        self.assertFalse(self.queue.data["messages"])

    def test_long_running_submission_does_not_starve_later_alerts(self):
        self.sender.probe_only = False
        first = delivery.record(STAMP, "daily")
        second = delivery.record(STAMP, "platform.api-log", [], "警告")
        delivery.enqueue(self.queue, "dev", [first, second])
        self.queue.data["messages"][0]["state"] = "submitted"
        self.sender.tokens[mailer.ACS_AUDIENCE] = "synthetic"
        self.sender.http.request.side_effect = [
            (200, {"retry-after": "120"}, json.dumps({"id": first["notificationId"], "status": "Running"}).encode()),
            (202, {}, b""),
            (200, {}, json.dumps({"id": second["notificationId"], "status": "Succeeded"}).encode())]
        with self.assertRaises(RuntimeError):
            mailer.drain(self.queue, self.sender)
        self.assertEqual(self.queue.data["messages"], [{**first, "state": "submitted"}])
        self.assertEqual([call.args[0] for call in self.sender.http.request.call_args_list], ["GET", "POST", "GET"])
        self.sleep.assert_called_once_with(3)

    def test_only_explicit_send_mode_can_request_mail_authority(self):
        with self.assertRaises(ValueError):
            self.sender.token(worker.API)
        with self.assertRaises(ValueError):
            mailer.Identity(self.common).token(mailer.ACS_AUDIENCE)
        for changes in [dict(NOTIFICATION_ENABLED="false"), dict(NOTIFICATION_MODE="test"),
                        dict(NOTIFICATION_MODE="probe", NOTIFICATION_ENABLED="false"),
                        dict(NOTIFICATION_OUTBOX_URL=QUEUE.replace("queue.json", "state.json"))]:
            with self.subTest(changes=changes), self.assertRaises((KeyError, ValueError)):
                worker.run({**self.env, **changes})
        for key, value in [("NOTIFICATION_DOMAIN", "portal.example.com"), ("NOTIFICATION_ACS_HOST", HOST + ".invalid"),
                           ("NOTIFICATION_ACS_HOST", HOST + "/malicious"), ("NOTIFICATION_ACS_HOST", "other@" + HOST),
                           ("NOTIFICATION_RECIPIENTS", "[]"), ("NOTIFICATION_RECIPIENTS", json.dumps(CONTACT)),
                           ("NOTIFICATION_RECIPIENTS", json.dumps([CONTACT + "\n" + CONTACT])),
                           ("NOTIFICATION_SENDER_USERNAME", CONTACT)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                mailer.Sender({**self.env, key: value})

    def test_malformed_records_stop_before_credential_or_acs_access(self):
        self.enqueue()
        for changes in [dict(subject="sentinel"), dict(body="sentinel"), dict(recipients=[CONTACT]),
                        dict(notificationId="../operation"), dict(fields=["sentinel"]), dict(at=True),
                        dict(kind="platform.api-5xx", fields=[1, "sentinel"], level="重大"),
                        dict(kind="platform.capacity", fields=[float("inf")], level="警告"),
                        dict(kind="certificate.ca-job", level="重大",
                             fields=dict(phase="sentinel", enabled=False, stalled=True)),
                        dict(kind="certificate.tls-job", level="重大", fields={"errors": "sentinel"}),
                        dict(kind="daily", fields={"checks": {"tls": "sentinel"}})]:
            self.queue.data["messages"] = [{**delivery.record(STAMP, "probe"), **changes}]
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                delivery.render(self.queue.data["messages"][0], "dev")
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                mailer.drain(self.queue, self.sender)
        self.sender.http.request.assert_not_called()

    def test_uncertain_submission_is_polled_only_and_failure_remains_observable(self):
        self.enqueue()
        self.sender.tokens[mailer.ACS_AUDIENCE] = "synthetic"
        self.sender.http.request.side_effect = [
            TimeoutError(), (404, {}, b""),
            (200, {}, json.dumps({"id": self.record["notificationId"], "status": "Failed"}).encode())]
        for error in [TimeoutError, RuntimeError, RuntimeError, RuntimeError]:
            with self.assertRaises(error):
                mailer.drain(self.queue, self.sender)
        self.assertEqual(self.queue.data["messages"][0]["state"], "failed")
        self.assertEqual([c.args[0] for c in self.sender.http.request.call_args_list], ["POST", "GET", "GET"])

    def test_success_is_reported_only_after_queue_update_and_a_retry_never_resubmits(self):
        self.enqueue()
        self.sender.tokens[mailer.ACS_AUDIENCE] = "synthetic"
        response = (200, {}, json.dumps({"id": self.record["notificationId"], "status": "Succeeded"}).encode())
        self.sender.http.request.side_effect = [(202, {}, b""), response, response]
        replace = self.queue.replace

        def interrupt(snapshot, data):
            if not data["messages"]:
                raise TimeoutError()
            return replace(snapshot, data)

        with patch.object(self.queue, "replace", side_effect=interrupt), self.assertRaises(TimeoutError):
            mailer.drain(self.queue, self.sender)
        self.assertNotIn("notification-sender:succeeded", self.output.getvalue())
        self.assertEqual(self.queue.data["messages"][0]["state"], "submitted")
        mailer.drain(self.queue, self.sender)
        self.assertEqual([call.args[0] for call in self.sender.http.request.call_args_list], ["POST", "GET", "GET"])
        self.assertEqual(self.output.getvalue().count("notification-sender:succeeded"), 1)

    def test_redirect_and_unrelated_operation_never_receive_an_identity_token(self):
        self.sender.tokens[mailer.ACS_AUDIENCE] = "synthetic"
        for status in (302, 202):
            with self.subTest(status=status), self.assertRaises(RuntimeError):
                self.sender.http.request.return_value = (status, {"operation-location": "https://other.example.com"}, b"")
                self.sender.submit(self.record)
        self.sender.http.request.return_value = (200, {}, b'{"id":"other","status":"Succeeded"}')
        with self.assertRaises(RuntimeError):
            self.sender.check(self.record)
        self.assertTrue(all(c.args[1].startswith("https://" + HOST + "/") for c in self.sender.http.request.call_args_list))

    def test_lost_submission_does_not_block_an_unrelated_new_incident(self):
        self.sender.probe_only = False
        self.record = delivery.record(STAMP, "daily")
        next_item = delivery.record(STAMP + 300, "platform.api-log", [], "警告")
        delivery.enqueue(self.queue, "dev", [self.record, next_item])
        self.queue.data["messages"][0]["state"] = "submitted"
        self.sender.tokens[mailer.ACS_AUDIENCE] = "synthetic"
        self.sender.http.request.side_effect = [
            (404, {}, b""), (202, {}, b""),
            (200, {}, json.dumps({"id": next_item["notificationId"], "status": "Succeeded"}).encode())]
        with self.assertRaises(RuntimeError):
            mailer.drain(self.queue, self.sender)
        self.assertEqual(self.queue.data["messages"], [{**self.record, "state": "submitted"}])
        self.assertEqual([c.args[0] for c in self.sender.http.request.call_args_list], ["GET", "POST", "GET"])

    def test_monitor_entry_point_persists_separate_state_and_recovery(self):
        state = Memory()
        identifier = self.common["AZURE_CLIENT_ID"]
        env = dict(self.common, NOTIFICATION_MODE="monitor", NOTIFICATION_SUBSCRIPTION_ID=identifier,
                   NOTIFICATION_STATE_URL=BASE + "/notifications/state.json", NOTIFICATION_STEM="example",
                   NOTIFICATION_RESOURCE_GROUP="synthetic", NOTIFICATION_TARGETS="{}",
                   NOTIFICATION_WORKSPACE_ID="/subscriptions/" + identifier + "/resourceGroups/synthetic/workspaces/mock")
        opened = platform_health._notice("api-log", "警告")
        resumed = platform_health._notice("api-log", "復旧")
        stores = {env["NOTIFICATION_STATE_URL"]: state, QUEUE: self.queue}
        results = [([opened], None, []), ([], None, []), ([resumed], None, [])]
        with (patch.object(worker, "BlobState", side_effect=lambda url, token: stores[url]),
              patch.object(worker, "collect", side_effect=results)):
            for _ in range(3):
                worker.run(env)
        self.assertFalse(state.data["incidents"])
        self.assertEqual([m["level"] for m in self.queue.data["messages"]], ["警告", "復旧"])
        with self.assertRaises(ValueError):
            worker.Client(env).token(mailer.ACS_AUDIENCE)

    def test_distinct_incidents_and_a_transient_outage_survive_deduplication(self):
        service = Mock()
        service.series.side_effect = [
            {"bepool-apim~behttp-apim": [1, 0, 1, 1, 1], "bepool-portal~behttp-portal": [1] * 5},
            {"bepool-apim~behttp-apim": [0] * 5, "bepool-portal~behttp-portal": [0] * 5}]
        service.metrics.return_value = [None, 0, 100, 100, 100]
        alerts = list(platform_health.edge(service, {"gateway": "synthetic", "firewall": "synthetic"}))
        state = {}
        delivery.plan(state, "dev", CHECK, alerts + alerts, structured=True)
        delivery.plan(state, "dev", CHECK + timedelta(minutes=5), alerts, structured=True)
        self.assertEqual([m["kind"] for m in state["outbox"]], ["platform.gateway-apim", "platform.firewall"])
        self.assertEqual([m["level"] for m in state["outbox"]], ["緊急", "緊急"])
        recovered = [platform_health._notice(k, "復旧") for k in ("gateway-apim", "firewall")]
        for minutes in (10, 15):
            delivery.plan(state, "dev", CHECK + timedelta(minutes=minutes), recovered, structured=True)
        self.assertEqual([m["level"] for m in state["outbox"]], ["緊急", "緊急", "復旧", "復旧"])

    def test_monitor_only_sends_templates_and_measurements_across_the_boundary(self):
        state = Memory()
        api = Mock(profile="dev", current=CHECK)
        checks = dict(tls=STAMP + 10 * 86400, intermediate=STAMP + 450 * 86400, root=STAMP + 790 * 86400)
        events, daily = certificates.summarize(CHECK, checks, True, "installing", tls_live=True,
                                               issues=[certificates._issue("tls-job", "重大", errors=2)])
        events += [activity._item("change-private", "grant", event=True),
                   platform_health._notice("api-5xx", "重大", 150, 10),
                   platform_health._notice("loss-other", "重大", 1)]

        def collect(observer, local):
            local["missing"] = ["private"]
            return events, daily, []

        delivery.publish(state, self.queue, api, collect)
        self.assertIn("private", json.dumps(state.data))
        text = json.dumps(self.queue.data, ensure_ascii=False)
        for key in ("private", "subject", "body", "action", "detail", "title", "recipient", "https://"):
            self.assertNotIn(key, text)
        expected = {}
        delivery.plan(expected, api.profile, CHECK, events, daily)
        rebuilt = [delivery.render(m, api.profile) for m in self.queue.data["messages"]]
        self.assertEqual(rebuilt, expected["outbox"])
        self.assertIn("残り790日", rebuilt[-1]["body"])
        self.assertEqual(len(rebuilt), 7)
        api.current += timedelta(minutes=5)
        delivery.publish(state, self.queue, api, collect)
        self.assertEqual(len(self.queue.data["messages"]), 7)

    def test_repeat_retains_highest_level_but_reports_current_observation(self):
        state = {}
        emergency = platform_health._notice("gateway-portal", "緊急")
        degraded = platform_health._notice("gateway-portal", "重大")
        delivery.plan(state, "dev", CHECK, [emergency], structured=True)
        delivery.plan(state, "dev", CHECK + timedelta(hours=1), [degraded], structured=True)
        mail = delivery.render(state["outbox"][-1], "dev")
        self.assertIn("継続・緊急", mail["subject"])
        self.assertIn("一部の接続先", mail["body"])
        self.assertIn("検知から 60 分", mail["body"])


if __name__ == "__main__":
    unittest.main()
