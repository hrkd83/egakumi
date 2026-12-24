"""Evaluate current measurements. Missing data never closes an open incident."""
from pathlib import Path
import json

from delivery import signal

BASE = Path(__file__).resolve().parent
QUERIES = BASE if (BASE / "audit-write-failures.kql").is_file() else BASE.parents[1] / "infra/modules/monitoring"


def query(file):
    return (QUERIES / file).read_text(encoding="utf-8")


def complete(values, length):
    return len(values) == length and all(v is not None for v in values)


def mean(values, length):
    if complete(values, length):
        return sum(values) / length
    return None


def edge(client, targets):
    up = client.series(targets["gateway"], "HealthyHostCount", 5, dimension="BackendSettingsPool")
    down = client.series(targets["gateway"], "UnhealthyHostCount", 5, dimension="BackendSettingsPool")
    for pool, label in (("apim", "API"), ("portal", "Portal")):
        matches = [k for k in up if "bepool-" + pool in k.lower() and "behttp-" + pool in k.lower()]
        if len(matches) != 1:
            continue
        good, bad = up[matches[0]], down.get(matches[0], [])
        if good[-1] == 0:
            level, text = "緊急", "正常な接続先がありません"
        elif complete(bad, 5) and min(bad) > 0:
            level, text = "重大", "一部の接続先が5分間異常です"
        elif complete(bad, 5) and complete(good, 5) and max(bad) == 0 and min(good) > 0:
            level, text = "復旧", "全接続先が5分間正常です"
        else:
            continue
        yield signal("gateway-" + pool, label + "の接続先", text + "。",
                     "" if level == "復旧" else "Application Gateway のバックエンド正常性と証明書をご確認ください。", level)
    samples = client.metrics(targets["firewall"], "FirewallHealth", 5)
    if samples[-1] == 0:
        level, text = "緊急", "Firewall の正常性が0%です。"
    elif complete(samples, 5) and max(samples) < 100:
        level, text = "重大", "Firewall の正常性が5分間100%を下回っています。"
    elif complete(samples, 5) and min(samples) == 100:
        level, text = "復旧", "Firewall の正常性が5分間100%に戻りました。"
    else:
        return
    yield signal("firewall", "Firewallの稼働状況", text, "" if level == "復旧" else "通信影響と障害情報をご確認ください。", level)


def api(client, targets, state, stamp):
    resource = targets["apim"]
    if targets.get("apimPremium"):
        capacity = mean(client.metrics(resource, "Capacity", 15), 15)
        if capacity is not None and (capacity > 80 or capacity < 70):
            yield signal("capacity", "APIの処理容量", f"15分平均の使用率は{capacity:.1f}%です。",
                         "負荷と処理遅延をご確認ください。" if capacity > 80 else "", "警告" if capacity > 80 else "復旧")
    row, = client.logs(f'''ApiManagementGatewayLogs
| where _ResourceId =~ "{resource}" and TimeGenerated > ago(15m)
| summarize total=count(), errors=countif(ResponseCode between (500 .. 599)),
    good=countif(ResponseCode between (200 .. 399)), latest=max(ingestion_time())''')
    count, failures = row["total"], row["errors"]
    if count:
        rate = failures * 100 / count
        abnormal = rate > 5 if count >= 100 else failures >= 3 and rate >= 50
        if abnormal or (row["good"] > 0 and rate <= 1):
            yield signal("api-5xx", "APIのサーバーエラー率", f"直近15分の{count}件中、{failures}件が5xxです（{rate:.1f}%）。",
                         "失敗しているAPIと接続先をご確認ください。" if abnormal else "", "重大" if abnormal else "復旧")
    opened = state.get("apiMissing")
    if opened is not None:
        # The affected slots start less than an hour before detection. A delayed
        # record can arrive after those slots and the 15-minute 5xx window expire.
        received = client.logs(f'''let AlertedAt = unixtime_seconds_todatetime({int(opened)});
ApiManagementGatewayLogs
| where _ResourceId =~ "{resource}" and TimeGenerated >= max_of(ago(2d), AlertedAt - 1h)
| where ingestion_time() > AlertedAt
| take 1
| project Arrived=true''')
        if received:
            del state["apiMissing"]
            yield signal("api-log", "APIのログ受信が再開", "検知後に標準ログの着信を確認しました。", "", "復旧")
            return
    else:
        if row["latest"] or not client.logs(f'let ApiResource = "{resource}";\n' + query("apim-gateway-logs-missing.kql")):
            return
        state["apiMissing"] = stamp
    yield signal("api-log", "APIの標準ログが未着", "要求が発生した時間帯のログが30分以上届いていません。",
                 "診断設定とログ転送経路をご確認ください。", "警告")


def blob(client, targets):
    ids = [targets["auditPlatform"], targets["auditDocument"], *targets.get("auditFoundry", [])]
    names = []
    for i, resource in enumerate(ids):
        if not resource:
            continue
        name = resource.split("/")[8]
        names.append(name)
        if "/blobservices/" not in resource.lower():
            resource += "/blobServices/default"
        label = ("基盤", "文書解析")[i] if i < 2 else f"AI基盤 {i - 1}"
        avg = mean(client.metrics(resource, "Availability", 15), 15)
        if avg is not None and (avg < 99 or avg >= 99.9):
            yield signal(f"blob-{i}", label + "の監査保存先", f"直近15分の可用性は{avg:.2f}%です。",
                         "保存の失敗と遅延をご確認ください。" if avg < 99 else "", "重大" if avg < 99 else "復旧")
    accounts = json.dumps(names)
    rows = client.logs(query("audit-write-failures.kql") + f'''
let failures = AuditWriteFailures(StorageBlobLogs, now(), dynamic({accounts}));
StorageBlobLogs
| where AccountName in~ (dynamic({accounts})) and TimeGenerated > ago(5m)
| summarize ok=countif(OperationName in ("AppendBlock","PutBlock","PutBlockList","PutBlob") and toint(StatusCode) == 201)
| extend failed=toscalar(failures | count)''')
    for row in rows:
        if row["failed"] or row["ok"]:
            yield signal("blob-write", "監査データの書き込み", f"未解消のエラーが{row['failed']}件あります。" if row["failed"]
                         else "新しい書き込みが成功し、エラーが収まりました。過去の欠損の有無は別途確認してください。",
                         "認証、権限、競合の状況をご確認ください。" if row["failed"] else "", "重大" if row["failed"] else "復旧")


def payload(client, targets, state):
    if not targets.get("payloadEventHub"):
        return
    relay = f'''ContainerAppConsoleLogs
| where _ResourceId =~ "{targets['payloadEnvironment']}" and ContainerName =~ "relay"
| where ContainerAppName =~ "{targets['payloadAppName']}"'''
    losses = client.logs(relay + r'''
| where TimeGenerated > ago(15m) and Log contains "audit_loss "
| summarize n=count() by reason=extract(@"audit_loss ([a-z_]+) ", 1, Log)''')
    reasons = {"capture_queue_full": "保存待ち領域が満杯", "capture_terminal_dropped": "完了記録が欠落",
               "relay_shutdown": "中継停止", "event_hubs_enqueue_failed": "転送待ちへの登録失敗",
               "event_hubs_batch_failed": "一括転送失敗", "event_hubs_shutdown_unconfirmed": "終了時の転送未確認"}
    active_losses = set()
    for row in losses:
        reason = row["reason"] if row["reason"] in reasons else "other"
        key = "loss-" + reason
        active_losses.add(key)
        yield signal(key, "監査記録に欠損の可能性", reasons.get(reason, "中継で記録失敗") + f"が{row['n']}件ありました。",
                     "対象範囲と再記録の可否をご確認ください。", "重大")
    prior = set(state.get("losses", []))
    if prior - active_losses and client.logs(relay + '''
| where TimeGenerated > ago(5m) and Log contains "audit_response_accepted "
| take 1 | project Accepted=true'''):
        for key in prior - active_losses:
            yield signal(key, "監査中継の転送が再開", "直近15分の再発がなく、新たな受領を確認しました。",
                         "過去の欠損の有無は引き続きご確認ください。", "復旧")
        prior.clear()
    state["losses"] = sorted(active_losses | prior)
    # Retain only opaque trace IDs in the protected control blob. Never send them in mail.
    kql = query("payload-audit-gap.kql").split("| summarize MissingReceipts")[0]
    pending = set(state.get("missing", []))
    late = []
    if pending:
        late = client.logs(relay + r'''
| where TimeGenerated > ago(24h) and Log contains "audit_response_accepted "
| extend TraceId=tostring(toguid(extract(@"audit_response_accepted ([0-9a-fA-F-]{36}) ", 1, Log)))
| where TraceId in (dynamic(''' + json.dumps(sorted(pending)) + ")) | distinct TraceId")
        pending.difference_update(row["TraceId"] for row in late)
    gaps = client.logs(f'''let AuditConsole = ({relay});
let EdgeResource = "{targets['gateway']}";
let ApiResource = "{targets['apim']}";
''' + kql + "| project TraceId | take 1001")
    pending.update(row["TraceId"] for row in gaps)
    if len(pending) > 1000:
        state["overflow"] = True
    state["missing"] = sorted(pending)[:1000]
    if pending or state.get("overflow"):
        yield signal("audit-gap", "監査の受領記録が未着", f"完了から15分以上たった要求のうち{('1000件超' if state.get('overflow') else str(len(pending)) + '件')}が未確認です。",
                     "中継と保存処理を調査してください。", "重大")
    elif late:
        yield signal("audit-gap", "監査の受領を確認", "未着だった要求すべての受領記録が届きました。", "", "復旧")
    capture, = client.logs(f'let CaptureResource = "{targets["payloadEventHub"]}";\n'
                            + query("payload-capture-progress.kql"))
    if capture["SaveStopped"] or capture["BacklogDelayed"]:
        stopped = capture["SaveStopped"]
        yield signal("capture-progress", "監査の保存が停滞", "保存待ちのまま15分間進んでいません。" if stopped else "保存待ちが90分続いています。",
                     "Event Hubs Capture と保存先をご確認ください。", "重大" if stopped else "警告")
    elif capture.get("Cleared"):
        yield signal("capture-progress", "監査の保存が再開", "保存待ちの解消を確認しました。", "", "復旧")
    index = f'''ContainerAppConsoleLogs
| where TimeGenerated > ago(30m) and _ResourceId =~ "{targets['payloadIndexEnvironment']}" and ContainerName =~ "indexer"
| where JobName =~ "{targets['payloadIndexJobName']}" or JobName startswith "{targets['payloadIndexJobName']}-"
'''
    errors = client.logs(index + query("payload-index-failed.kql"))
    history = client.logs(index + '''
| extend lag=toint(parse_json(Log).primaryLagSeconds)
| where isnotnull(lag)
| summarize arg_max(TimeGenerated, lag) by ContainerGroupName
| top 2 by TimeGenerated desc | project lag''')
    if errors or not history or history[0]["lag"] > 1800:
        yield signal("index", "監査索引に異常", "データ異常または実行失敗を検出しました。" if errors else "進捗が30分以上未確認、または遅れが30分を超えています。",
                     "索引ジョブの結果と保存状況をご確認ください。", "重大" if errors else "警告")
    elif len(history) == 2 and all(0 <= record["lag"] <= 300 for record in history):
        yield signal("index", "監査索引が正常化", "2回続けて5分以内の遅れを確認しました。", "", "復旧")


def evaluate(client, state, current, *, failures=None):
    targets = client.targets
    result = []
    for observations in (edge(client, targets), api(client, targets, state, int(current.timestamp())),
                         blob(client, targets), payload(client, targets, state)):
        try:
            result.extend(observations)
        except Exception:
            if failures is None:
                raise
            failures.append("observation")
    return result
