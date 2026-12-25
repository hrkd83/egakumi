"""第08章で既存アラートだけを切り替える。呼出側で環境ロックを保持する。"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
import time

from deployment.helpers import cleanup
from deployment.helpers.notification_preflight import check_transition
from operations import monitoring
from operations.common import OperationError, poll_delay


_JOB_API = "2025-07-01"
_TYPES = {
    "metric": ("ma", "Microsoft.Insights/metricAlerts", monitoring.APIS["metric"]),
    "log": ("la", "Microsoft.Insights/scheduledQueryRules", monitoring.APIS["log"]),
    "normal": ("la", "Microsoft.Insights/scheduledQueryRules", "2026-03-01"),
    "activity": ("ala", "Microsoft.Insights/activityLogAlerts", "2020-10-01"),
}
# 通常のログ規則の KQL は PUT しない。固有の集計・条件で規則の取り違えを防ぐ。
_BASE = {"appi-ingestion-high": "IngestedGB = sum(_BilledSize)", "audit-write-failed": "AuditWriteFailures(StorageBlobLogs", "api-failure-rate": "FailureRate=",
         "apim-gateway-logs-missing": "MissingIntervals"}
_PAYLOAD = {"payload-audit-loss": "audit_loss ", "payload-capture-stalled": "| where SaveStopped",
            "payload-capture-delayed": "| where BacklogDelayed", "payload-capture-failed": "AZMSArchiveLogs",
            "payload-audit-gap": "let AuditConsole =", "payload-index-stale": "arg_max(TimeGenerated, Lag)",
            "payload-index-failed": "record.auditIndexFailure"}
_CERT = {"certificate-worker-failed": "certificate-job-failed", "certificate-worker-stale": "certificate-job:succeeded",
         "certificate-expiry-near": "certificate-job-expiry-unix:"}
_CA = "firewall-ca-execution"


def _require(ok):
    if not ok:
        raise OperationError("Existing notification alert configuration could not be verified")


@dataclass(frozen=True, repr=False)
class _Rule:
    kind: str
    key: str
    scopes: tuple
    metric: str = ""
    standard: object = None
    live: object = None


def _activity(subscription, network, storage, groups, services):
    def field(key, value):
        return {"field": key, "equals": value}

    def operations(paths):
        return {"anyOf": [field("operationName", f"{path}/{verb}") for path in paths for verb in ("write", "delete")]}

    admin = field("category", "Administrative")
    failed = field("status", "Failed")
    terminal = [admin, {"anyOf": [field("status", "Succeeded"), failed]}]
    failure = [admin, failed]
    yield _Rule("activity", "audit-storage-changed", tuple(storage), standard=terminal,
                live=failure + [field("resourceProvider", "Microsoft.Storage")])
    paths = ("virtualNetworks", "virtualNetworks/subnets", "networkSecurityGroups",
             "networkSecurityGroups/securityRules", "routeTables", "routeTables/routes",
             "azureFirewalls", "firewallPolicies", "firewallPolicies/ruleCollectionGroups")
    for name, scopes, condition in (
        ("network-config-changed", network, operations(["Microsoft.Network/" + path for path in paths])),
        ("access-changed", groups, operations(["Microsoft.Authorization/roleAssignments"])),
    ):
        yield _Rule("activity", name, tuple(scopes), standard=terminal + [condition], live=failure + [condition])
    for name, operation in (
        ("diagnostic-delete", "Microsoft.Insights/diagnosticSettings/delete"),
        ("diagnostic-write", "Microsoft.Insights/diagnosticSettings/write"),
        ("export-write", "Microsoft.OperationalInsights/workspaces/dataexports/write"),
        ("export-delete", "Microsoft.OperationalInsights/workspaces/dataexports/delete"),
    ):
        op = field("operationName", operation)
        yield _Rule("activity", "audit-pipeline-changed-" + name, (subscription,),
                    standard=terminal + [op], live=None if operation.endswith("diagnosticSettings/delete") else failure + [op])
    yield _Rule("activity", "service-health", (subscription,), standard=[field("category", "ServiceHealth")])
    yield _Rule("activity", "resource-health", tuple(services), standard=[
        field("category", "ResourceHealth"),
        {"anyOf": [field("properties.currentHealthStatus", status) for status in ("Unavailable", "Degraded")]},
    ])


def _ca_queries(stem, service_group):
    names = [f"caj-{stem}-ca-{kind}" if len(f"caj-{stem}-ca-{kind}") <= 31 else f"caj-{stem}-{kind}"
             for kind in ("applier", "issuer", "scheduler")]
    jobs = ", ".join(f'"{name}"' for name in names)
    prefixes = " or ".join(f'JobName startswith "{name}-"' for name in names)
    where = f"| where JobName in~ ({jobs}) or {prefixes}"
    system = "\n".join([
        "ContainerAppSystemLogs", where,
        '| where Type =~ "Error" or Reason in~ ("Failed", "BackOff", "Unhealthy") or Log has_any ("BackOff", "Failed", "Error")',
    ])
    union = "\n".join([
        "union isfuzzy=true", "  (ContainerAppConsoleLogs", "    " + where,
        '    | where Log startswith "Firewall CA execution failed." or Log startswith "Firewall CA root expires" or Log contains \'"restored"\'),',
        f"  ({system})",
    ])
    environment = f"{service_group}/providers/Microsoft.App/managedEnvironments/cae-{stem}-firewall-ca"
    suffix = f'\n| where _ResourceId =~ "{environment}"\n| project TimeGenerated'
    return union + suffix, system + suffix


def _same_scopes(actual, expected):
    _require(isinstance(actual, (tuple, list)) and actual and
             sorted(s.casefold() for s in actual) == sorted(s.casefold() for s in expected))


def _rules(ctx):
    config, state = ctx.config, ctx.state
    saved = state["outputs"]["ingressMonitoringPlan"]
    stem = config["resourceStem"]
    monitor, network, service = (monitoring._scope(ctx, layer) for layer in ("monitor", "nw", "svc"))
    groups = [monitoring._scope(ctx, layer) for layer in ("id", "nw", "monitor", "svc", "maint")]
    _same_scopes(saved["resourceGroupIds"], groups)
    _require(saved["resourceStem"] == stem and saved["resourceGroup"] == config["resourceGroupNames"]["monitor"]
             and saved["apimSkuName"] == config["services"]["apimSkuName"]
             and saved["enableLogAlerts"] is config["monitoring"]["enableLogAlerts"])
    workspace = monitoring._expected_scope(ctx, "audit-write-failed")
    gateway = monitoring._expected_scope(ctx, "agw-unhealthy-backend")
    firewall = monitoring._expected_scope(ctx, "firewall-unhealthy")
    apim = state["serviceResourceIds"]["apim"]
    _require(saved["monitoring"]["workspaceId"] == state["monitoring"]["workspaceId"] == workspace
             and saved["firewallId"] == firewall and saved["apimId"] == apim
             and apim.casefold().startswith((service + "/providers/Microsoft.ApiManagement/service/").casefold()))
    network_scopes = saved["networkResourceIds"]
    _require(network_scopes and all(s.casefold().startswith((network + "/providers/Microsoft.Network/").casefold())
                                    for s in network_scopes))
    yield _Rule("metric", "law-export-failed", (workspace,), "ExportFailed")
    yield _Rule("metric", "agw-no-healthy-backend", (gateway,), "HealthyHostCount")
    yield _Rule("metric", "agw-unhealthy-backend", (gateway,), "UnhealthyHostCount")
    for key in ("firewall-unavailable", "firewall-unhealthy"):
        yield _Rule("metric", key, (firewall,), "FirewallHealth")
    if saved["apimSkuName"] == "Premium":
        yield _Rule("metric", "apim-capacity-high", (apim,), "Capacity")
    accounts = []
    labels = {"collectPlatform": "platform", "collectDocumentIntelligence": "document-intelligence"}
    collectors = saved["storage"].get("collectorKeys", list(labels))
    _require(labels.keys() <= set(collectors))
    for key in collectors:
        label = labels.get(key)
        if not label:
            _require(re.fullmatch(r"collectFoundry-[a-z0-9-]+", key))
            label = "foundry-" + key.removeprefix("collectFoundry-")
        account = saved["storage"][key]
        resource = account["id"]
        _require(resource == state["storage"][key]["id"]
                 and resource.casefold().startswith((monitor + "/providers/Microsoft.Storage/storageAccounts/").casefold())
                 and account["blobServiceId"] == resource + "/blobServices/default")
        accounts.append(resource)
        yield _Rule("metric", f"audit-{label}-blob-availability", (account["blobServiceId"],), "Availability")
    subnets = config["network"]["subnetPrefixes"]
    _require(bool(saved["payloadAuditMonitoring"]) == ("relay" in subnets)
             and bool(saved["certificateMonitoring"]) == ("acme" in subnets))
    queries = dict(_BASE)
    if saved["payloadAuditMonitoring"]:
        hub = saved["payloadAuditMonitoring"]["eventHubNamespaceId"]
        _require(hub == monitor + "/providers/Microsoft.EventHub/namespaces/ehns-" + stem + "-audit")
        yield _Rule("metric", "payload-capture-backlog", (hub,), "CaptureBacklog")
        queries.update(_PAYLOAD)
    if saved["certificateMonitoring"]:
        queries.update(_CERT)
        yield _Rule("normal", "public-tls-normal", (workspace,))
    for key, marker in queries.items():
        yield _Rule("log", key, (workspace,), standard=marker)
    if "inspection" in subnets:
        yield _Rule("normal", "firewall-ca-normal", (workspace,))
        standard, live = _ca_queries(stem, service)
        yield _Rule("log", _CA, (workspace,), standard=standard, live=live)
    yield from _activity("/subscriptions/" + config["subscriptionId"], network_scopes, accounts, groups,
                         [gateway, apim, firewall])


def _owned(ctx, body, *, module="monitor"):
    tags = body["tags"]
    _require(tags["azd-product"] == ctx.config["productName"]
             and tags["azd-env-name"] == ctx.config["environmentName"] and tags["module"] == module)


def _one(criteria):
    items = criteria["allOf"]
    _require(isinstance(items, list) and len(items) == 1)
    return items[0]


def _group_id(ctx, suffix):
    return (monitoring._scope(ctx, "monitor") + "/providers/Microsoft.Insights/actionGroups/ag-"
            + ctx.config["resourceStem"] + "-" + suffix)


def _log_actions(props):
    # Azure Monitor は空の actionGroups、または空の actions 自体を省略する。
    # 明示的な null や不正な型、別の送信経路を空配列として扱わない。
    actions = props.get("actions", {})
    _require(isinstance(actions, dict))
    groups = actions.get("actionGroups", [])
    _require(isinstance(groups, list))
    return {**actions, "actionGroups": groups}


def _writable(body, kind):
    result = monitoring._writable(body, kind)
    if kind in ("log", "normal"):
        props = result["properties"]
        props["actions"] = _log_actions(props)
    return result


def _route(props, kind, group):
    """一つだけの既知の経路を対象にする。宛先・Webhook の追加は手動差分として止める。"""
    actions = props["actions"]
    routes = actions if kind == "metric" else actions["actionGroups"]
    _require(isinstance(routes, list) and len(routes) <= 1)
    if routes:
        if kind in ("metric", "activity"):
            record = routes[0]
            _require(all(k == "actionGroupId" or (k.casefold() == "webhookproperties" and v in (None, {}))
                         for k, v in record.items()))
            current = record["actionGroupId"]
        else:
            current = routes[0]
        _require(current.casefold() == group.casefold())
        routes.clear()


def _desired(ctx, rule, body):
    _owned(ctx, body)
    desired = _writable(body, rule.kind)
    props = desired["properties"]
    key, kind = rule.key, rule.kind
    group = _group_id(ctx, "cert" if kind == "normal" else "ops")
    _same_scopes(props["scopes"], rule.scopes)
    enabled = key not in ("payload-capture-stalled", "payload-capture-delayed")
    if kind == "log" and key != _CA and not key.startswith("payload-"):
        enabled = ctx.config["monitoring"]["enableLogAlerts"]
    _require(props["enabled"] is enabled)
    if kind == "activity":
        condition = props["condition"]
        _require(set(condition) == {"allOf"} and condition["allOf"] in (rule.standard, rule.live)
                 and condition["allOf"] is not None)
        if rule.live is not None:
            condition["allOf"] = rule.standard
    elif kind == "metric":
        item = _one(props["criteria"])
        _require(item["name"] == key and item["criterionType"] == "StaticThresholdCriterion"
                 and item["metricName"] == rule.metric)
    else:
        item = _one(props["criteria"])
        query = item["query"]
        _require(isinstance(query, str) and query.strip())
        if kind == "normal":
            _require(body["kind"] == "SimpleLogAlert" and "certificate-maintenance:" in query
                     and props["displayName"] == key.removesuffix("-normal") + " maintenance result")
        else:
            _require(body["kind"] == "LogAlert" and item["operator"] == "GreaterThan")
            if key == _CA:
                _require(props["displayName"] == "Firewall CA execution failure"
                         and query.split() in (rule.standard.split(), rule.live.split()))
                if query.split() != rule.standard.split():
                    item["query"] = rule.standard
            else:
                _require(props["displayName"] == key and rule.standard in query)
    _route(props, kind, group)
    return desired


@dataclass(frozen=True, repr=False)
class _Change:
    rule: _Rule
    target: str
    before: dict
    after: dict
    etag: str | None


@dataclass(frozen=True, repr=False)
class _Plan:
    rows: tuple


def _verify_group(ctx, suffix):
    identifier = _group_id(ctx, suffix)
    group = ctx.verify_resource(identifier, monitoring.APIS["recipients"], expected_type="Microsoft.Insights/actionGroups")
    _owned(ctx, group)
    props = group["properties"]
    addresses = ctx.config["monitoring"]["operatorEmailAddresses"]
    emails = props["emailReceivers"]
    _require(props["enabled"] is True and addresses and
             sorted(email["emailAddress"].casefold() for email in emails)
             == sorted(address.casefold() for address in addresses)
             and all(email.get("status", "Enabled") == "Enabled" for email in emails)
             and not any(value for key, value in props.items() if key.endswith("Receivers") and key != "emailReceivers"))
    return identifier


def _health_source(environment, job, container):
    return "\n".join([
        "ContainerAppConsoleLogs",
        f'| where TimeGenerated > ago(15m) and _ResourceId =~ "{environment}"',
        f'| where ContainerName =~ "{container}" and (JobName =~ "{job}" or JobName startswith "{job}-")',
    ])


def _health_query(source, container):
    return "\n".join([source,
                      f'| summarize Failed=countif(Log == "{container}:failed"), Healthy=countif(Log == "{container}:healthy")',
                      "| where Failed > 0 or Healthy == 0"])


_HEALTH_JOBS = (
    ("notify", "notification", "certificate", "notification-worker", 0, "*/5 * * * *"),
    ("mail", "sender", "mail", "notification-sender", 1, "1-59/5 * * * *"),
    ("watch", "watch", "mail", "notification-watch", 2, "2-59/5 * * * *"),
)


def _verify_health_rule(ctx, suffix, workspace, query, *, before=False):
    target = (monitoring._scope(ctx, "monitor") + "/providers/Microsoft.Insights/scheduledQueryRules/la-"
              + ctx.config["resourceStem"] + "-" + suffix + "-health")
    _, resource_type, api = _TYPES["log"]
    response = ctx.request("GET", target, api)
    if before and response["statusCode"] == 404:
        return False
    body = response["body"]
    _require(response["statusCode"] == 200 and body["id"].casefold() == target.casefold()
             and body["type"].casefold() == resource_type.casefold()
             and body["properties"].get("provisioningState", "Succeeded") == "Succeeded")
    _owned(ctx, body)
    props = body["properties"]
    _same_scopes(props["scopes"], [workspace])
    actions = _log_actions(props)
    groups = actions["actionGroups"]
    _require(all(not value for key, value in actions.items() if key not in ("actionGroups", "actionProperties")))
    if groups:
        labels = {"notification": "通知", "sender": "日本語メール送信"}
        _require(before and suffix in labels and isinstance(groups, list) and len(groups) == 1
                 and groups[0].casefold() == _group_id(ctx, "notification-health").casefold())
        subject = f'[通知基盤] {ctx.config["resourceStem"]} / {labels[suffix]}ジョブの実行状況'
        _require(actions.get("actionProperties") == {"Email.Subject": subject})
    else:
        _require(groups == [] and not actions.get("actionProperties"))
    criterion = _one(props["criteria"])
    _require(body["kind"] == "LogAlert" and body["identity"]["type"] == "SystemAssigned"
             and props["enabled"] is True and props["autoMitigate"] is True and props["severity"] == 1
             and props["evaluationFrequency"] == "PT5M" and props["windowSize"] == "PT15M"
             and criterion["query"].replace("\r\n", "\n").strip() == query
             and criterion["timeAggregation"] == "Count" and criterion["operator"] == "GreaterThan"
             and criterion["threshold"] == 0 and not criterion.get("dimensions")
             and criterion["failingPeriods"] == {"numberOfEvaluationPeriods": 1, "minFailingPeriodsToAlert": 1})
    return bool(groups)


def guard_health_rules(ctx):
    """死活ルールはジョブと一緒に配備される。既存の所有と旧送信先を事前に検査する。"""
    stem = ctx.config["resourceStem"]
    service = monitoring._scope(ctx, "svc") + "/providers/Microsoft.App/"
    workspace = ctx.state["monitoring"]["workspaceId"]
    routed = 0
    for key, suffix, env, container, _, _ in _HEALTH_JOBS:
        environment = service + f"managedEnvironments/cae-{stem}-{env}"
        source = _health_source(environment, f"job-{stem}-{key}", container)
        routed += _verify_health_rule(ctx, suffix, workspace, _health_query(source, container), before=True)
    if routed:
        _verify_group(ctx, "notification-health")
    return routed


def _recent_executions(ctx, job_id, minute, since=None):
    """配備後かつ直近15分に開始し、成功した定期実行を新しい順に返す。"""
    def execution_time(value):
        _require(isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:[0-5]\d)", value))
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise OperationError("Invalid notification execution timestamp") from None

    root = job_id + "/executions"
    # 配備前の実行中チェックと同じ、対象ジョブの一覧に限定した改ページ処理を使う。
    executions = cleanup._notification_collection(ctx.transport, root, "containerApps")
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=15)
    if since is not None:
        cutoff = max(cutoff, since)
    completed = []
    running = []
    prefix = job_id.rsplit("/", 1)[-1] + "-"
    for item in executions:
        _require(item["id"].rsplit("/", 1)[0].casefold() == root.casefold())
        props = item.get("properties")
        _require(isinstance(props, dict))
        start = execution_time(props.get("startTime"))
        if start < cutoff:
            continue
        name = item["name"]
        identifier = root + "/" + name
        _require(start <= now and name.startswith(prefix) and re.fullmatch(r"[a-z0-9-]+", name)
                 and item.get("id", identifier).casefold() == identifier.casefold())
        status = props.get("status")
        if status in ("Running", "Processing", "Pending"):
            running.append(start)
            continue
        # Azure は失敗した実行の endTime を返さないことがある。
        if status != "Succeeded":
            raise OperationError("A recent notification execution did not succeed")
        end = execution_time(props.get("endTime"))
        _require(start <= end <= now)
        trigger = props.get("triggerType")
        # ジョブ定義の triggerType だけでは手動実行も混ざる。実行側に起動元がなければ
        # CronJob の実行名に入る UTC の分と実際の開始時刻を突き合わせる。
        if trigger is None:
            slot = name.removeprefix(prefix)
            _require(slot.isdigit() and int(slot) % 5 == minute and 0 <= int(start.timestamp() // 60) - int(slot) < 5)
        else:
            _require(trigger in ("Schedule", "Scheduled") and start.minute % 5 == minute)
        completed.append((start, name))
    _require(completed and len(running) <= 1 and len({item[0] for item in completed}) == len(completed))
    completed.sort(reverse=True)
    _require(not running or (completed[0][0] < running[0] and running[0] > now - timedelta(minutes=5)))
    return tuple(name for _, name in completed)


def _verify_health_counts(ctx, workspace, source, container, executions):
    # 次の定期実行が完了しても、取り込み待ちの正常ログを照合できるようにする。
    # 失敗は実行名で絞らず、死活ルールと同じ15分間の全件を確認する。
    matches = " or ".join(
        f'(JobName =~ "{name}" or ContainerGroupName startswith "{name}-")' for name in executions
    )
    query = "\n".join([
        source,
        f'| summarize Failed=countif(Log == "{container}:failed"),',
        f'  Healthy=countif(Log == "{container}:healthy" and ({matches}))',
    ])
    result = ctx.request("POST", workspace + "/query", "2017-10-01", body={"query": query})
    data = result["body"]
    _require(result["statusCode"] == 200 and not data.get("error") and len(data["tables"]) == 1)
    table = data["tables"][0]
    _require([column["name"] for column in table["columns"]] == ["Failed", "Healthy"] and len(table["rows"]) == 1)
    failed, healthy = table["rows"][0]
    _require(type(failed) is int and failed == 0 and type(healthy) is int and healthy > 0)


def verify_health(ctx, *, since=None):
    """標準通知を外す前に独立した監視経路、定期実行、正常ログを照合する。受信確認は別途必要。"""
    try:
        _require(ctx.config["monitoring"]["notificationSettings"]["phase"] == "live")
        workspace = monitoring._expected_scope(ctx, "audit-write-failed")
        _same_scopes([ctx.state["monitoring"]["workspaceId"]], [workspace])
        service = monitoring._scope(ctx, "svc") + "/providers/Microsoft.App/"
        stem = ctx.config["resourceStem"]
        jobs = {}
        checks = []
        for key, suffix, env, container, minute, cron in _HEALTH_JOBS:
            name = f"job-{stem}-{key}"
            job_id = service + "jobs/" + name
            environment = service + f"managedEnvironments/cae-{stem}-{env}"
            job = ctx.verify_resource(job_id, _JOB_API, expected_type="Microsoft.App/jobs")
            _owned(ctx, job, module="monitor" if key == "notify" else "svc")
            props = jobs[key] = job["properties"]
            _same_scopes([props["environmentId"]], [environment])
            config = props["configuration"]
            _require(config["triggerType"] == "Schedule" and config["scheduleTriggerConfig"]["cronExpression"] == cron)
            source = _health_source(environment, name, container)
            _verify_health_rule(ctx, suffix, workspace, _health_query(source, container))
            checks.append((job_id, minute, source, container))
        check_transition("live", jobs, stem=stem)
        for job_id, minute, source, container in checks:
            executions = _recent_executions(ctx, job_id, minute, since)
            _verify_health_counts(ctx, workspace, source, container, executions)
    except (OperationError, cleanup.CleanupError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError):
        raise OperationError("Confirm all scheduled notification jobs, their health logs and independent alerts") from None


def plan(ctx):
    """非公開の全件計画。個別の資源情報は標準出力や公開記録へ渡さない。"""
    return _plan(ctx, foundation=False)


def inspect_foundation_routes(ctx):
    """第05章での再適用前は経路の差分だけを調べ、適用可能な計画を返さない。"""
    return summary(_plan(ctx, foundation=True))


def _plan(ctx, *, foundation):
    try:
        settings = ctx.config["monitoring"]
        phase = settings["notificationSettings"]["phase"]
        if foundation:
            _require(phase in ("prepare", "link"))
        else:
            _require(phase == "live" and settings["enableLogAlerts"] is True)
        rules = list(_rules(ctx))
        _require(len({r.key for r in rules}) == len(rules))
        attached = set()
        rows = []
        for rule in rules:
            prefix, kind, api = _TYPES[rule.kind]
            target = (f"{monitoring._scope(ctx, 'monitor')}/providers/{kind}/{prefix}-"
                      f"{ctx.config['resourceStem']}-{rule.key}")
            response = monitoring._read(ctx, target, api, kind)
            current = response["body"]
            before = _writable(current, rule.kind)
            actions = before["properties"]["actions"]
            if actions if rule.kind == "metric" else actions["actionGroups"]:
                attached.add("cert" if rule.kind == "normal" else "ops")
            rows.append(_Change(rule, target, before,
                                _desired(ctx, rule, current), monitoring._etag(response)))
        # 新規構築はグループ不要。移行時だけ既存グループの所有と他の受信経路を確認する。
        for suffix in sorted(attached):
            _verify_group(ctx, suffix)
        return _Plan(tuple(rows))
    except (KeyError, AttributeError, TypeError, ValueError, IndexError):
        raise OperationError("Invalid existing alert configuration or deployment state") from None


def summary(prepared):
    return {"targeted": len(prepared.rows), "changes": sum(row.before != row.after for row in prepared.rows)}


def _matches_update(ctx, row, actual):
    if actual == row.after:
        return True
    if row.rule.kind != "normal":
        return False
    # Azure Monitor は最後の宛先を外すと旧資材の件名も応答から省くことがある。
    # 送信内容は保持し、読み戻し時だけ既知の件名の省略を許す。
    category = row.rule.key.removesuffix("-normal")
    subject = f"[証明書の正常通知] {ctx.config['resourceStem']} / {category}"
    props = row.after["properties"]
    if props["actions"] != {"actionGroups": [], "actionProperties": {"Email.Subject": subject}}:
        return False
    without_subject = {**props, "actions": {"actionGroups": []}}
    return actual == {**row.after, "properties": without_subject}


def _update(ctx, row):
    kind = row.rule.kind
    _, resource_type, api = _TYPES[kind]
    fresh = monitoring._read(ctx, row.target, api, resource_type)
    _require(_writable(fresh["body"], kind) == row.before and monitoring._etag(fresh) == row.etag)
    # Activity Log は PATCH がタグだけのため、既存設定を保持して PUT する。
    if kind == "activity":
        method, body = "PUT", row.after
    else:
        changed = {key: value for key, value in row.after["properties"].items()
                   if value != row.before["properties"].get(key)}
        _require(changed and changed.keys() <= ({"criteria", "actions"} if row.rule.key == _CA else {"actions"}))
        method, body = "PATCH", {"properties": changed}
    result = ctx.request(method, row.target, api, body=body, headers={"If-Match": row.etag} if row.etag else None)
    if result.get("statusCode") not in (200, 201, 202):
        raise OperationError("Check current alert settings before retrying a rejected change")
    deadline = time.monotonic() + 120
    delay = poll_delay(result, default=0)
    for _ in range(30):
        if not monitoring._pause(delay, deadline, time.sleep, time.monotonic):
            break
        response = monitoring._read(ctx, row.target, api, resource_type, allow_pending=True)
        current = response["body"]
        actual = _writable(current, kind)
        confirmed = _matches_update(ctx, row, actual)
        _require(confirmed or actual == row.before)
        if confirmed and current["properties"].get("provisioningState", "Succeeded") == "Succeeded":
            return
        delay = poll_delay(response)
    raise OperationError("Verify alert state before retrying an unconfirmed change")


def apply(ctx, prepared):
    """事前計画と現物を再照合し、変更の必要な規則だけを更新する。"""
    current = plan(ctx)
    if current != prepared:
        raise OperationError("Prepare a new plan after an alert setting change")
    for row in current.rows:
        if row.before != row.after:
            _update(ctx, row)
    return summary(current)
