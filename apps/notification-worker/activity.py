"""Azure 管理操作、サービス障害、監査転送、日次上限の通知候補を作る。

表示する文字列は固定文と件数・時刻に限定する。記録や API 応答の本文、
操作者、対象の識別子をメールへ転記しない。復旧には正常を示す観測を要する。
"""
import copy
import hashlib
from ipaddress import ip_network
import json
import math
from datetime import datetime, timedelta, timezone


def _item(key, title, detail, action, severity="重大", event=False):
    return dict(key=key, title=title, detail=detail, action=action, severity=severity, event=event)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _obj(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _time(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except ValueError:
        return None


def _signal(key, title, status, action):
    if status == "Available":
        return _item(key, title, "正常に戻ったことを確認しました。", "影響が解消したことを確認してください。", "復旧")
    if status in ("Unavailable", "Degraded"):
        return _item(key, title, "利用できません。" if status == "Unavailable" else "性能が低下しています。", action)
    return None


# 役割を名前だけで識別しない。Azure の組み込み管理ロールの公開 ID。
_PRIVILEGED = {
    "8e3af657-a8ff-443c-a75c-2fe8c4bcb635",  # Owner
    "b24988ac-6180-42a0-ab88-20f7382dd24c",  # Contributor
    "18d7d88d-d35e-4fb5-a5c3-7773c20a72d9",  # Access management
    "f58310d9-a9f6-439a-9e8d-f62e7b41a168",  # Role Based Access Control Administrator
}
_SERVICES = {
    "azurefirewall", "azureapplicationgateway", "applicationgateway", "apimanagement",
    "azureapimanagement", "azuremonitor", "loganalytics", "azureloganalytics", "storage",
    "azurestorage", "azurecontainerapps", "azurekeyvault", "keyvault", "azureeventhubs",
    "eventhubs", "azurecontainerregistry", "azureopenaiservice", "azureopenai", "azureai",
    "azurefrontdoor", "azurevirtualnetwork", "virtualnetwork", "azurecommunicationservices",
    "microsoftentraid", "azureactivedirectory", "azuresqldatabase", "azureaifoundry",
    "applicationinsights", "azureprivatelink", "azurebastion", "azurevirtualmachines",
}


def _compact(value):
    return "".join(char for char in str(value).casefold() if char.isalnum())


def _relevant(services, regions):
    if isinstance(services, str):
        try:
            services = json.loads(services)
        except ValueError:
            return False
    if not isinstance(services, list):
        return False
    allowed = {_compact(region) for region in regions} | {"global", "allregions", "nonregional"}
    for service in services:
        item = _obj(service)
        if _compact(item.get("ServiceName") or item.get("serviceName")) not in _SERVICES:
            continue
        affected = item.get("ImpactedRegions") or item.get("impactedRegions") or []
        if not affected or any(_compact(_obj(r).get("RegionName") or _obj(r).get("regionName") or r)
                               in allowed for r in affected):
            return True
    return False


def _activity_query(client, start):
    # 監視に必要な変更属性だけを投影。呼び出し元、要求本文、資格情報は取得しない。
    return f"""AzureActivity
| where TimeGenerated >= ago(1d) and coalesce(ingestion_time(), TimeGenerated) >= datetime({start.isoformat()})
| where SubscriptionId =~ {json.dumps(client.subscription)}
| where CategoryValue in~ ("Administrative", "ResourceHealth", "ServiceHealth")
| where CategoryValue !~ "Administrative" or ActivityStatusValue in~ ("Succeeded", "Success")
| where CategoryValue !~ "Administrative" or OperationNameValue has_any ("roleAssignments", "storageAccounts",
    "Network", "diagnosticSettings", "dataExports")
| extend p=coalesce(Properties_d, parse_json(Properties))
| extend b=parse_json(tostring(coalesce(p.requestbody, p.requestBody, p.responseBody, p.responsebody)))
| extend settings=coalesce(b.properties, b.Properties)
| project TimeGenerated, CategoryValue, OperationNameValue, ResourceId=coalesce(ResourceId, _ResourceId), EventDataId,
    Role=tostring(coalesce(settings.roleDefinitionId, settings.RoleDefinitionId, p.roleDefinitionId)),
    PublicNetwork=tostring(settings.publicNetworkAccess), PublicBlob=tobool(settings.allowBlobPublicAccess),
    DefaultAccess=tostring(settings.networkAcls.defaultAction), SharedKey=tobool(settings.allowSharedKeyAccess),
    Protection=tostring(settings.state), Retention=toint(settings.immutabilityPeriodSinceCreationInDays),
    PublicAccess=tostring(settings.publicAccess), Access=tostring(settings.access), Direction=tostring(settings.direction),
    Source=tostring(settings.sourceAddressPrefix), NextHop=tostring(settings.nextHopType), Prefix=tostring(settings.addressPrefix),
    Enabled=tobool(settings.enable),
    Destinations=bag_pack("workspace",settings.workspaceId,"storage",settings.storageAccountId,
        "event",settings.eventHubAuthorizationRuleId,"hub",settings.eventHubName,"export",settings.destination.resourceId),
    Logs=settings.logs, Metrics=settings.metrics, Tables=settings.tableNames,
    Health=tostring(coalesce(p.currentHealthStatus, p.CurrentHealthStatus)),
    Services=coalesce(p.impactedServices, p.ImpactedServices), Incident=tostring(coalesce(p.incidentType, p.IncidentType)),
    Tracking=tostring(coalesce(p.trackingId, p.TrackingId)), Status=coalesce(tostring(p.status), tostring(p.Status), ActivityStatusValue)
| sort by TimeGenerated asc"""


def _pipeline(row, previous, export):
    destination = {k: str(v).casefold() for k, v in _obj(row.get("Destinations")).items() if v}
    if destination:
        digest = _digest(destination)
        changed = previous.get("destination", digest) != digest
        previous["destination"] = digest
    else:
        changed = False
    if export:
        tables = row.get("Tables")
        if isinstance(tables, list):
            current = sorted(_digest(str(v).casefold()) for v in tables)
            removed = set(previous.get("tables", [])) - set(current)
            previous["tables"] = current
            if removed or not current:
                return "監査テーブルの転送対象が減少しました。"
        if row.get("Enabled") is False:
            return "監査テーブルの転送が停止されました。"
    else:
        supplied = [row[k] for k in ("Logs", "Metrics") if isinstance(row.get(k), list)]
        if supplied and not any(_obj(v).get("enabled") is True for values in supplied for v in values):
            return "診断ログとメトリックの収集が停止されました。"
    return "監査データの転送先が変更されました。" if changed else None


def _any_network(value):
    try:
        return ip_network(value, strict=False).prefixlen == 0
    except (ValueError, TypeError):
        return False


def _administrative(row, previous, is_archive):
    operation = str(row.get("OperationNameValue", "")).casefold()
    deleted = operation.endswith("/delete")
    if not deleted and not operation.endswith("/write"):
        return None
    if operation.startswith("microsoft.authorization/roleassignments/"):
        role = str(row.get("Role") or "").rsplit("/", 1)[-1].casefold()
        critical = role in _PRIVILEGED or previous.get("critical", False)
        substituted = role and previous.get("role", _digest(role)) != _digest(role)
        if role:
            previous["critical"] = role in _PRIVILEGED
            previous["role"] = _digest(role)
        if critical:
            return "管理権限の変更", "重要な管理権限が削除されました。" if deleted else "重要な管理権限が付与・変更されました。"
        if substituted and not deleted:
            return "ロール割り当ての変更", "以前に記録したロールと異なる権限への変更を検出しました。"
    if operation.startswith("microsoft.insights/diagnosticsettings/") or operation.endswith(("/dataexports/write", "/dataexports/delete")):
        export = "/dataexports/" in operation
        detail = "転送設定が削除されました。" if deleted else _pipeline(row, previous, export)
        if detail:
            return ("監査データのエクスポート" if export else "診断設定の変更"), detail
    if is_archive and operation.startswith("microsoft.storage/storageaccounts/"):
        if deleted and operation.endswith(("/storageaccounts/delete", "/containers/delete", "/immutabilitypolicies/delete")):
            return "監査ストレージの削除", "監査用の保存先または保護ポリシーが削除されました。"
        if row.get("PublicBlob") or row.get("PublicAccess") in ("Blob", "Container") or (
            row.get("PublicNetwork") == "Enabled" and row.get("DefaultAccess") == "Allow"
        ):
            return "監査ストレージの公開設定", "外部からのアクセスを許可する設定を検出しました。"
        days = row.get("Retention")
        if type(days) is int:
            shorter = previous.get("retention", days) > days
            previous["retention"] = days
            if shorter:
                return "監査データの保護設定", "保存期間が短縮されました。"
        if row.get("SharedKey") is True or row.get("Protection") == "Disabled":
            return "監査データの保護設定", "共有キーの有効化または保護の無効化を検出しました。"
    if operation.startswith("microsoft.network/"):
        if deleted and operation.split("/")[-2] in {
            "virtualnetworks", "subnets", "networksecuritygroups", "securityrules", "routetables", "routes",
            "azurefirewalls", "firewallpolicies", "rulecollectiongroups", "applicationgateways",
        }:
            return "ネットワーク構成の削除", "経路や通信制御に関わるリソースが削除されました。"
        if ((row.get("Access") == "Allow" and row.get("Direction") == "Inbound"
             and (row.get("Source") in {"*", "Internet"} or _any_network(row.get("Source"))))
            or (row.get("NextHop") == "Internet" and _any_network(row.get("Prefix")))):
            return "ネットワークの公開範囲", "インターネットとの広範囲な通信を許可する設定を検出しました。"
    return None


def _activity(api, state, clock):
    targets = api.targets
    groups = [r.casefold() + "/" for r in targets.get("resourceGroups", [])]
    storage = [targets.get("auditPlatform"), targets.get("auditDocument"), *targets.get("auditFoundry", [])]
    health = {targets[k].casefold(): (k, name) for k, name in (
        ("gateway", "Application Gateway"), ("firewall", "Azure Firewall"), ("apim", "API Management")
    ) if targets.get(k)}
    changes = state.setdefault("changes", {})
    signals = state.setdefault("health", {})
    previous = _time(state.get("lastCheck")) or clock - timedelta(minutes=10)
    rows = api.logs(_activity_query(api, previous - timedelta(minutes=5)))
    result = []
    for row in rows:
        timestamp = _time(row.get("TimeGenerated"))
        if not timestamp:
            continue
        target = str(row.get("ResourceId") or "").casefold()
        category = str(row.get("CategoryValue") or "").casefold()
        if category == "administrative":
            subscription_rule = f"/subscriptions/{api.subscription}/providers/microsoft.insights/diagnosticsettings/diag-{api.stem}-activity"
            if not (target.startswith(tuple(groups)) or target == subscription_rule.casefold()):
                continue
            remembered = changes.setdefault(_digest(target), {})
            if timestamp <= (_time(remembered.get("time")) or datetime.min.replace(tzinfo=timezone.utc)):
                continue
            archive = any(r and (target == r.casefold() or target.startswith(r.casefold() + "/")) for r in storage)
            # 同じ状態を再配備しただけの書き込みを繰り返し通知しない。
            configuration = _digest({k: v for k, v in row.items() if k not in ("TimeGenerated", "EventDataId")})
            finding = None if remembered.get("configuration") == configuration else _administrative(row, remembered, archive)
            remembered["configuration"] = configuration
            if finding:
                event = _digest([target, row.get("EventDataId"), timestamp.isoformat()])
                result.append(_item("change-" + event, *finding, "変更の承認記録と現在の設定を確認してください。", event=True))
            remembered["time"] = timestamp.isoformat()
            continue
        if category == "resourcehealth" and target in health:
            kind, name = health[target]
            key, title, status = "resource-" + kind, name + " の稼働状況", row.get("Health")
            incident = "resource"
        elif category == "servicehealth" and row.get("Tracking"):
            key, title = "service-" + _digest(row["Tracking"]), "Azure サービス障害"
            if key not in signals and not _relevant(row.get("Services"), targets.get("regions", [])):
                continue
            incident = signals.get(key, {}).get("incident") or row.get("Incident")
            if incident not in ("Incident", "Security", "ActionRequired", "PlannedMaintenance", "Maintenance"):
                continue
            status = {"Active": "Degraded", "Resolved": "Available", "Mitigated": "Available",
                      "InProgress": "Degraded", "Scheduled": "Degraded", "Completed": "Available"}.get(row.get("Status"))
            if incident in ("Maintenance", "PlannedMaintenance"):
                if status == "Degraded":
                    result.append(_item(key, "Azure の計画メンテナンス", "利用中のサービスと地域が対象です。",
                                        "予定日時と影響範囲を Azure の正常性画面で確認してください。", "お知らせ", event=True))
                continue
            if incident == "ActionRequired":
                title = "Azure からの対応依頼"
        else:
            continue
        if status not in ("Unavailable", "Degraded", "Available"):
            continue
        old = signals.get(key, {})
        if timestamp >= (_time(old.get("time")) or datetime.min.replace(tzinfo=timezone.utc)):
            since = old.get("since") if old.get("status") == status else None
            signals[key] = dict(title=title, status=status, time=timestamp.isoformat(), incident=incident,
                                since=since or timestamp.isoformat())
    state["lastCheck"] = clock.isoformat()
    for key, current in list(signals.items()):
        if current["status"] == "Available" and _time(current["time"]) < clock - timedelta(days=1):
            del signals[key]
            continue
        status, incident = current["status"], current["incident"]
        if incident == "resource" and status == "Degraded" and clock - _time(current["since"]) < timedelta(minutes=10):
            continue
        if incident != "resource" and status != "Available":
            action = "Azure の正常性画面で影響と対応期限を確認してください。"
            detail = "利用中のサービスに対応依頼があります。" if incident == "ActionRequired" else "利用中のサービスと地域に影響する事象が発生しています。"
            signal = _item(key, current["title"], detail, action)
        else:
            signal = _signal(key, current["title"], status, "Azure の正常性画面で影響範囲を確認してください。")
        if signal:
            result.append(signal)
    for key, previous in list(changes.items()):
        if _time(previous["time"]) < clock - timedelta(days=60):
            del changes[key]
    return result


def _transfer(state, key, title, failure, progress, clock, immediate=False):
    """失敗の有効期限では復旧させず、最後の失敗後に保存を確認した場合だけ復旧させる。"""
    current = state.setdefault(key, {})
    latest = _time(current.get("last"))
    if failure and (not latest or failure >= latest):
        current.setdefault("first", failure.isoformat())
        current["last"] = failure.isoformat()
        current["immediate"] = immediate or current.get("immediate", False)
        latest = failure
    if progress and latest and progress > latest:
        current.clear()
        return [_item(key, title, "失敗後に保存が再開しました。", "未保存のデータが残っていないか確認してください。", "復旧")]
    first = _time(current.get("first"))
    if first and (current.get("immediate") or clock - first >= timedelta(minutes=15)):
        if not failure and not progress:
            return []
        reason = "保存エラーを検出しました。" if current.get("immediate") else "15分以上、保存再開を確認できません。"
        return [_item(key, title, reason, "転送先の状態、書き込み権限、通信経路を確認してください。")]
    return []


def _export(api, state, clock):
    workspace = api.targets.get("workspace")
    if not workspace:
        return []
    def samples(metric):
        points = api.series(workspace, metric, 30, "Total", dimension="LogAnalyticsDataExportRuleName")
        return points.get("export-" + api.stem + "-audit", [])

    errors = samples("ExportFailed")
    if not any(v and v > 0 for v in errors) and not state.get("law-export-failed"):
        return []
    saved = samples("RecordsExported")
    # 一番新しい時刻から、再開前の連続失敗をたどる。メトリックは1分刻み。
    def observed(values):
        return [clock.replace(second=0, microsecond=0) - timedelta(minutes=i + 2)
                for i, value in enumerate(reversed(values)) if value is not None and value > 0]
    failed, progressed = observed(errors), observed(saved)
    success = progressed[0] if progressed else None
    failures = [v for v in failed if not success or v >= success]
    key = "law-export-failed"
    last = failed[0] if failed else _time(state.get(key, {}).get("last"))
    if success and last and success > last and clock - last < timedelta(minutes=15):
        return []
    if failures:
        prior = state.setdefault(key, {})
        if success and (_time(prior.get("last")) or success) < success:
            prior.clear()
        prior.setdefault("first", failures[-1].isoformat())
    return _transfer(state, key, "監査ログのエクスポート", failed[0] if failed else None, success, clock)


def _capture(api, state, clock):
    resource = api.targets.get("payloadEventHub")
    if not resource:
        return []
    query = fr"""let namespaceId = {json.dumps(resource)};
let failures = union isfuzzy=true AZMSArchiveLogs, (datatable(TimeGenerated:datetime, _ResourceId:string)[])
| where TimeGenerated >= ago(1h) and _ResourceId =~ namespaceId
| extend Message=tostring(column_ifexists("Message",""))
| extend Code=toint(extract(@"\b(401|403|408|429|500|502|503|504)\b", 1, Message))
| extend Transient=Code in (408,429,500,502,503,504) or Message has_any ("Timeout","ServerBusy","OperationTimedOut"),
    AccessDenied=Code in (401,403) or Message has_any ("Unauthorized","Forbidden","AuthorizationFailure","AuthenticationFailed")
| project TimeGenerated, Immediate=AccessDenied or not(Transient);
let savedAt = toscalar(AzureMetrics
| where TimeGenerated >= ago(1h) and _ResourceId =~ namespaceId and MetricName in~ ("CapturedMessages", "CapturedBytes") and Total > 0
| summarize max(TimeGenerated));
failures
| where isnull(savedAt) or TimeGenerated >= savedAt
| summarize FirstFailure=min(TimeGenerated), LatestFailure=max(TimeGenerated), Urgent=maxif(TimeGenerated, Immediate)
| extend Saved=savedAt"""
    rows = api.logs(query)
    if not rows:
        return []
    row = rows[0]
    failure, urgent, progress = (_time(row.get(k)) for k in ("LatestFailure", "Urgent", "Saved"))
    if failure:
        prior = state.setdefault("payload-capture-failed", {})
        if progress and (_time(prior.get("last")) or progress) < progress:
            prior.clear()
        prior.setdefault("first", (_time(row.get("FirstFailure")) or failure).isoformat())
    return _transfer(state, "payload-capture-failed", "監査データの保存", failure, progress, clock,
                     urgent is not None and (not progress or urgent >= progress))


def _ingestion(api, clock):
    app = api.targets.get("appi")
    if not app:
        return []
    billing = api.arm(app + "/currentbillingfeatures", "2015-05-01")
    volume = _obj(billing.get("DataVolumeCap"))
    cap, hour = volume.get("Cap"), volume.get("ResetTime")
    if (type(hour) is not int or not 0 <= hour < 24 or type(cap) not in (float, int)
            or not math.isfinite(cap) or cap <= 0):
        return []
    start = clock.replace(hour=hour, minute=0, second=0, microsecond=0)
    if start > clock:
        start -= timedelta(days=1)
    # 日次推計は通常の計測テーブルに限定し、生成AIの本文を保管するテーブルへの権限を要求しない。
    query = f"""union isfuzzy=true AppRequests, AppDependencies, AppExceptions, AppTraces, AppEvents,
    AppMetrics, AppPageViews, AppBrowserTimings, AppAvailabilityResults
| where _ResourceId =~ {json.dumps(app)} and _IsBillable =~ "true"
| where ingestion_time() >= datetime({start.isoformat()})
| summarize Samples=count(), Bytes=sum(_BilledSize)"""
    rows = api.logs(query)
    if not rows or not rows[0].get("Samples"):
        return []
    size = rows[0].get("Bytes")
    if type(size) not in (float, int) or not math.isfinite(size) or size < 0:
        return []
    used = size / 1_000_000_000
    percent = 100 * used / cap
    if percent < 80:
        return []
    threshold, severity = (100, "重大") if percent >= 100 else (80, "警告")
    reset = (start + timedelta(days=1)).astimezone(timezone(timedelta(hours=9)))
    detail = (f"日次上限 {cap:g} GB に対して推定 {used:.2f} GB（{int(percent)}%）を取り込みました。"
              f"次のリセットは {reset:%m月%d日 %H時}（日本時間）です。")
    key = f"appi-ingestion-{start:%Y%m%d%H}-{threshold}"
    return [_item(key, f"Application Insights の日次上限の{threshold}%に到達", detail,
                  "ログの増加要因と収集漏れを確認してください。", severity, event=True)]


def evaluate(client, state, now):
    """一度の評価に必要な範囲だけを取得する。API エラー時は呼び出し元が再試行する。"""
    clock = now.astimezone(timezone.utc)
    original = state
    state = copy.deepcopy(original)
    result = (_activity(client, state, clock) + _export(client, state, clock)
            + _capture(client, state, clock) + _ingestion(client, clock))
    original.clear()
    original.update(state)
    return result
