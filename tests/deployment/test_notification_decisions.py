"""Synthetic monitoring decisions, overlap checks and email contract."""
from contextlib import contextmanager
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import unittest

from tests.support.configuration_fixtures import mail_subnet
from tests.support.notification_fixtures import mail_environment
from unittest.mock import Mock, patch
from uuid import UUID

BASE = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(BASE / "apps/notification-worker"), str(BASE / "scripts/operations"), *sys.path]):
    import activity  # delivery.render imports this worker dependency when composing the message.
    import certificates
    import delivery
    import mailer
    import platform_health
    import firewall_ca_shared
from deployment.helpers.configuration import _notification_settings


CHECK = datetime(2026, 5, 1, 0, 30, tzinfo=timezone.utc)
EPOCH = int(CHECK.timestamp())
TTL = {"tls": EPOCH + 45 * 86400, "root": EPOCH + 1600 * 86400, "intermediate": EPOCH + 501 * 86400}


def parameters():
    return {"phase": "live", "dataLocation": "Japan", "domainName": "alerts.example.com", "imageDigest": "sha256:" + "a" * 64}


def recipient_cases():
    """配信処理、構築入力、スキーマで同じ合成宛先を検査する。"""
    domain = ".".join(("a" * 63, "b" * 63, "c" * 50, "example.com"))
    group = [f"notify-{i}@example.com" for i in range(50)]
    yield "one", ["A_b.+%12-@A-1.Example.COM"], True
    yield "fifty", group, True
    yield "254", ["n" * 63 + "@" + domain], True
    yield "empty", [], False
    yield "fifty-one", [*group, "extra@example.com"], False
    yield "255", ["n" * 64 + "@" + domain], False
    yield "duplicate", [group[0], group[0]], False
    yield "casefold", [group[0], group[0].upper()], False
    for invalid in (None, ".a@example.com", "a..b@example.com", "a.@example.com", "a!b@example.com",
                    "a@example", "a@-x.example.com", "a@x-.example.com", "a@x_y.example.com",
                    "a@" + "x" * 64 + ".example.com", "\u212a@example.com", "a@example.com\n"):
        yield "format", [group[0], invalid], False


class NotificationInputTests(unittest.TestCase):
    def test_recipient_contract_matches_sender_and_preserves_order(self):
        from tests.support.configuration_fixtures import fixture
        from deployment.helpers.configuration import normalize_configuration

        env = dict(**mail_environment(), AZURE_CLIENT_ID=str(UUID(int=1)), IDENTITY_ENDPOINT="http://localhost/identity",
                   IDENTITY_HEADER="synthetic", NOTIFICATION_PROFILE="dev", NOTIFICATION_ENABLED="true",
                   NOTIFICATION_MODE="send", NOTIFICATION_PROBE_ONLY="false", NOTIFICATION_DOMAIN="alerts.example.com",
                   NOTIFICATION_ACS_HOST="synthetic." + mailer.ACS_AUDIENCE.split("/")[2])
        config = fixture()
        config["network"]["subnetPrefixes"]["mail"] = mail_subnet()
        config["monitoring"]["enableLogAlerts"] = True
        for case, addresses, valid in recipient_cases():
            with self.subTest(case=case, component="sender"):
                env["NOTIFICATION_RECIPIENTS"] = json.dumps(addresses)
                if valid:
                    self.assertEqual(mailer.Sender(env).addresses, [{"address": a} for a in addresses])
                else:
                    with self.assertRaisesRegex(ValueError, "Invalid delivery configuration"):
                        mailer.Sender(env)
            with self.subTest(component="configuration", case=case):
                config["monitoring"].update(notificationSettings=parameters(),
                                            operatorEmailAddresses=addresses)
                if valid:
                    normalized = normalize_configuration(config)
                    self.assertEqual(normalized["monitoring"]["operatorEmailAddresses"], addresses)
                else:
                    with self.assertRaisesRegex(ValueError, r"monitoring\.operatorEmailAddresses") as error:
                        normalize_configuration(config)
                    self.assertNotIn("@", str(error.exception))

    def test_sender_limits_do_not_change_standard_monitoring_inputs(self):
        from tests.support.configuration_fixtures import fixture
        from deployment.helpers.configuration import normalize_configuration

        config = fixture()
        addresses = [f"ops-{i}@example.com" for i in range(50)] + ["OPS-1@example.com", "a!b@example.com"]
        config["monitoring"].update(enableLogAlerts=True, operatorEmailAddresses=addresses)
        for phase in (None, "prepare", "link"):
            with self.subTest(phase=phase):
                if phase:
                    config["network"]["subnetPrefixes"]["mail"] = mail_subnet()
                    config["monitoring"]["notificationSettings"] = {**parameters(), "phase": phase}
                self.assertEqual(normalize_configuration(config)["monitoring"]["operatorEmailAddresses"], addresses)

    def test_both_schemas_share_the_conditional_recipient_limits(self):
        from deployment.helpers.configuration import NOTIFICATION_SENDER_PHASES
        from tests.support.schema_helpers import read_schema

        public = read_schema("params")
        reference = "#/$defs/notificationRecipientLimits"
        for schema, prefix in ((public, ""), (read_schema("configuration"), "../../params/params.schema.json")):
            monitoring = schema["properties"]["monitoring"]
            self.assertIn({"$ref": prefix + reference}, monitoring["allOf"])
            self.assertTrue(monitoring["properties"]["operatorEmailAddresses"]["uniqueItems"])
        limits = public["$defs"]["notificationRecipientLimits"]
        self.assertIn("notificationSettings", limits["if"]["required"])
        condition = limits["if"]["properties"]["notificationSettings"]
        self.assertCountEqual(condition["properties"]["phase"]["enum"], NOTIFICATION_SENDER_PHASES)
        addresses = limits["then"]["properties"]["operatorEmailAddresses"]
        self.assertEqual(addresses["maxItems"], 50)
        self.assertEqual(addresses["items"]["maxLength"], 254)
        pattern = re.compile(addresses["items"]["pattern"])
        for case, values, valid in recipient_cases():
            if case in ("one", "254", "format"):
                with self.subTest(case=case):
                    self.assertEqual(all(isinstance(v, str) and pattern.search(v) for v in values), valid)

    def test_phase_and_network_schema_contracts_match_the_composed_configuration(self):
        from tests.support.schema_helpers import read_schema
        from deployment.helpers.configuration import NOTIFICATION_PHASES

        public = read_schema("params")["properties"]
        composed = read_schema("configuration")["properties"]
        settings = public["monitoring"]["properties"]["notificationSettings"]
        reference = composed["monitoring"]["properties"]["notificationSettings"]["$ref"]
        self.assertEqual(reference, "../../params/params.schema.json#/properties/monitoring/properties/notificationSettings")
        self.assertCountEqual(settings["properties"]["phase"]["enum"], NOTIFICATION_PHASES)
        self.assertCountEqual(settings["if"]["properties"]["phase"]["enum"], ["live"])
        self.assertIn("imageDigest", settings["then"]["required"])
        self.assertFalse(settings["additionalProperties"])
        for schema in (public, composed):
            prefixes = schema["network"]["properties"]["subnetPrefixes"]
            self.assertNotIn("mail", prefixes["required"])
            pattern = prefixes["properties"]["mail"]["pattern"]
            self.assertRegex("192.0.2.0/27", pattern)
            for invalid in ("192.0.2.0/26", "192.0.2.0/28", "192.0.2.0/27/27"):
                self.assertNotRegex(invalid, pattern)

    def test_settings_schema_is_resolved_offline_for_public_and_composed_inputs(self):
        from tests.support.schema_helpers import local_schema_validator, read_schema
        from tests.support.configuration_fixtures import fixture, public_parameters
        try:
            import jsonschema
        except ImportError:
            self.skipTest("Integration schema dependencies are unavailable")
        for name, source in (("configuration", fixture()), ("params", public_parameters("prod"))):
            validator = local_schema_validator(read_schema(name))
            for phase in ("prepare", "link", "live"):
                with self.subTest(name=name, phase=phase):
                    config = copy.deepcopy(source)
                    settings = {**parameters(), "phase": phase}
                    config["monitoring"]["notificationSettings"] = settings
                    prefixes = config["network"]["subnetPrefixes"]
                    prefixes.pop("mail", None)
                    self.assertFalse(validator.is_valid(config))
                    prefixes["mail"] = mail_subnet().replace("/27", "/28")
                    self.assertFalse(validator.is_valid(config))
                    prefixes["mail"] = mail_subnet()
                    validator.validate(config)
                    without_settings = copy.deepcopy(config)
                    del without_settings["monitoring"]["notificationSettings"]
                    self.assertFalse(validator.is_valid(without_settings))
                    del without_settings["network"]["subnetPrefixes"]["mail"]
                    validator.validate(without_settings)
                    for case, addresses, valid in recipient_cases():
                        # Draft 2020-12 uniqueItems compares exact values. Python checks casefold duplicates.
                        if case == "casefold" or (phase != "live" and case != "fifty-one"):
                            continue
                        with self.subTest(case=case):
                            monitor = {**config["monitoring"], "operatorEmailAddresses": addresses}
                            self.assertEqual(validator.is_valid({**config, "monitoring": monitor}),
                                             valid or phase != "live")
                    settings["imageDigest"] = "sha256:" + "g" * 64
                    self.assertFalse(validator.is_valid(config))
                    del settings["imageDigest"]
                    self.assertEqual(validator.is_valid(config), phase in ("prepare", "link"))

    def test_notification_settings_and_addresses_are_kept_out_of_public_parameters(self):
        from tests.support.configuration_fixtures import fixture
        from deployment.helpers.configuration import normalize_configuration
        from deployment.lifecycle import parameters as arm_parameters
        for phase in ("prepare", "link", "live"):
            with self.subTest(phase=phase):
                config = fixture()
                config["network"]["subnetPrefixes"]["mail"] = mail_subnet()
                settings = {**parameters(), "phase": phase, "senderUsername": "monitor"}
                if phase in ("prepare", "link"):
                    del settings["imageDigest"]
                config["monitoring"].update(notificationSettings=settings, enableLogAlerts=phase == "live")
                result = normalize_configuration(config)
                self.assertEqual(result["monitoring"]["notificationSettings"], settings)
                values = arm_parameters(result, "core")["parameters"]
                public = values["configuration"]["value"]
                self.assertEqual(values["notificationSettings"]["value"], settings)
                self.assertNotIn("notificationSettings", public["monitoring"])
                self.assertNotIn("operatorEmailAddresses", public["monitoring"])
                self.assertEqual(public["network"]["subnetPrefixes"]["mail"], config["network"]["subnetPrefixes"]["mail"])

    def test_phase_digest_log_dependencies_and_untrusted_inputs(self):
        domains = ["api.example.com", "portal.example.com"]
        _notification_settings({}, domains)
        for phase in ("prepare", "link", "live"):
            settings = {**parameters(), "phase": phase}
            values = {"notificationSettings": settings, "enableLogAlerts": True}
            _notification_settings(values, domains)
            if phase == "live":
                with self.subTest(phase=phase), self.assertRaisesRegex(ValueError, "log monitoring"):
                    _notification_settings({**values, "enableLogAlerts": False}, domains)
            else:
                _notification_settings({"notificationSettings": settings}, domains)
            for mismatch in ({"domainName": domains[0]}, {"domainName": "alerts.other.example.com"},
                             {"imageDigest": "latest"}, {"imageDigest": "sha256:" + "A" * 64},
                             {"phase": "invalid"}, {"body": "test"}, {"subject": "test"},
                             {"recipients": ["ops@example.com"]}, {"acsHost": "other.example.com"},
                             {"senderUsername": "ops@example.com"}):
                with self.subTest(phase=phase, mismatch=mismatch), self.assertRaises(ValueError):
                    _notification_settings({**values, "notificationSettings": {**settings, **mismatch}}, domains)
            del settings["imageDigest"]
            if phase == "live":
                with self.subTest(phase=phase), self.assertRaises(ValueError):
                    _notification_settings(values, domains)
            else:
                _notification_settings(values, domains)


class MessageTests(unittest.TestCase):
    def test_only_one_daily_message_after_0930_jst(self):
        state = {}
        signals, daily = certificates.summarize(CHECK, TTL, True, None, tls_live=True)
        for time in (CHECK - timedelta(minutes=1), CHECK, CHECK + timedelta(minutes=5)):
            delivery.plan(state, "dev", time, signals, daily)
            self.assertEqual(len(state.get("outbox", [])), int(time >= CHECK))
        msg, = state["outbox"]
        self.assertIn("日報・正常", msg["subject"])
        for expected in ("公開TLS　残り45日", "中間CA　残り501日", "ルートCA　残り1600日", "自動更新有効"):
            self.assertIn(expected, msg["body"])

    def test_expiry_thresholds_and_automatic_wording(self):
        for kind, thresholds in {"tls": (14, 7), "intermediate": (60, 30), "root": (850, 790)}.items():
            for days, expected in zip((*thresholds, 0), ("警告", "重大", "緊急")):
                with self.subTest(kind=kind, days=days):
                    messages, daily = certificates.summarize(
                        CHECK, {**TTL, kind: EPOCH + days * 86400}, True, "installing", tls_live=True)
                    entry, = [m for m in messages if m["severity"] != "復旧"]
                    self.assertEqual(entry["severity"], expected)
                    self.assertIn("問題が続く場合", entry["action"])
                    self.assertNotIn("移行", entry["action"])
                    self.assertEqual(daily[0], "要確認")

    def test_full_intermediate_lifetime_window_in_daily_report(self):
        for days, extra, expected in [(910, 0, "あと約180日"), (850, 0, "あと約120日"),
                                      (790, 0, "あと約60日"), (730, 1, "あと1日未満"),
                                      (730, 0, "新規発行できません")]:
            with self.subTest(days=days, extra=extra):
                checks = {**TTL, "root": EPOCH + days * 86400 + extra}
                signals, daily = certificates.summarize(CHECK, checks, True, "creating", tls_live=True)
                root, = [m for m in signals if m["key"] == "expiry-root"]
                for text in [daily[1], root["detail"]]:
                    self.assertIn("有効期間730日の中間CA", text)
                    self.assertIn(expected, text)
        checks = {**TTL, "root": EPOCH + 910 * 86400 + 1}
        _, daily = certificates.summarize(CHECK, checks, True, None, tls_live=True)
        self.assertEqual(daily[0], "正常")
        self.assertNotIn("発行できるのは", daily[1])

    def test_unknown_disabled_overlap_and_rollback_are_distinguishable(self):
        for enabled, text in ((None, "確認できません"), (False, "未導入"), (True, "自動更新の対象")):
            signals, _ = certificates.summarize(CHECK, {**TTL, "root": EPOCH + 730 * 86400}, enabled, None, tls_live=True)
            root, = [m for m in signals if m["key"] == "expiry-root"]
            self.assertIn(text, root["action"])
            self.assertIn("新規発行できません", root["detail"])
        for phase, status in (("observing", "更新中"), ("restored", "要確認"), ("completed", "正常")):
            self.assertEqual(certificates.summarize(CHECK, TTL, True, phase, tls_live=True)[1][0], status)
        self.assertEqual(certificates.summarize(CHECK, {}, None, None)[1][0], "確認不能")

    def test_reminders_escalation_and_recovery_never_recover_on_missing(self):
        state = {}
        def emit(minutes, level=None):
            entries = [delivery.signal("service", "接続確認", "通信の状態", "対応", level)] if level else []
            delivery.plan(state, "prod", CHECK + timedelta(minutes=minutes), entries)
        for offset, status in ((0, "警告"), (5, None), (10, "警告"), (15, "重大"), (74, "重大"),
                               (75, "重大"), (1514, "重大"), (1515, "重大"), (1520, "復旧"), (1525, "復旧")):
            emit(offset, status)
        self.assertEqual([m["subject"].split("】")[0] for m in state["outbox"]],
                         ["【警告", "【重大", "【継続・重大", "【継続・重大", "【復旧"])
        self.assertFalse(state["incidents"])

    def test_one_shot_event_and_daily_are_deduplicated(self):
        message = delivery.signal("change", "保護設定が低下", "保存設定が変更されました。", "", "重大", event=True)
        state = {}
        for n in range(2):
            delivery.plan(state, "prod", CHECK + timedelta(hours=n), [message, message])
        self.assertEqual(len(state["outbox"]), 1)
        self.assertFalse(state["incidents"])

    def test_job_errors_stall_and_missed_schedule(self):
        service = Mock(profile="prod", targets={"certificateEnvironment": "tls", "firewallEnvironment": "ca",
                                              "firewallJobs": ["one"], "certificateJobName": "two"})
        service.logs.return_value = [
            {"at": EPOCH - 5401, "kind": "phase", "stage": "staged"},
            {"at": EPOCH - 500, "kind": "tls-failed"}, {"at": EPOCH - 200, "kind": "tls-failed"}]
        notices, daily = certificates.evaluate(service, {}, CHECK)
        self.assertEqual(daily[0], "要確認")
        self.assertTrue({"ca-job", "tls-job", "tls-missing"} <=
                        {m["key"] for m in notices if m["severity"] == "重大"})

    def test_ca_system_failure_waits_for_result_of_the_affected_job(self):
        service = Mock(profile="prod", targets={"certificateEnvironment": "tls", "firewallEnvironment": "ca",
                                              "firewallJobs": ["schedule", "issue", "apply"], "certificateJobName": "tls"})
        state = {}

        def observe(*rows):
            service.logs.return_value = list(rows)
            signals, _ = certificates.evaluate(service, state, CHECK)
            return [signal for signal in signals if signal["key"] == "ca-job"]

        failed = dict(at=EPOCH - 300, job=1, kind="ca-system-failed")
        problem, = observe(failed, failed)
        self.assertIn("ContainerAppSystemLogs", service.logs.call_args.args[0])
        self.assertEqual(problem["severity"], "重大")
        self.assertEqual(observe(), [problem])
        self.assertEqual(observe(dict(at=EPOCH - 30, job=2, kind="ca-result")), [problem])
        self.assertEqual(observe(dict(at=EPOCH - 600, job=1, kind="ca-result")), [problem])
        restored, = observe(dict(at=EPOCH - 30, job=1, kind="ca-result"))
        self.assertEqual(restored["severity"], "復旧")
        for signal in (problem, restored):
            message = delivery.record(EPOCH, signal["kind"], signal["fields"], signal["severity"])
            self.assertIn(signal["title"], delivery.render(message, "prod")["subject"])
        self.assertEqual(observe(failed), [])

    def test_retry_after_ack_loss_does_not_enqueue_the_same_batch_again(self):
        class Memory:
            record = {"schema": 1}
            def read(self, **kwargs):
                return firewall_ca_shared.Snapshot(copy.deepcopy(self.record), "etag")

            @contextmanager
            def lease(self):
                yield self

            def verify_held(self):
                pass

            def replace(self, snapshot, data):
                self.record = copy.deepcopy(data)
                return self.read()
        store, queue = Memory(), Memory()
        queue.record = {"schema": 1, "messages": [], "receipt": None}
        service = Mock(profile="stg", current=CHECK)
        collect = Mock(return_value=([], certificates.UNAVAILABLE, []))
        enqueue = delivery.enqueue

        def lost_ack(*args):
            enqueue(*args)
            raise TimeoutError()

        with patch.object(delivery, "enqueue", side_effect=lost_ack), self.assertRaises(TimeoutError):
            delivery.publish(store, queue, service, collect)
        pending, = store.record["outbox"]
        self.assertEqual(queue.record["messages"], [pending])
        # The sender may already have completed while the observation receipt was missing.
        queue.record["messages"].clear()
        delivery.publish(store, queue, service, collect)
        self.assertFalse(queue.record["messages"])
        self.assertNotIn("outbox", store.record)


class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("notification_job", BASE / "apps/notification-worker/worker.py")
        cls.job = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(BASE / "apps/notification-worker"), str(BASE / "scripts/operations"),
                                       str(BASE / "scripts/deployment/helpers"), *sys.path]):
            spec.loader.exec_module(cls.job)

    def setUp(self):
        import json
        identifier = str(UUID(int=1))
        workspace = "/subscriptions/" + identifier + "/resourceGroups/synthetic/providers/Microsoft.OperationalInsights/workspaces/example"
        self.env = dict(NOTIFICATION_SUBSCRIPTION_ID=identifier, NOTIFICATION_RESOURCE_GROUP="synthetic",
                        NOTIFICATION_STEM="fixture", NOTIFICATION_ENABLED="true", NOTIFICATION_PROFILE="dev",
                        NOTIFICATION_MODE="monitor",
                        AZURE_CLIENT_ID=identifier, IDENTITY_ENDPOINT="http://localhost/identity",
                        IDENTITY_HEADER="fixture", NOTIFICATION_WORKSPACE_ID=workspace,
                        NOTIFICATION_TARGETS=json.dumps(dict(gatewayPublicHost="api.example.com",
                                                              portalPublicHost="portal.example.com")))
        self.api = self.job.Client(self.env)

    def test_monitor_checks_scope_before_reading_azure(self):
        with self.assertRaises(ValueError):
            self.job.Client({**self.env, "NOTIFICATION_ENABLED": "false"})
        with self.assertRaises(ValueError):
            self.job.Client({**self.env, "NOTIFICATION_MODE": "send"})
        with self.assertRaises(ValueError):
            self.api.token("https://example.com/")
        with self.assertRaises(ValueError):
            self.api.arm("/unrelated", "test")
        with self.assertRaises(ValueError):
            self.api.request("https://example.com/", self.job.API)

    def test_matching_expiry_is_not_sufficient_to_identify_served_leaf(self):
        from unittest.mock import MagicMock
        import hashlib
        context = MagicMock()
        peer = context.wrap_socket.return_value.__enter__.return_value
        peer.getpeercert.side_effect = [{"notAfter": "test"}, b"first", {"notAfter": "test"}, b"second"]
        with (patch.object(self.job.ssl, "create_default_context", return_value=context),
              patch.object(self.job.socket, "create_connection", return_value=MagicMock()),
              patch.object(self.job.ssl, "cert_time_to_seconds", return_value=99)):
            self.assertFalse(self.api.serving_tls(99, hashlib.sha256(b"first").hexdigest()))
        self.assertEqual(context.wrap_socket.call_count, 2)

    def test_logs_fail_closed_on_partial_results(self):
        with patch.object(self.api, "request", return_value={"tables": [], "error": {"code": "PartialError"}}):
            with self.assertRaises(ValueError):
                self.api.logs("synthetic")

    def test_measured_minutes_include_unknown_when_telemetry_is_absent(self):
        self.api.current = CHECK
        rows = [{"metadatavalues": [], "data": [{"timeStamp": (CHECK - timedelta(minutes=2)).isoformat(),
                                                  "average": 100}]}]
        with patch.object(self.api, "arm", return_value={"value": [{"timeseries": rows}]}):
            self.assertEqual(self.api.metrics("fixture", "FirewallHealth", 3), [None, None, 100])

    def test_stale_result_is_not_todays_success(self):
        api = Mock(profile="prod", targets={"certificateEnvironment": "tls", "certificateJobName": "test"})
        api.logs.return_value = [{"at": EPOCH - 12 * 3600, "kind": "tls", "expires": TTL["tls"]}]
        api.serving_tls.return_value = True
        _, report = certificates.evaluate(api, {}, CHECK)
        self.assertEqual(report[0], "確認不能")


class ObservationTests(unittest.TestCase):
    def test_recoveries_for_different_relay_errors_identify_the_recovered_reason(self):
        service = Mock()
        targets = {key: "synthetic" for key in ("gateway", "apim", "payloadEventHub", "payloadIndexEnvironment",
                   "payloadIndexJobName", "payloadEnvironment", "payloadAppName")}
        state = {"losses": ["loss-capture_queue_full", "loss-other"]}
        service.logs.side_effect = [[], [{"Accepted": True}], [], [{"SaveStopped": False, "BacklogDelayed": False}],
                                    [], []]
        results = [entry for entry in platform_health.payload(service, targets, state) if entry["key"].startswith("loss-")]
        self.assertEqual(len(results), 2)
        self.assertTrue(all(entry["severity"] == "復旧" for entry in results))
        self.assertEqual(len({entry["detail"] for entry in results}), 2)
        for entry in results:
            mail = delivery.render(delivery.record(EPOCH, entry["kind"], entry["fields"], "復旧"), "dev")
            self.assertIn(entry["detail"], mail["body"])

    def test_api_recovers_on_late_ingestion_without_new_requests(self):
        service, state = Mock(), {}
        idle = [dict(total=0, errors=0, good=0, latest=None)]
        service.logs.side_effect = [
            idle, [{"MissingIntervals": 1}],
            idle, [],
            idle, [{"Arrived": True}],
            idle, [],
        ]
        for minutes, expected in ((0, ["警告"]), (20, ["警告"]), (35, ["復旧"]), (40, [])):
            with self.subTest(minutes=minutes):
                results = list(platform_health.api(service, {"apim": "synthetic"}, state, EPOCH + minutes * 60))
                self.assertEqual([item["severity"] for item in results], expected)
                if minutes < 35:
                    self.assertEqual(state["apiMissing"], EPOCH)
                else:
                    self.assertNotIn("apiMissing", state)
        queries = [call.args[0] for call in service.logs.call_args_list]
        self.assertIn("cutoff = bin(ago(30m), 5m)", queries[1])
        self.assertEqual(len(queries), 8)
        for rate in (queries[0], queries[2], queries[4], queries[6]):
            self.assertIn("TimeGenerated > ago(15m)", rate)
        for lookup in (queries[3], queries[5]):
            self.assertIn(f"AlertedAt = unixtime_seconds_todatetime({EPOCH})", lookup)
            self.assertIn('_ResourceId =~ "synthetic"', lookup)
            self.assertIn("TimeGenerated >= max_of(ago(2d), AlertedAt - 1h)", lookup)
            self.assertIn("ingestion_time() > AlertedAt", lookup)
            self.assertNotIn("ago(15m)", lookup)

    def test_api_rate_hysteresis_and_volume(self):
        for total, failures, expected in ((0, 0, None), (5, 2, None), (6, 3, "重大"), (100, 5, None),
                                          (100, 6, "重大"), (100, 2, None), (100, 1, "復旧")):
            with self.subTest(count=total, errors=failures):
                service = Mock()
                service.logs.side_effect = [[dict(total=total, errors=failures, good=total-failures, latest=None)], []]
                results = list(platform_health.api(service, {"apim": "synthetic"}, {}, EPOCH))
                self.assertEqual([m["severity"] for m in results], [expected] if expected else [])

    def test_two_backends_and_firewall_require_five_real_samples(self):
        service = Mock()
        def samples(name, value):
            return {f"bepool-{name}~behttp-{name}": value}
        service.series.side_effect = [
            {**samples("apim", [1] * 5), **samples("portal", [1, 1, 1, 1, 0])},
            {**samples("apim", [None, 0, 0, 0, 0]), **samples("portal", [1] * 5)}]
        service.metrics.return_value = [99, 100, 99, 99, 99]
        results = list(platform_health.edge(service, {"gateway": "test", "firewall": "test"}))
        self.assertEqual([m["key"] for m in results], ["gateway-portal"])
        self.assertEqual(results[0]["severity"], "緊急")

    def test_audit_gap_recovers_only_on_matching_late_receipt(self):
        service = Mock()
        targets = {key: "synthetic" for key in ("gateway", "apim", "payloadEventHub", "payloadIndexEnvironment",
                   "payloadIndexJobName", "payloadEnvironment", "payloadAppName")}
        state = {"missing": ["synthetic-request"]}
        for late, expected in (([], "重大"), ([{"TraceId": "synthetic-request"}], "復旧")):
            service.logs.side_effect = [[], late, [], [{"SaveStopped": False, "BacklogDelayed": False}], [], []]
            observations = list(platform_health.payload(service, targets, state))
            signal, = [v for v in observations if v["key"] == "audit-gap"]
            self.assertEqual(signal["severity"], expected)
            self.assertNotIn("synthetic-request", str(signal))
