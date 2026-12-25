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


_CHANGES = {
    "access-failed": ("権限の変更に失敗", "ロール割り当ての変更または削除に失敗しました。"),
    "network-failed": ("ネットワークの変更に失敗", "ネットワークや通信制御の変更または削除に失敗しました。"),
    "archive-failed": ("監査ストレージの操作に失敗", "監査用の保存先に対する管理操作に失敗しました。"),
    "diagnostics-failed": ("診断設定の変更に失敗", "ログ転送設定の変更または削除に失敗しました。"),
    "export-failed": ("監査データのエクスポート設定に失敗", "エクスポートの変更または削除に失敗しました。"),
    "grant": ("管理権限の変更", "重要な管理権限が付与・変更されました。"),
    "revoke": ("管理権限の変更", "重要な管理権限が削除されました。"),
    "role": ("ロール割り当ての変更", "以前に記録したロールと異なる権限への変更を検出しました。"),
    "tables": ("監査データのエクスポート", "監査テーブルの転送対象が減少しました。"),
    "export-disabled": ("監査データのエクスポート", "監査テーブルの転送が停止されました。"),
    "diagnostics-disabled": ("診断設定の変更", "診断ログとメトリックの収集が停止されました。"),
    "archive-deleted": ("監査ストレージの削除", "監査用の保存先または保護ポリシーが削除されました。"),
    "archive-public": ("監査ストレージの公開設定", "外部からのアクセスを許可する設定を検出しました。"),
    "retention": ("監査データの保護設定", "保存期間が短縮されました。"),
    "protection": ("監査データの保護設定", "共有キーの有効化または保護の無効化を検出しました。"),
    "network-deleted": ("ネットワーク構成の削除", "経路や通信制御に関わるリソースが削除されました。"),
    "network-public": ("ネットワークの公開範囲", "インターネットとの広範囲な通信を許可する設定を検出しました。"),
}
for _prefix, _title in (("export", "監査データのエクスポート"), ("diagnostics", "診断設定の変更")):
    _CHANGES[_prefix + "-deleted"] = _title, "転送設定が削除されました。"
    _CHANGES[_prefix + "-target"] = _title, "監査データの転送先が変更されました。"

_HEALTH = {"gateway": "Application Gateway の稼働状況", "firewall": "Azure Firewall の稼働状況",
           "apim": "API Management の稼働状況", "service": "Azure サービス障害", "action": "Azure からの対応依頼"}
_TRANSFERS = {"law-export-failed": "監査ログのエクスポート", "payload-capture-failed": "監査データの保存"}


def describe(kind, level, fields):
    if kind == "ingestion":
        cap, size, reset_epoch = fields
        threshold = 100 if level == "重大" else 80
        reset = datetime.fromtimestamp(reset_epoch, timezone(timedelta(hours=9)))
        used = size / 1_000_000_000
        detail = (f"日次上限 {cap:g} GB に対して推定 {used:.2f} GB（{int(100 * used / cap)}%）を取り込みました。"
                  f"次のリセットは {reset:%m月%d日 %H時}（日本時間）です。")
        return f"Application Insights の日次上限の{threshold}%に到達", detail, "ログの増加要因と収集漏れを確認してください。"
    if kind in _TRANSFERS:
        immediate, = fields
        if level == "復旧":
            return _TRANSFERS[kind], "失敗後に保存が再開しました。", "未保存のデータが残っていないか確認してください。"
        reason = "保存エラーを検出しました。" if immediate else "15分以上、保存再開を確認できません。"
        return _TRANSFERS[kind], reason, "転送先の状態、書き込み権限、通信経路を確認してください。"
    if fields:
        raise ValueError("Unexpected activity measurements")
    if kind == "ingestion-24h":
        if level == "復旧":
            return "Application Insights の取り込み量が正常化", "24時間の取り込み量の警告が解消しました。", ""
        return ("Application Insights の取り込み量が増加", "直近24時間の課金対象量が設定した警告値を超えました。",
                "記録の増加要因と監視費用を確認してください。")
    if kind in _CHANGES:
        if kind.endswith("-failed"):
            return *_CHANGES[kind], "アクティビティログで失敗の原因と影響を確認してください。"
        return *_CHANGES[kind], "変更の承認記録と現在の設定を確認してください。"
    if kind == "maintenance":
        return "Azure の計画メンテナンス", "利用中のサービスと地域が対象です。", "予定日時と影響範囲を Azure の正常性画面で確認してください。"
    target, status = kind.split("-")
    title = _HEALTH[target]
    if status == "Available":
        return title, "正常に戻ったことを確認しました。", "影響が解消したことを確認してください。"
    if status not in ("Unavailable", "Degraded"):
        raise ValueError("Invalid health state")
    if target in ("service", "action"):
        detail = "利用中のサービスに対応依頼があります。" if target == "action" else "利用中のサービスと地域に影響する事象が発生しています。"
        return title, detail, "Azure の正常性画面で影響と対応期限を確認してください。"
    detail = "利用できません。" if status == "Unavailable" else "性能が低下しています。"
    return title, detail, "Azure の正常性画面で影響範囲を確認してください。"


def _item(key, kind, severity="重大", *fields, event=False):
    title, detail, action = describe(kind, severity, fields)
    return dict(key=key, title=title, detail=detail, action=action, severity=severity, event=event,
                kind="activity." + kind, fields=list(fields))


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
| where CategoryValue !~ "Administrative" or ActivityStatusValue in~ ("Succeeded", "Success", "Failed", "Failure")
| where CategoryValue !~ "Administrative" or OperationNameValue has_any ("roleAssignments", "storageAccounts",
    "Network", "diagnosticSettings", "dataExports")
| extend p=coalesce(Properties_d, parse_json(Properties))
| extend b=parse_json(tostring(coalesce(p.requestbody, p.requestBody, p.responseBody, p.responsebody)))
| extend settings=coalesce(b.properties, b.Properties)
| project TimeGenerated, CategoryValue, OperationNameValue, ResourceId=coalesce(ResourceId, _ResourceId), EventDataId, ActivityStatusValue,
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
                return "tables"
        if row.get("Enabled") is False:
            return "export-disabled"
    else:
        supplied = [row[k] for k in ("Logs", "Metrics") if isinstance(row.get(k), list)]
        if supplied and not any(_obj(v).get("enabled") is True for values in supplied for v in values):
            return "diagnostics-disabled"
    return ("export-target" if export else "diagnostics-target") if changed else None


def _any_network(value):
    try:
        return ip_network(value, strict=False).prefixlen == 0
    except (ValueError, TypeError):
        return False


def _failed_operation(operation, is_archive):
    if is_archive and operation.startswith("microsoft.storage/storageaccounts/"):
        return "archive-failed"
    if not operation.endswith(("/write", "/delete")):
        return None
    path = operation.rsplit("/", 1)[0]
    if path.startswith("microsoft.network/") and path.split("/", 1)[1] in {
        "virtualnetworks", "virtualnetworks/subnets", "networksecuritygroups", "networksecuritygroups/securityrules",
        "routetables", "routetables/routes", "azurefirewalls", "firewallpolicies", "firewallpolicies/rulecollectiongroups",
    }:
        return "network-failed"
    return {
        "microsoft.authorization/roleassignments": "access-failed",
        "microsoft.insights/diagnosticsettings": "diagnostics-failed",
        "microsoft.operationalinsights/workspaces/dataexports": "export-failed",
    }.get(path)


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
            return "revoke" if deleted else "grant"
        if substituted and not deleted:
            return "role"
    if operation.startswith("microsoft.insights/diagnosticsettings/") or operation.endswith(("/dataexports/write", "/dataexports/delete")):
        export = "/dataexports/" in operation
        if deleted:
            return "export-deleted" if export else "diagnostics-deleted"
        return _pipeline(row, previous, export)
    if is_archive and operation.startswith("microsoft.storage/storageaccounts/"):
        if deleted and operation.endswith(("/storageaccounts/delete", "/blobservices/delete", "/containers/delete",
                                           "/immutabilitypolicies/delete", "/managementpolicies/delete")):
            return "archive-deleted"
        if row.get("PublicBlob") or row.get("PublicAccess") in ("Blob", "Container") or (
            row.get("PublicNetwork") == "Enabled" and row.get("DefaultAccess") == "Allow"
        ):
            return "archive-public"
        days = row.get("Retention")
        if type(days) is int:
            shorter = previous.get("retention", days) > days
            previous["retention"] = days
            if shorter:
                return "retention"
        if row.get("SharedKey") is True or row.get("Protection") == "Disabled":
            return "protection"
    if operation.startswith("microsoft.network/"):
        if deleted and operation.split("/")[-2] in {
            "virtualnetworks", "subnets", "networksecuritygroups", "securityrules", "routetables", "routes",
            "azurefirewalls", "firewallpolicies", "rulecollectiongroups", "applicationgateways",
        }:
            return "network-deleted"
        if ((row.get("Access") == "Allow" and row.get("Direction") == "Inbound"
             and (row.get("Source") in {"*", "Internet"} or _any_network(row.get("Source"))))
            or (row.get("NextHop") == "Internet" and _any_network(row.get("Prefix")))):
            return "network-public"
    return None


def _activity(api, state, clock):
    targets = api.targets
    groups = [r.casefold() + "/" for r in targets.get("resourceGroups", [])]
    storage = [targets.get("auditPlatform"), targets.get("auditDocument"), *targets.get("auditFoundry", [])]
    health = {targets[k].casefold(): k for k in ("gateway", "firewall", "apim") if targets.get(k)}
    changes = state.setdefault("changes", {})
    signals = state.setdefault("health", {})
    seen_failures = state["failedOperations"] = {
        key: at for key, at in state.get("failedOperations", {}).items() if _time(at) >= clock - timedelta(days=1)
    }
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
            archive = any(r and (target == r.casefold() or target.startswith(r.casefold() + "/")) for r in storage)
            # 失敗した操作では変更前の設定を上書きしない。重複する取得区間は同じイベントキーを使う。
            event = _digest([target, row.get("EventDataId"), timestamp.isoformat()])
            if str(row.get("ActivityStatusValue", "")).casefold() in ("failed", "failure"):
                failed = _failed_operation(str(row.get("OperationNameValue", "")).casefold(), archive)
                if failed and event not in seen_failures:
                    seen_failures[event] = timestamp.isoformat()
                    result.append(_item("change-" + event, failed, event=True))
                continue
            remembered = changes.setdefault(_digest(target), {})
            if timestamp <= (_time(remembered.get("time")) or datetime.min.replace(tzinfo=timezone.utc)):
                continue
            # 同じ状態を再配備しただけの書き込みを繰り返し通知しない。
            configuration = _digest({k: v for k, v in row.items() if k not in ("TimeGenerated", "EventDataId")})
            finding = None if remembered.get("configuration") == configuration else _administrative(row, remembered, archive)
            remembered["configuration"] = configuration
            if finding:
                result.append(_item("change-" + event, finding, event=True))
            remembered["time"] = timestamp.isoformat()
            continue
        if category == "resourcehealth" and target in health:
            key, status = "resource-" + health[target], row.get("Health")
            incident = "resource"
        elif category == "servicehealth" and row.get("Tracking"):
            key = "service-" + _digest(row["Tracking"])
            if key not in signals and not _relevant(row.get("Services"), targets.get("regions", [])):
                continue
            incident = signals.get(key, {}).get("incident") or row.get("Incident")
            if incident not in ("Incident", "Security", "ActionRequired", "PlannedMaintenance", "Maintenance"):
                continue
            status = {"Active": "Degraded", "Resolved": "Available", "Mitigated": "Available",
                      "InProgress": "Degraded", "Scheduled": "Degraded", "Completed": "Available"}.get(row.get("Status"))
            if incident in ("Maintenance", "PlannedMaintenance"):
                if status == "Degraded":
                    result.append(_item(key, "maintenance", "お知らせ", event=True))
                continue
        else:
            continue
        if status not in ("Unavailable", "Degraded", "Available"):
            continue
        old = signals.get(key, {})
        if timestamp >= (_time(old.get("time")) or datetime.min.replace(tzinfo=timezone.utc)):
            since = old.get("since") if old.get("status") == status else None
            signals[key] = dict(status=status, time=timestamp.isoformat(), incident=incident,
                                since=since or timestamp.isoformat())
    state["lastCheck"] = clock.isoformat()
    for key, current in list(signals.items()):
        if current["status"] == "Available" and _time(current["time"]) < clock - timedelta(days=1):
            del signals[key]
            continue
        status, incident = current["status"], current["incident"]
        if incident == "resource" and status == "Degraded" and clock - _time(current["since"]) < timedelta(minutes=10):
            continue
        kind = key.removeprefix("resource-") if incident == "resource" else "action" if incident == "ActionRequired" else "service"
        result.append(_item(key, kind + "-" + status, "復旧" if status == "Available" else "重大"))
    for key, previous in list(changes.items()):
        if _time(previous["time"]) < clock - timedelta(days=60):
            del changes[key]
    return result


def _transfer(state, key, failure, progress, clock, immediate=False, *, grace=False):
    """失敗の有効期限では復旧させず、最後の失敗後に保存を確認した場合だけ復旧させる。"""
    current = state.setdefault(key, {})
    latest = _time(current.get("last"))
    if failure and (not latest or failure >= latest):
        current.setdefault("first", failure.isoformat())
        current["last"] = failure.isoformat()
        current["immediate"] = immediate or current.get("immediate", False)
        latest = failure
    if progress and latest and progress > latest:
        if grace and clock - latest < timedelta(minutes=15):
            # Remember the recurrence even when a successful sample follows
            # immediately. The next response can contain fewer observations.
            return []
        current.clear()
        current["confirmed"] = progress.isoformat()
        return [_item(key, key, "復旧", 0)]
    if progress and not latest and progress > (_time(current.get("confirmed")) or datetime.min.replace(tzinfo=timezone.utc)):
        current["confirmed"] = progress.isoformat()
    first = _time(current.get("first"))
    if first and (current.get("immediate") or clock - first >= timedelta(minutes=15)):
        if not failure and not progress:
            return []
        return [_item(key, key, "重大", int(current.get("immediate", False)))]
    return []


def _export(api, state, clock):
    workspace = api.targets.get("workspace")
    if not workspace:
        return []
    def samples(metric):
        points = api.series(workspace, metric, 30, "Total", dimension="LogAnalyticsDataExportRuleName")
        return points.get("export-" + api.stem + "-audit", [])

    key = "law-export-failed"
    prior = state.get(key, {})
    errors = samples("ExportFailed")
    if not any(v and v > 0 for v in errors) and not prior.get("last"):
        return []
    saved = samples("RecordsExported")
    # 一番新しい時刻から、再開前の連続失敗をたどる。メトリックは1分刻み。
    def observed(values):
        return [clock.replace(second=0, microsecond=0) - timedelta(minutes=i + 2)
                for i, value in enumerate(reversed(values)) if value is not None and value > 0]
    failed, progressed = observed(errors), observed(saved)
    confirmed = _time(prior.get("confirmed"))
    if confirmed:
        failed = [at for at in failed if at >= confirmed]
    success = progressed[0] if progressed else None
    failures = [v for v in failed if not success or v >= success]
    if failed and not failures and not prior.get("last"):
        # A completed transient failure predating the first observation
        # cannot open a new incident when the success sample drops out.
        state[key] = {"confirmed": success.isoformat()}
        return []
    if failures:
        prior = state.setdefault(key, {})
        if success and (_time(prior.get("last")) or success) < success:
            prior.clear()
        prior.setdefault("first", failures[-1].isoformat())
    return _transfer(state, key, failed[0] if failed else None, success, clock, grace=True)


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
    confirmed = _time(state.get("payload-capture-failed", {}).get("confirmed"))
    if confirmed and failure and failure < confirmed:
        failure = None
    if failure:
        prior = state.setdefault("payload-capture-failed", {})
        if progress and (_time(prior.get("last")) or progress) < progress:
            prior.clear()
        first = _time(row.get("FirstFailure")) or failure
        prior.setdefault("first", (failure if confirmed and first < confirmed else first).isoformat())
    return _transfer(state, "payload-capture-failed", failure, progress, clock,
                     urgent is not None and (not progress or urgent >= progress)
                     and (not confirmed or urgent >= confirmed))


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
    key = f"appi-ingestion-{start:%Y%m%d%H}-{threshold}"
    return [_item(key, "ingestion", severity, cap, size, int((start + timedelta(days=1)).timestamp()), event=True)]


def _rolling_ingestion(api, state, clock):
    """本文テーブルには触れず、既存の24時間集計ルールの判定を取得する。"""
    workspace = api.targets.get("workspace")
    if not (workspace and api.targets.get("appi")):
        return []
    key = "appi-ingestion-high"
    name = f"la-{api.stem}-{key}"
    group = workspace.casefold().split("/providers/")[0]
    rule_id = group + "/providers/microsoft.insights/scheduledqueryrules/" + name.casefold()
    # Azure Monitor の種類により alertRule はリソース ID または名前。送信先やログ本文は要求しない。
    matches = {}
    for rule in (rule_id, name):
        page = api.arm(workspace + "/providers/Microsoft.AlertsManagement/alerts", "2019-03-01",
                       targetResource=workspace, alertRule=rule, includeContext="false", includeEgressConfig="false",
                       select="targetResource,alertRule,startDateTime,monitorCondition", pageCount=250, timeRange="30d")
        if page.get("nextLink") or not isinstance(page.get("value"), list):
            raise ValueError("Incomplete ingestion alert history")
        for item in page["value"]:
            info = item["properties"]["essentials"]
            if (info["targetResource"].casefold() != workspace.casefold()
                    or info["alertRule"].casefold() not in (rule_id, name.casefold())):
                raise ValueError("Unexpected ingestion alert scope")
            start = _time(info["startDateTime"])
            condition = info["monitorCondition"]
            if (start is None or start > clock or condition not in ("Fired", "Resolved")
                    or matches.get(start, condition) != condition):
                raise ValueError("Invalid ingestion alert state")
            matches[start] = condition
        if matches:
            break
    # 過去の解消記録や空の応答で別の障害を閉じない。手動の確認済み・終了操作も復旧とみなさない。
    history = state.setdefault(key, {})
    previous = _time(history.get("start"))
    opened = [at for at, condition in matches.items() if condition == "Fired"
              and (not previous or at > previous or (at == previous and history["active"]))]
    if opened:
        history.update(start=max(opened).isoformat(), active=True)
        return [_item(key, "ingestion-24h", "警告")]
    if history.get("active") and matches.get(previous) == "Resolved":
        history["active"] = False
        return [_item(key, "ingestion-24h", "復旧")]
    return []


def evaluate(api, state, current, *, failures=None):
    """取得失敗した観測だけを次回に残す。呼び出し元が部分結果を扱わない場合は全体を保留する。"""
    clock = current.astimezone(timezone.utc)
    result, staged = [], state.copy()
    for check, keys in ((_activity, ("changes", "health")), (_export, ("law-export-failed",)),
                        (_capture, ("payload-capture-failed",)), (_ingestion, ()),
                        (_rolling_ingestion, ("appi-ingestion-high",))):
        candidate = staged.copy()
        for key in keys:
            if key in candidate:
                candidate[key] = copy.deepcopy(candidate[key])
        try:
            observations = check(api, candidate, clock) if keys else check(api, clock)
        except Exception:
            if failures is None:
                raise
            failures.append("activity")
            continue
        result.extend(observations)
        staged = candidate
    state.clear()
    state.update(staged)
    return result
