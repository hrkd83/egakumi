"""合成した観測値から全対象の日本語メールを作る。Azure 接続や実送信は行わない。"""
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import re
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from tests import REPOSITORY
from tests.deployment.test_notification_alerts import Fixture
from tests.deployment.test_notification_mailer import CONTACT, DOMAIN, HOST, Memory
from tests.support.notification_fixtures import mail_environment

with patch.object(sys, "path", [str(REPOSITORY / "apps/notification-worker"),
                               str(REPOSITORY / "scripts/operations"), *sys.path]):
    import activity
    import certificates
    import delivery
    import mailer
    import platform_health
    import worker


CHECK = datetime(2030, 4, 1, 0, 30, tzinfo=timezone.utc)
STAMP = int(CHECK.timestamp())
PREVIEW = False


@dataclass(frozen=True)
class Case:
    number: str
    rule: str
    trigger: str
    subject: str
    first: int
    reminders: int
    recovery: int


def checklist(rows):
    def cell(value):
        return str(value).replace("|", r"\|").replace("\n", " ")

    yield "# 日本語の監視通知　実環境の試験票"
    yield ""
    yield "合成試験のみ合格。実送信は0通です。各行は独立した条件で、件数は1宛先あたりの期待値です。"
    yield "障害は初回の1時間後と25時間後に継続、25時間5分後に復旧する例です。日報は1日分です。"
    yield "標準はAzure Monitorの標準メールです。実受信欄には初回・継続・復旧・標準の実数を記録します。"
    yield "payload-capture-backlog は30分間の滞留を監視します。日本語メールの通知条件は notify が保存状況から個別に判定します。"
    yield ""
    yield "| 番号 | 規則 | 条件 | 日本語件名（初回） | 初回 | 継続 | 復旧 | 標準 | 合成 | 設定 | 実受信 |"
    yield "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |"
    for row in rows:
        values = (row.number, row.rule, row.trigger, row.subject, row.first, row.reminders, row.recovery,
                  0, "合格", "未確認", "未確認")
        yield "| " + " | ".join(map(cell, values)) + " |"


def event(operation, target, minute=0, category="Administrative", **settings):
    return dict(TimeGenerated=(CHECK + timedelta(minutes=minute)).isoformat(), CategoryValue=category,
                ResourceId="/fixture/" + target, EventDataId="SYNTHETIC_PRIVATE", OperationNameValue=operation,
                **settings)


def matching(entries, code):
    entry, = [item for item in entries if item["kind"] == code]
    return entry


class NotificationMatrixTests(unittest.TestCase):
    checklist_rows = None

    def setUp(self):
        # 送信ジョブの組み立てる要求をメモリで検査する。認証先、Blob、ACS へ通信しない。
        self.queue = Memory()
        self.transport = self.enterContext(patch.object(mailer, "AzureHttp")).return_value
        self.transport.request.return_value = (202, {}, b"")
        self.sender = mailer.Sender(dict(
            **mail_environment(),
            AZURE_CLIENT_ID=str(UUID(int=1)), IDENTITY_ENDPOINT="http://localhost/identity",
            IDENTITY_HEADER="synthetic", NOTIFICATION_PROFILE="stg", NOTIFICATION_ENABLED="true",
            NOTIFICATION_MODE="send", NOTIFICATION_ACS_HOST=HOST, NOTIFICATION_DOMAIN=DOMAIN,
            NOTIFICATION_RECIPIENTS=json.dumps([CONTACT])))
        self.sender.token = Mock(return_value="synthetic")
        self.sender.check = Mock(return_value=("Succeeded", 0))
        self.enterContext(patch.object(mailer.time, "sleep"))

    def check_mail(self, record, label, *, preview=""):
        mail = delivery.render(record, "qa")
        self.assertTrue(mail["subject"].startswith(f"【{label}】【qa】"), mail["subject"])
        self.assertRegex(mail["body"], r"[ぁ-んァ-ン一-龥]")
        self.assertNotRegex(str(mail), r"SYNTHETIC_PRIVATE|/fixture|https?://|@|[a-f0-9]{32}")
        self.transport.request.reset_mock()
        with redirect_stdout(StringIO()):
            for _ in range(2):
                delivery.enqueue(self.queue, "stg", [record], receipt=record["notificationId"])
                mailer.drain(self.queue, self.sender)
        self.assertEqual(self.queue.data["messages"], [])
        self.transport.request.assert_called_once()
        request = self.transport.request.call_args
        self.assertEqual(request.args[0], "POST")
        self.assertEqual(request.kwargs["headers"]["Operation-Id"], record["notificationId"])
        payload = json.loads(request.kwargs["body"])
        content = payload["content"]
        self.assertEqual(content["subject"], mail["subject"] + "｜sample")
        self.assertEqual(payload["senderAddress"], "DoNotReply@" + DOMAIN)
        self.assertEqual(set(content), {"html", "plainText", "subject"})
        html = content["html"]
        urls = re.findall(r'href="([^"]+)"', html)
        self.assertTrue(urls)
        for url in urls:
            self.assertTrue(url.startswith("https://portal.azure.com/#"))
            self.assertIn(url, content["plainText"])
        self.assertEqual(re.findall(r'src="([^"]+)"', html), ["cid:" + payload["attachments"][0]["contentId"]])
        self.assertIn("<h1", html)
        self.assertIn('scope="row"', html)
        for part in (html, content["plainText"]):
            for text in ("sample (qa)", "製品名", "環境名", "サマリ", "詳細", "確認時刻", "日本時間",
                         "Azure ポータル", "返信できません", label.removeprefix("証明書日報・"),
                         mail["title"], mail["detail"], mail["action"], *mail["notes"]):
                self.assertIn(text, part)
            for row in mail["rows"]:
                for cell in row:
                    self.assertIn(cell, re.sub(r"</?span[^>]*>", "", part))
            if record["elapsed"] is not None:
                self.assertIn(f"{record['elapsed']} 分", part)
            self.assertNotRegex(part, r"SYNTHETIC_PRIVATE|/fixture|<script|https?://(?!portal\.azure\.com/)")
        if PREVIEW and preview:
            print(f"\n{preview}　{record['kind']}\n{content['subject']}\n{content['plainText']}")
        return content["subject"]

    def scenario(self, rule, code, level, problem, recovery=None, *, trigger=None):
        """各事象を独立の履歴で評価する。重複、再通知境界、欠測、復旧を同じ経路で確認。"""
        with self.subTest(rule=rule, code=code, level=level):
            self.assertEqual((problem["kind"], problem["severity"], problem["event"]),
                             (code, level, recovery is None))
            state = {}
            number = f"事象 {self.cases + 1:02d}"
            subjects = []

            def step(minutes, item, label=None, *, preview=False):
                # 同一バッチ内の重複と前回読み込み分の再検出の両方を試験する。
                delivery.plan(state, "stg", CHECK + timedelta(minutes=minutes),
                              [item, item] if item else [], structured=True)
                emitted = state.pop("outbox", [])
                self.assertEqual(len(emitted), int(label is not None), minutes)
                if emitted:
                    heading = f"{number}　{rule}" if preview else ""
                    subjects.append(self.check_mail(emitted[0], label, preview=heading))

            step(0, problem, level, preview=True)
            step(5, problem)
            step(59, None)
            if recovery is None:
                step(60, problem)
                step(1500, problem)
            else:
                self.assertEqual((recovery["key"], recovery["severity"]), (problem["key"], "復旧"))
                step(60, problem, "継続・" + level)
                step(1499, problem)
                step(1500, problem, "継続・" + level)
                step(1505, recovery, "復旧", preview=True)
                step(1510, recovery)
            self.assertFalse(state["incidents"])
            reminders = sum(subject.startswith("【継続・") for subject in subjects)
            recoveries = sum(subject.startswith("【復旧】") for subject in subjects)
            self.rows.append(Case(number, rule, trigger or code, subjects[0],
                                  len(subjects) - reminders - recoveries, reminders, recoveries))
            self.covered.add(rule)
            self.codes.add(code)
            self.cases += 1

    def changes(self):
        azure = Mock(stem="example", subscription="test", targets={"resourceGroups": ["/fixture"],
                     "auditPlatform": "/fixture/archive", "regions": ["global"]})
        roles = "Microsoft.Authorization/roleAssignments/"
        diag = "Microsoft.Insights/diagnosticSettings/"
        export = "Microsoft.OperationalInsights/workspaces/dataExports/"
        storage = "Microsoft.Storage/storageAccounts/"
        network = "Microsoft.Network/networkSecurityGroups/securityRules/"
        admin = sorted(activity._PRIVILEGED)[0]
        # 各行の最後の設定だけが変更。直前までの正常値と同一設定の再適用は通知しない。
        pipeline = "audit-pipeline-changed-"
        for rule, op, target, code, before, after in (
            ("access-changed", roles + "write", "roles", "grant", None, dict(Role=admin)),
            ("access-changed", roles + "delete", "roles", "revoke", None, dict(Role=admin)),
            ("access-changed", roles + "write", "roles", "role", dict(Role="A"), dict(Role="B")),
            ("audit-storage-changed", storage + "delete", "archive", "archive-deleted", None, {}),
            ("audit-storage-changed", storage + "write", "archive", "archive-public", None, dict(PublicBlob=True)),
            ("audit-storage-changed", storage + "write", "archive", "protection", None, dict(SharedKey=True)),
            ("audit-storage-changed", storage + "write", "archive", "retention", dict(Retention=90), dict(Retention=30)),
            ("network-config-changed", network + "delete", "network", "network-deleted", None, {}),
            ("network-config-changed", network + "write", "network", "network-public", None,
             dict(Access="Allow", Direction="Inbound", Source="Internet")),
            (pipeline + "diagnostic-delete", diag + "delete", "diag", "diagnostics-deleted", None, {}),
            (pipeline + "diagnostic-write", diag + "write", "diag", "diagnostics-disabled", None,
             dict(Logs=[{"enabled": False}])),
            (pipeline + "diagnostic-write", diag + "write", "diag", "diagnostics-target",
             dict(Destinations={"workspace": "A"}), dict(Destinations={"workspace": "B"})),
            (pipeline + "export-delete", export + "delete", "export", "export-deleted", None, {}),
            (pipeline + "export-write", export + "write", "export", "export-disabled", None, dict(Enabled=False)),
            (pipeline + "export-write", export + "write", "export", "tables", dict(Tables=["A", "B"]), dict(Tables=["B"])),
            (pipeline + "export-write", export + "write", "export", "export-target",
             dict(Destinations={"export": "A"}), dict(Destinations={"export": "B"})),
            ("access-changed", roles + "write", "roles", "access-failed", None, dict(ActivityStatusValue="Failed")),
            ("network-config-changed", network + "write", "network", "network-failed", None,
             dict(ActivityStatusValue="Failed")),
            ("audit-storage-changed", storage + "write", "archive", "archive-failed", None,
             dict(ActivityStatusValue="Failed")),
            (pipeline + "diagnostic-delete", diag + "delete", "diag", "diagnostics-failed", None,
             dict(ActivityStatusValue="Failed")),
            (pipeline + "export-delete", export + "delete", "export", "export-failed", None,
             dict(ActivityStatusValue="Failed")),
        ):
            with self.subTest(change=code):
                state = {}
                if before:
                    azure.logs.return_value = [event(op, target, i, **before) for i in (-3, -2)]
                    self.assertEqual(activity._activity(azure, state, CHECK), [])
                azure.logs.return_value = [event(op, target, **after)]
                notice, = activity._activity(azure, state, CHECK)
                self.scenario(rule, "activity." + code, "重大", notice)
                self.assertEqual(activity._activity(azure, state, CHECK), [])

        # 通常の構築資材を2回適用。ログ原文、イベント識別子はメールに含めない。
        azure.logs.return_value = [
            event(op + "write", target, i, **settings)
            for i in (-1, 0)
            for op, target, settings in (
                (roles, "roles", dict(Role="reader")),
                (network, "network", dict(Access="Allow", Direction="Inbound", Source="VirtualNetwork")),
                (storage, "archive", dict(PublicBlob=False)),
                (diag, "diag", dict(Logs=[{"enabled": True}])),
                (export, "export", dict(Tables=["A"], Enabled=True)),
            )
        ]
        self.assertEqual(activity._activity(azure, {}, CHECK), [])
        self.rows.append(Case("抑止 01", "Activity Log", "通常の同一構成を2回配備", "送信なし", 0, 0, 0))

    def azure_health(self):
        resources = ("gateway", "apim", "firewall")
        azure = Mock(subscription="test", targets={name: "/fixture/" + name for name in resources})
        for name in resources:
            for status in ("Degraded", "Unavailable"):
                state = {}
                azure.logs.return_value = [event("", name, -10, category="ResourceHealth", Health=status)]
                issue, = activity._activity(azure, state, CHECK)
                azure.logs.return_value = [event("", name, category="ResourceHealth", Health="Available")]
                good, = activity._activity(azure, state, CHECK)
                self.scenario("resource-health", f"activity.{name}-{status}", "重大", issue, good)
        for incident, code in (("Incident", "service-Degraded"), ("Security", "service-Degraded"),
                               ("ActionRequired", "action-Degraded"), ("PlannedMaintenance", "maintenance")):
            state = {}
            args = dict(category="ServiceHealth", Incident=incident, Tracking="SYNTHETIC_PRIVATE",
                        Services=[{"ServiceName": "Azure Monitor"}])
            azure.logs.return_value = [event("", "service", -1, Status="Active", **args)]
            issue, = activity._activity(azure, state, CHECK)
            if code == "maintenance":
                self.scenario("service-health", "activity." + code, "お知らせ", issue)
            else:
                azure.logs.return_value = [event("", "service", Status="Resolved", **args)]
                good, = activity._activity(azure, state, CHECK)
                self.scenario("service-health", "activity." + code, "重大", issue, good, trigger=incident)

    def transfer(self):
        azure = Mock(stem="fixture", targets={"workspace": "logs", "payloadEventHub": "capture", "appi": "insights"})
        state = {}
        azure.series.side_effect = [{"export-fixture-audit": [1] + [0] * 15}, {}, {}, {"export-fixture-audit": [1]}]
        issue, = activity._export(azure, state, CHECK)
        good, = activity._export(azure, state, CHECK + timedelta(minutes=5))
        self.scenario("law-export-failed", "activity.law-export-failed", "重大", issue, good)
        for immediate in (False, True):
            state = {}
            at = (CHECK - timedelta(minutes=0 if immediate else 15)).isoformat()
            azure.logs.return_value = [dict(LatestFailure=at, Urgent=at if immediate else None)]
            issue, = activity._capture(azure, state, CHECK)
            azure.logs.return_value = [dict(Saved=(CHECK + timedelta(minutes=1)).isoformat())]
            good, = activity._capture(azure, state, CHECK + timedelta(minutes=5))
            self.scenario("payload-capture-failed", "activity.payload-capture-failed", "重大", issue, good,
                          trigger="即時判定" if immediate else "失敗後15分未解消")

        azure.arm.return_value = {"DataVolumeCap": {"Cap": 10, "ResetTime": 14}}
        for amount, level in ((8, "警告"), (10, "重大")):
            azure.logs.return_value = [dict(Samples=1, Bytes=amount * 1_000_000_000)]
            issue, = activity._ingestion(azure, CHECK)
            self.scenario("daily-cap", "activity.ingestion", level, issue, trigger=f"日次上限の{amount * 10}%")

        state = {}
        def rolling(condition):
            record = dict(targetResource=azure.targets["workspace"], alertRule="la-fixture-appi-ingestion-high",
                          startDateTime=CHECK.isoformat(), monitorCondition=condition)
            azure.arm.return_value = {"value": [{"properties": {"essentials": record}}]}
            notice, = activity._rolling_ingestion(azure, state, CHECK)
            return notice
        self.scenario("appi-ingestion-high", "activity.ingestion-24h", "警告", rolling("Fired"), rolling("Resolved"))

    def edge_and_api(self):
        azure = Mock()
        targets = dict(gateway="example", firewall="example", apim="example", apimPremium=True)

        def edge(up, down, firewall):
            def pools(value):
                return {f"bepool-{p}~behttp-{p}": [value] * 5 for p in ("apim", "portal")}
            azure.series.side_effect = [pools(up), pools(down)]
            azure.metrics.return_value = [firewall] * 5
            return {entry["key"]: entry for entry in platform_health.edge(azure, targets)}

        healthy = edge(1, 0, 100)
        for level, abnormal, gateway_rule, firewall_rule in (
            ("重大", edge(1, 1, 90), "agw-unhealthy-backend", "firewall-unhealthy"),
            ("緊急", edge(0, 1, 0), "agw-no-healthy-backend", "firewall-unavailable"),
        ):
            for item in ("gateway-apim", "gateway-portal", "firewall"):
                self.scenario(firewall_rule if item == "firewall" else gateway_rule,
                              "platform." + item, level, abnormal[item], healthy[item])

        state = {}
        azure.metrics.side_effect = [[81] * 15, [69] * 15]
        azure.logs.side_effect = [
            [dict(total=100, errors=6, good=94, latest=None)], [{"MissingIntervals": 1}],
            [dict(total=100, errors=1, good=99, latest="arrived")], [{"Arrived": True}],
        ]
        issues = list(platform_health.api(azure, targets, state, STAMP))
        good = list(platform_health.api(azure, targets, state, STAMP + 300))
        for rule, code, level in (("apim-capacity-high", "platform.capacity", "警告"),
                                  ("api-failure-rate", "platform.api-5xx", "重大"),
                                  ("apim-gateway-logs-missing", "platform.api-log", "警告")):
            self.scenario(rule, code, level, matching(issues, code), matching(good, code))

    def audit(self):
        azure = Mock()
        accounts = [f"/fixture/group/storage/monitor/providers/Storage/accounts/{name}"
                    for name in ("platform", "document", "foundry")]
        targets = dict(auditPlatform=accounts[0], auditDocument=accounts[1], auditFoundry=accounts[2:])
        azure.metrics.side_effect = [[98] * 15] * 3 + [[100] * 15] * 3
        azure.logs.side_effect = [[{"failed": 1, "ok": 0}], [{"failed": 0, "ok": 1}]]
        problems = list(platform_health.blob(azure, targets))
        healthy = list(platform_health.blob(azure, targets))
        for name, issue, good in zip(("platform", "document-intelligence", "foundry-primary-test", "write"),
                                     problems, healthy, strict=True):
            if name == "write":
                self.scenario("audit-write-failed", "platform.blob-write", "重大", issue, good)
            else:
                self.scenario(f"audit-{name}-blob-availability", "platform.blob", "重大", issue, good)

        targets = {key: "fixture" for key in ("gateway", "apim", "payloadEventHub", "payloadIndexEnvironment",
                                               "payloadIndexJobName", "payloadEnvironment", "payloadAppName")}
        state = {}
        loss = [dict(reason=reason, n=1) for reason in platform_health.LOSS_REASONS]
        gap = [dict(TraceId="SYNTHETIC_PRIVATE")]
        stalled = [dict(SaveStopped=True, BacklogDelayed=False)]
        delayed = [dict(SaveStopped=False, BacklogDelayed=True)]
        clear = [dict(SaveStopped=False, BacklogDelayed=False, Cleared=True)]
        azure.logs.side_effect = [
            loss, gap, stalled, [dict(errors=1)], [],
            [], [dict(Accepted=True)], gap, [], clear, [], [dict(lag=120), dict(lag=0)],
            [], [], delayed, [], [dict(lag=1801)],
        ]
        problems = list(platform_health.payload(azure, targets, state))
        healthy = list(platform_health.payload(azure, targets, state))
        warnings = list(platform_health.payload(azure, targets, state))
        for rule, code in (("payload-audit-gap", "audit-gap"), ("payload-index-failed", "index"),
                           *(("payload-audit-loss", "loss-" + reason) for reason in platform_health.LOSS_REASONS)):
            kind = "platform." + code
            self.scenario(rule, kind, "重大", matching(problems, kind), matching(healthy, kind))
        self.scenario("payload-index-stale", "platform.index", "警告",
                      matching(warnings, "platform.index"), matching(healthy, "platform.index"))

        # 同じ CaptureBacklog を使い、notify は保存件数も含めて停止と滞留を区別する。
        rule = "payload-capture-backlog"
        kind = "platform.capture-progress"
        for source, level, duration, trigger in (
            (problems, "重大", "15分", "保存待ちがあり15分間保存が停止"),
            (warnings, "警告", "90分", "保存待ちが90分間継続"),
        ):
            notice = matching(source, kind)
            self.assertIn(duration, notice["detail"])
            self.scenario(rule, kind, level, notice, matching(healthy, kind), trigger=trigger)

        # 両条件が同時に成立しても重大1件。次回の欠測で復旧を通知しない。
        azure.logs.side_effect = [
            [], [], [dict(SaveStopped=True, BacklogDelayed=True)], [], [dict(lag=0)],
            [], [], [dict(SaveStopped=False, BacklogDelayed=False, Cleared=False)], [], [dict(lag=0)],
        ]
        combined, = platform_health.payload(azure, targets, state)
        self.assertEqual((combined["kind"], combined["severity"]), (kind, "重大"))
        missing = list(platform_health.payload(azure, targets, state))
        self.assertEqual(missing, [])
        state = {}
        delivery.plan(state, "stg", CHECK, [matching(warnings, kind), combined], structured=True)
        delivery.plan(state, "stg", CHECK + timedelta(minutes=5), missing, structured=True)
        self.assertIn(combined["key"], state["incidents"])
        issue, = state["outbox"]
        self.assertEqual((issue["kind"], issue["level"]), (kind, "重大"))
        subject = self.check_mail(issue, "重大", preview="集約 01　" + rule)
        self.rows.append(Case("集約 01", rule, "保存停止と滞留を同時検知後に欠測", subject, 1, 0, 0))

    def certificate_jobs(self):
        azure = Mock(profile="prod", targets=dict(certificateEnvironment="cert", firewallEnvironment="ca",
                     firewallJobs=["schedule", "issue", "apply"], certificateJobName="tls-check"))
        tls = dict(kind="tls", at=STAMP - 10, expires=STAMP + 45 * 86400)
        ca = [dict(kind="root", enabled=True, at=STAMP - 20, expires=STAMP + 1600 * 86400),
              dict(kind="intermediate", at=STAMP - 15, expires=STAMP + 501 * 86400)]
        complete = dict(kind="phase", at=STAMP, stage="completed")
        azure.serving_tls.return_value = True
        azure.logs.return_value = [*ca, tls, complete]
        healthy, daily = certificates.evaluate(azure, {}, CHECK)
        self.daily("正常", daily)
        self.covered.update(("public-tls-normal", "firewall-ca-normal"))
        for phase, status in (("observing", "更新中"), ("restored", "要確認")):
            azure.logs.return_value = [*ca, tls, dict(complete, stage=phase)]
            self.daily(status, certificates.evaluate(azure, {}, CHECK)[1])
        self.daily("確認不能", certificates.UNAVAILABLE)
        state = {}
        azure.logs.return_value = [*ca, tls, dict(kind="ca-system-failed", job=1, at=STAMP - 5)]
        failed, _ = certificates.evaluate(azure, state, CHECK)
        azure.logs.return_value = [*ca, tls, dict(kind="ca-result", job=1, at=STAMP)]
        resolved, _ = certificates.evaluate(azure, state, CHECK)
        kind = "certificate.ca-job"
        self.scenario("firewall-ca-execution", kind, "重大", matching(failed, kind), matching(resolved, kind),
                      trigger="CAジョブの実行基盤の障害")
        for rule, code, records, state, level in (
            ("certificate-worker-failed", "tls-job", [*ca, tls, dict(kind="tls-failed", at=STAMP)], {}, "警告"),
            ("certificate-worker-stale", "tls-missing", ca, {}, "重大"),
            ("tls-live", "tls-live", [*ca, tls], {"tlsMismatchSince": STAMP - 3600}, "重大"),
            ("ca-check", "ca-check", [tls], {}, "警告"),
            ("firewall-ca-execution", "ca-job", [*ca, tls, dict(kind="ca-failed", at=STAMP)], {}, "重大"),
            ("firewall-ca-execution", "ca-job", [*ca, tls, dict(complete, stage="restored")], {}, "重大"),
        ):
            azure.serving_tls.return_value = code != "tls-live"
            azure.logs.return_value = records
            kind = "certificate." + code
            problems, _ = certificates.evaluate(azure, state, CHECK)
            trigger = None
            if code == "ca-job":
                trigger = "切り戻し" if records[-1].get("stage") == "restored" else "CAの更新失敗"
            self.scenario(rule, kind, level, matching(problems, kind), matching(healthy, kind), trigger=trigger)

        for key, (warn, critical) in certificates.LIMITS.items():
            kind = "certificate.expiry-" + key
            for days, level in ((warn, "警告"), (critical, "重大"), (0, "緊急")):
                checks = {name: STAMP + offset * 86400 for name, offset in
                          (("tls", 45), ("root", 1600), ("intermediate", 501))}
                checks[key] = STAMP + days * 86400
                notices, _ = certificates.summarize(CHECK, checks, True, "installing", tls_live=True)
                self.scenario("certificate-expiry-near" if key == "tls" else "firewall-ca-execution",
                              kind, level, matching(notices, kind), matching(healthy, kind),
                              trigger=f"{certificates.NAMES[key]} 残り{days}日")

    def daily(self, status, report):
        state = {}
        for offset in (-1, 0, 5, 1440):
            delivery.plan(state, "stg", CHECK + timedelta(minutes=offset), [], report, structured=True)
            self.assertEqual(len(state.get("outbox", [])), int(offset >= 0) + int(offset >= 1440))
        self.daily_count += 1
        number = f"日報 {self.daily_count:02d}"
        subject = self.check_mail(state["outbox"][0], "証明書日報・" + status, preview=number + "　" + status)
        self.rows.append(Case(number, "public-tls-normal / firewall-ca-normal", status, subject, 1, 0, 0))
        if status == "正常":
            body = delivery.render(state["outbox"][0], "stg")["body"]
            for days in (45, 1600, 501):
                self.assertIn(f"残り{days}日", body)

    def jobs(self):
        for job in ("monitor", "send", "watch"):
            for failed in (True, False):
                record = Memory()
                store = Mock(return_value=record)
                worker._heartbeat(store, job, STAMP - (0 if failed else 900), failed)
                issue, = worker._health(store, job, CHECK, {})
                worker._heartbeat(store, job, STAMP + 300, False)
                healthy, = worker._health(store, job, CHECK + timedelta(minutes=5), {})
                self.scenario(job, "health." + job, "重大", issue, healthy,
                              trigger="実行失敗" if failed else "15分間正常終了なし")

    def test_escalation_resets_the_reminder_clock(self):
        state = {}
        for offset, value, label in ((0, 60, "警告"), (5, 30, "重大"), (10, 0, "緊急"),
                                     (65, 0, None), (70, 0, "継続・緊急"), (75, 501, "復旧")):
            at = CHECK + timedelta(minutes=offset)
            notices, _ = certificates.summarize(
                at, {"intermediate": int(at.timestamp()) + value * 86400}, True, "rotated")
            delivery.plan(state, "stg", at, notices, structured=True)
            emitted = state.pop("outbox", [])
            self.assertEqual(len(emitted), int(label is not None))
            if emitted:
                self.check_mail(emitted[0], label)

    def test_all_alerts(self):
        self.covered, self.codes, self.cases = set(), set(), 0
        self.daily_count, self.rows = 0, []
        for group in (self.changes, self.azure_health, self.transfer, self.edge_and_api, self.audit,
                      self.certificate_jobs, self.jobs):
            with self.subTest(group=group.__name__):
                group()
        rules = set(Fixture().by_key)
        extras = {"daily-cap", "tls-live", "ca-check", "monitor", "send", "watch"}
        self.assertEqual(self.covered, rules | extras)
        catalog = {"activity." + key for key in activity._CHANGES | activity._TRANSFERS}
        catalog.update("activity." + key + "-Degraded" for key in activity._HEALTH)
        catalog.update("platform.loss-" + key for key in platform_health.LOSS_REASONS)
        catalog.update("certificate.expiry-" + key for key in certificates.NAMES)
        self.assertEqual(catalog - self.codes, set())
        self.assertEqual(self.daily_count, 4)
        self.assertEqual(len(self.rows), self.cases + self.daily_count + 2)
        self.assertEqual(len({(row.rule, row.trigger) for row in self.rows}), len(self.rows))
        listed = {key for row in self.rows for key in row.rule.split(" / ")}
        self.assertEqual(listed, self.covered | {"Activity Log"})
        if self.checklist_rows is not None:
            self.checklist_rows.extend(self.rows)
        if PREVIEW:
            print(f"\n合成試験　切替対象 {len(rules)} 規則、事象 {self.cases} 例、証明書日報 4 例、実送信 0 通")


if __name__ == "__main__":
    if "--checklist" in sys.argv:
        if sys.argv[1:] != ["--checklist"]:
            raise SystemExit("--checklist は単独で指定してください。")
        rows = NotificationMatrixTests.checklist_rows = []
        with redirect_stdout(StringIO()):
            result = unittest.main(argv=sys.argv[:1], exit=False).result
        if not result.wasSuccessful() or result.skipped or result.expectedFailures or not rows:
            raise SystemExit(1)
        print("\n".join(checklist(rows)))
        raise SystemExit(0)
    if "--preview" in sys.argv:
        PREVIEW = True
        sys.argv.remove("--preview")
    unittest.main()
