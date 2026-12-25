"""Summarize only scheduled certificate checks and verified live versions."""
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from delivery import JST, signal
from firewall_ca_shared import INTERMEDIATE_DAYS, ROOT_CRITICAL_DAYS, ROOT_RENEWAL_DAYS, ROOT_WARNING_DAYS

NAMES = {"tls": "公開TLS", "intermediate": "Firewall中間CA", "root": "FirewallルートCA"}
LIMITS = {"tls": (14, 7), "intermediate": (60, 30), "root": (ROOT_WARNING_DAYS, ROOT_CRITICAL_DAYS)}
PHASES = {"creating": "新しい鍵を準備中", "key-created": "新しい鍵を作成済み",
          "issued": "新しいルートを発行済み", "staged": "中間CAを発行済み",
          "installing": "新旧ルートの信頼を設定中", "trusted": "新旧ルートの信頼を確認済み",
          "observing": "切り替え済み・旧ルートを併用して経過確認中",
          "daily-checked": "日次確認済み・旧ルートの信頼解除待ち",
          "retiring": "旧ルートの信頼を解除中", "completed": "旧ルートの信頼解除と通信確認が完了",
          "restored": "旧版へ切り戻し・更新未完了", "reverting": "旧版へ切り戻し中",
          "rollback": "切り戻し後の信頼設定を確認中", "waiting-for-gateway": "Gatewayの反映待ち",
          "renewal-requested": "中間CAの発行待ち", "renewal-queued": "発行待ち",
          "renewal-in-progress": "中間CAの更新中", "candidate-issued": "中間CAの適用待ち",
          "rotated": "中間CAの切り替え・通信確認が完了"}
AUTO = "自動更新の対象です。問題が続く場合は更新処理を調査してください。"


def _action(kind, enabled):
    if kind != "root" or enabled is True:
        return AUTO
    if enabled is False:
        return "ルートCAの自動更新は未導入です。計画的な移行の準備状況をご確認ください。"
    return "自動更新の設定を確認できません。日次処理と設定をご確認ください。"


def _issue(key, level, **fields):
    return signal(key, *describe(key, level, fields), level, kind="certificate." + key, fields=fields)


def _flags(enabled, phase):
    if ((enabled is not None and type(enabled) is not bool)
            or (phase is not None and phase != "not-due" and phase not in PHASES)):
        raise ValueError("Unknown certificate status")


def describe(kind, level, fields):
    """Rebuild each certificate operation notice from an enum and bounded measurements."""
    recovered = level == "復旧"
    if kind == "ca-job":
        if set(fields) == {"execution"} and fields["execution"] is True:
            if recovered:
                return "Firewallの証明書ジョブが正常化", "異常が発生したジョブの実行結果を確認しました。", ""
            return ("Firewallの証明書ジョブで実行エラー", "定期ジョブの起動または実行時に異常を検知しました。",
                    "イメージ取得とジョブの実行履歴をご確認ください。" + AUTO)
        if set(fields) != {"phase", "stalled", "enabled"} or type(fields["stalled"]) is not bool:
            raise ValueError("Unexpected certificate status")
        enabled, phase = fields["enabled"], fields["phase"]
        _flags(enabled, phase)
        if recovered:
            return "Firewallの証明書更新が完了", PHASES[phase], ""
        detail = "更新が予定時間内に進んでいません。" if fields["stalled"] else "更新が完了していません。"
        action = _action("root", enabled) if phase in ("reverting", "rollback", "restored") else AUTO
        return "Firewallの証明書更新に要確認", detail + PHASES.get(phase, ""), action
    if kind == "tls-job" and not recovered:
        if set(fields) != {"errors"} or type(fields["errors"]) is not int or not 1 <= fields["errors"] <= 100000:
            raise ValueError("Invalid certificate failure count")
        return "公開TLSの自動更新に失敗", f"更新処理が{fields['errors']}回連続で失敗しています。", AUTO
    if fields != {}:
        raise ValueError("Unexpected certificate fields")
    if kind == "tls-live":
        if recovered:
            return "公開TLSの配信を確認", "両方の公開先で配信中の証明書が発行記録と一致しました。", ""
        return "公開TLSの配信を確認できません", "発行済みの証明書を両方の公開先で確認できていません。", AUTO
    if kind == "tls-job":
        return "公開TLSの更新処理が正常化", "更新結果と配信中の証明書を確認しました。", ""
    if kind == "tls-missing":
        if recovered:
            return "公開TLSの定期確認が再開", "成功記録と配信を確認しました。", ""
        return "公開TLSの定期確認が未着", "予定時刻から75分以上、成功記録が届いていません。", "確認ジョブとログ配送を調査してください。"
    if kind == "ca-check":
        if recovered:
            return "Firewallの証明書確認が再開", "両方の期限と設定を確認しました。", ""
        return "Firewallの証明書確認が未完了", "本日の有効期限または更新設定を確認できません。", "日次ジョブとログ配送をご確認ください。"
    raise ValueError("Unknown certificate notice")


def replay(current, fields):
    """Re-evaluate dates at the observation time even when delivery was delayed."""
    if not isinstance(fields, dict) or set(fields) != {"checks", "enabled", "phase", "live", "inspected", "issues"}:
        raise ValueError("Unexpected certificate report")
    _flags(fields["enabled"], fields["phase"])
    checks = fields["checks"]
    if (not isinstance(checks, dict) or not checks.keys() <= NAMES.keys()
            or any(v is not None and (type(v) is not int or not 0 <= v < 4102444800) for v in checks.values())
            or (fields["live"] is not None and type(fields["live"]) is not bool)
            or type(fields["inspected"]) is not bool
            or not isinstance(fields["issues"], list) or len(fields["issues"]) > 5):
        raise ValueError("Invalid certificate measurements")
    issues = []
    for issue in fields["issues"]:
        if (not isinstance(issue, dict) or set(issue) != {"key", "level", "fields"}
                or issue["level"] not in ("警告", "重大") or not isinstance(issue["fields"], dict)):
            raise ValueError("Invalid certificate issue")
        issues.append(_issue(issue["key"], issue["level"], **issue["fields"]))
    return summarize(current, checks, fields["enabled"], fields["phase"], tls_live=fields["live"],
                     issues=issues, inspected=fields["inspected"])


class Report(NamedTuple):
    status: str
    body: str
    fields: dict | None
    rows: list[tuple[str, str, str, str]]
    notes: list[str]
    action: str


UNAVAILABLE = Report("確認不能", "証明書の期限と更新状況を取得できません。監視ジョブとログ経路をご確認ください。",
                     None, [], [], "監視ジョブとログ経路をご確認ください。")


def summarize(current, checks, enabled, phase, *, tls_live=None, issues=None, inspected=True):
    report = {"checks": checks, "enabled": enabled, "phase": phase, "live": tls_live, "inspected": inspected,
              "issues": [{"key": i["key"], "level": i["severity"], "fields": i["fields"]}
                         for i in issues or [] if i["severity"] != "復旧"]}
    notices = list(issues or [])
    lines, labels, rows = [], [], []
    progress = PHASES.get(phase)
    active = phase in PHASES and phase not in ("completed", "rotated", "restored", "rollback", "reverting")
    for kind, title in NAMES.items():
        if not inspected and kind != "tls":
            continue
        value = checks.get(kind)
        if value is None:
            lines.append(f"{title}　残日数を確認できません")
            rows.append((title, "確認不能", "―", "期限を取得できません"))
            labels.append("確認不能")
            continue
        expires = datetime.fromtimestamp(value, JST)
        seconds = (expires - current).total_seconds()
        days = max(0, int(seconds // 86400))
        remaining = (f"残り{days}日" if days else "残り1日未満") if seconds > 0 else "期限切れ"
        warn, critical = LIMITS[kind]
        severity = ("緊急" if seconds <= 0 else "重大" if seconds <= critical * 86400
                    else "警告" if seconds <= warn * 86400 else "復旧")
        if kind == "root":
            state = "自動更新有効" if enabled is True else "自動更新未導入" if enabled is False else "更新設定未確認"
            if enabled is None:
                labels.append("確認不能")
            if seconds <= ROOT_RENEWAL_DAYS * 86400:
                # The issuer uses whole UTC seconds and reserves a second before root expiry.
                margin = int(value) - int(current.timestamp()) - INTERMEDIATE_DAYS * 86400
                if margin < 1:
                    state += f"。このルートでは有効期間{INTERMEDIATE_DAYS}日の中間CAを新規発行できません"
                else:
                    window = f"約{margin // 86400}日" if margin >= 86400 else "1日未満"
                    state += f"。有効期間{INTERMEDIATE_DAYS}日の中間CAをこのルートで発行できるのは、あと{window}です"
        elif kind == "tls":
            state = "配信を確認済み" if tls_live else "配信を確認できません"
            if not tls_live:
                labels.append("確認不能")
        else:
            state = "使用中・自動更新対象"
        rows.append((title, remaining, f"{expires:%Y/%m/%d %H:%M}", state))
        line = f"{title}　{remaining}（{expires:%Y/%m/%d %H:%M}まで）　{state}"
        lines.append(line)
        if severity != "復旧":
            labels.append("要確認")
        verified = {"tls": tls_live, "root": enabled is not None and phase not in
                    ("restored", "rollback", "reverting", "observing", "daily-checked", "retiring"),
                    "intermediate": phase not in ("restored", "rollback", "reverting")}[kind]
        if severity != "復旧" or verified:
            notices.append(signal("expiry-" + kind,
                                  title + ("の期限に余裕が戻りました" if severity == "復旧" else " " + remaining),
                                  line + ("。現在は" + progress + "です。" if progress and kind != "tls" else ""),
                                  "更新後の有効期限を確認しました。" if severity == "復旧" else _action(kind, enabled),
                                  severity, kind="certificate.expiry-" + kind, fields=report))
    if progress:
        lines.append("更新状況　" + progress)
    if any(i["severity"] not in ("復旧", "お知らせ") for i in notices):
        labels.append("要確認")
        lines.extend(dict.fromkeys(i["title"] for i in (issues or []) if i["severity"] != "復旧"))
    if phase in ("restored", "rollback", "reverting"):
        labels.append("要確認")
    status = ("要確認" if "要確認" in labels else "確認不能" if labels else "更新中" if active else "正常")
    notes = lines[len(rows):]
    action = ""
    if labels or active:
        root_due = checks.get("root") is not None and checks["root"] <= current.timestamp() + ROOT_WARNING_DAYS * 86400
        action = _action("root", enabled) if inspected and (enabled is None or root_due) else AUTO
        lines.append(action)
    return notices, Report(status, "\n".join(lines), report, rows, notes, action)


def evaluate(client, state, current):
    targets = client.targets
    public, ca = targets["certificateEnvironment"], targets.get("firewallEnvironment")
    jobs = [targets["certificateJobName"], *targets.get("firewallJobs", [])]
    where = " or ".join(f'(JobName =~ "{job}" or JobName startswith "{job}-")' for job in jobs[1:])
    where = where or "false"
    # 同じジョブの再実行結果だけを復旧の根拠にする。ログ本文や実行名は投影しない。
    slots = ", ".join(f'JobName =~ "{job}" or JobName startswith "{job}-", {i}'
                      for i, job in enumerate(jobs[1:]))
    slot = f"case({slots}, -1)" if slots else "-1"
    system = f'''
| union isfuzzy=true (ContainerAppSystemLogs
    | where TimeGenerated > ago(48h) and _ResourceId =~ "{ca}" and ({where})
    | where Type =~ "Error" or Reason in~ ("Failed", "BackOff", "Unhealthy") or Log has_any ("BackOff", "Failed", "Error")
    | project TimeGenerated, JobName, Log="ca-system-failed")''' if ca else ""
    # No full console records, resource names, certificate bytes or identity metadata leave the query.
    rows = client.logs(f'''
ContainerAppConsoleLogs
| where TimeGenerated > ago(48h)
| where (_ResourceId =~ "{public}" and (JobName =~ "{jobs[0]}" or JobName startswith "{jobs[0]}-"))
     or (_ResourceId =~ "{ca}" and ({where}))
| project TimeGenerated, JobName, Log{system}
| extend f=parse_json(Log)
| extend ['kind']=case(isnotnull(tolong(f.scheduledTlsExpiry)), "tls",
    Log startswith "certificate-job-failed" or Log startswith "certificate-job-service-error:", "tls-failed",
    Log == "ca-system-failed", "ca-system-failed",
    isnotnull(tobool(f.candidateIssued)) or tostring(f.status) == "idle", "ca-result",
    Log startswith "Firewall CA execution failed.", "ca-failed",
    Log contains "firewall-ca-candidate-issued", "candidate-issued",
    isnotempty(f.firewallCa), tostring(f.firewallCa), isnotempty(f.renewalCheck), "check",
    isnotempty(f.rootRotation), "phase", tostring(f.status) startswith "root-" or tostring(f.status) in ("restored","rotated"), "phase", "")
| where isnotempty(['kind'])
| project at=datetime_diff('second', TimeGenerated, datetime(1970-01-01)), ['kind'],
    expires=iff(['kind'] == "tls", tolong(f.scheduledTlsExpiry), tolong(f.expiresUnix)),
    leaf=tostring(f.publicLeafSha256),
    stage=coalesce(tostring(f.rootRotation), tostring(f.renewalCheck), tostring(f.status)),
    enabled=tobool(f.rootRotationEnabled), job={slot}
| order by at asc
''')
    stamp = int(current.timestamp())
    newest, checks, enabled, phase = {}, {}, None, None
    local = current.astimezone(JST)
    scheduled = local.replace(hour=9, minute=0, second=0, microsecond=0)
    if local < scheduled:
        scheduled -= timedelta(days=1)
    ca_limit = int(scheduled.timestamp())
    tls_slot = scheduled + (timedelta(hours=12) if local >= scheduled + timedelta(hours=12) else timedelta())
    tls_limit = int(tls_slot.timestamp())
    if stamp < tls_limit + 75 * 60:
        tls_limit -= 12 * 3600
    tls_errors, leaf = 0, None
    executions = state.setdefault("executions", {})
    had_error = any(item["failed"] for item in executions.values())
    for row in rows:
        at, kind = row["at"], row["kind"]
        if at > stamp:
            continue
        if row.get("job", -1) >= 0 and kind in ("ca-system-failed", "ca-result", "check", "phase"):
            job = str(row["job"])
            previous = executions.get(job, {})
            error = kind == "ca-system-failed"
            if at > previous.get("at", 0) or (at == previous.get("at") and error):
                executions[job] = {"at": at, "failed": error}
        newest[kind] = at
        if kind == "tls-failed":
            tls_errors += 1
        if kind == "tls":
            tls_errors = 0
            leaf = row.get("leaf")
        if kind in NAMES and at >= (tls_limit if kind == "tls" else ca_limit):
            checks[kind] = row["expires"]
        if kind in ("check", "root") and at >= ca_limit and row.get("enabled") is not None:
            enabled = row["enabled"]
        if kind in ("check", "phase", "candidate-issued"):
            stage = (row["stage"] or kind).removeprefix("root-")
            if stage in PHASES or stage == "not-due":
                if stage != phase:
                    newest["progress"] = at
                phase = stage
    issues = []
    fresh = newest.get("tls", 0) >= tls_limit
    live = client.serving_tls(checks["tls"], leaf) if checks.get("tls") else None
    if live is not None:
        key = "tlsMismatchSince"
        if live:
            state.pop(key, None)
            issues.append(_issue("tls-live", "復旧"))
        elif stamp - state.setdefault(key, stamp) >= 3600:
            issues.append(_issue("tls-live", "重大"))
    if tls_errors:
        serious = tls_errors >= 2 or (checks.get("tls") or stamp + 15 * 86400) <= stamp + 14 * 86400
        issues.append(_issue("tls-job", "重大" if serious else "警告", errors=tls_errors))
    elif fresh and live:
        issues.append(_issue("tls-job", "復旧"))
    if not fresh:
        missed = newest.get("tls", 0) < tls_limit - 43200
        issues.append(_issue("tls-missing", "重大" if missed else "警告"))
    elif live:
        issues.append(_issue("tls-missing", "復旧"))
    if ca and stamp >= ca_limit + 1800:
        known = all(checks.get(k) for k in ("root", "intermediate")) and enabled is not None
        issues.append(_issue("ca-check", "復旧" if known else "警告"))
    if phase in ("completed", "rotated"):
        state.pop("pending", None)
    elif phase in PHASES:
        category = ("overlap" if phase in ("observing", "daily-checked") else
                    "issue" if phase in ("renewal-requested", "renewal-queued", "creating", "issued", "key-created")
                    else "apply")
        if state.get("pending", {}).get("kind") != category:
            state["pending"] = {"kind": category, "at": newest["progress"]}
    pending = state.get("pending")
    stalled = pending and stamp - pending["at"] >= {"issue": 2700, "apply": 5400, "overlap": 50 * 3600}[pending["kind"]]
    failed = newest.get("ca-failed", 0) > newest.get("progress", 0)
    execution_error = any(item["failed"] for item in executions.values())
    if failed or stalled or phase in ("restored", "rollback", "reverting"):
        severity = ("警告" if client.profile in ("dev", "stg") and (checks.get("intermediate") or 0) > stamp + 90 * 86400
                    and phase not in ("restored", "reverting", "rollback") else "重大")
        issues.append(_issue("ca-job", severity, phase=phase, enabled=enabled, stalled=bool(stalled)))
    elif execution_error or had_error:
        issues.append(_issue("ca-job", "重大" if execution_error else "復旧", execution=True))
    elif phase in ("completed", "rotated"):
        issues.append(_issue("ca-job", "復旧", phase=phase, enabled=enabled, stalled=False))
    if newest.get("tls", 0) < int(tls_slot.timestamp()) and stamp < int(tls_slot.timestamp()) + 4500:
        checks.pop("tls", None)
    return summarize(current, checks, enabled, phase, tls_live=live, issues=issues, inspected=bool(ca))
