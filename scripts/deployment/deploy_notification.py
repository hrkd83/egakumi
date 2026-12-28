#!/usr/bin/env python3
"""第08章の通知サービスを個別配備する。計画は読み取りのみ。適用は監視開始と標準メール経路解除を一括で行う。"""
from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from datetime import datetime, timezone
import argparse
import json
import re
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "deployment"

from .helpers import cleanup, notification_alerts, notification_network, notification_preflight
from .helpers.log_privacy import foundry_audit_collectors
from .helpers.payload_audit import index_job_name
from .helpers.registry_naming import registry_name
from .helpers.tags import resource_tags
from .lifecycle import run
from operations import import_notification_image as notification_image
from operations.common import OperationContext, OperationError, poll_delay


MODULES = Path(__file__).resolve().parents[2] / "infra/modules"
DEPLOYMENT_API = cleanup.API["deployments"]
RUNTIME = MODULES / "monitoring/notification-runtime.bicep"
FIREWALL = MODULES / "network/notification-acs.bicep"
PENDING = ("Accepted", "Creating", "Running", "Updating")
GROUPS = ("id", "nw", "monitor", "svc", "maint")
RUNTIME_FIELDS = ("stem", "location", "profile", "tags", "serviceGroupName", "networkGroupName",
                  "senderSubnetId", "environmentId", "storageAccountName", "registryName", "registryServer", "targets")


def _require(condition, reason):
    if not condition:
        raise OperationError(reason)


class _FoundationRequired(OperationError):
    """旧基盤は第05章で通知ネットワークと配備情報を準備してから進める。"""


class _ImageImportError(OperationError):
    """ACRの一時許可と取り込み状況を確認してから再開する。"""


def _foundation(ctx):
    """第05章の完了記録と照合した入力だけを使う。外部のIDやテンプレートは受け取らない。"""
    config, state = ctx.config, ctx.state
    outputs = state["outputs"]
    plan = outputs.get("notificationPlan")
    if not plan or not outputs.get("gateway") or outputs.get("ingressSecrets", {}).get("enabled") is not True:
        raise _FoundationRequired("Complete the foundation including the notification network")
    stem = config["resourceStem"]
    monitor, svc, nw = (cleanup._rg_id(config, k) for k in ("monitor", "svc", "nw"))
    cert, ingress = outputs["certificateBootstrap"], outputs["ingressMonitoringPlan"]
    registry = registry_name(stem)
    app = svc + "/providers/Microsoft.App/managedEnvironments/cae-" + stem
    _require(set(plan) == set(RUNTIME_FIELDS) | {"mailPrefix", "firewallPolicyName"}
             and plan["stem"] == stem and plan["location"] == config["location"]
             and plan["profile"] == (config.get("capacityProfile") or "dev")
             and plan["tags"] == resource_tags(config, "monitor")
             and config["resourceGroupNames"]["id"] == "rg-" + stem + "-id"
             and plan["serviceGroupName"] == config["resourceGroupNames"]["svc"]
             and plan["networkGroupName"] == config["resourceGroupNames"]["nw"]
             and plan["environmentId"] == cert["environmentId"] == app + "-certificate"
             and plan["storageAccountName"] == cert["storageAccountName"] == "st" + stem.replace("-", "") + "cert"
             and plan["registryName"] == cert["registryName"] == registry
             and plan["registryServer"] == cert["registryServer"] == registry + ".azurecr.io"
             and plan["mailPrefix"] == config["network"]["subnetPrefixes"]["mail"]
             and plan["firewallPolicyName"] == "afwp-" + stem
             and cleanup._same(plan["senderSubnetId"], cleanup.subnet_resource_id(config, "mail")),
             "Compare the notification plan with the selected foundation")
    targets = plan["targets"]
    audit = state["storage"]
    expected = {
        "gateway": nw + "/providers/Microsoft.Network/applicationGateways/agw-" + stem,
        "gatewayPublicHost": config["gateway"]["publicHostName"],
        "portalPublicHost": config["portal"]["publicHostName"],
        "firewall": nw + "/providers/Microsoft.Network/azureFirewalls/afw-" + stem,
        "apim": ctx.service_id("apim"), "apimPremium": config["services"]["apimSkuName"] == "Premium",
        "appi": monitor + "/providers/Microsoft.Insights/components/appi-" + stem,
        "workspace": monitor + "/providers/Microsoft.OperationalInsights/workspaces/log-" + stem,
        "auditPlatform": audit["collectPlatform"]["id"],
        "auditDocument": audit["collectDocumentIntelligence"]["id"],
        "certificateEnvironment": cert["environmentId"], "certificateJobName": cert["jobName"],
        "resourceGroups": [cleanup._rg_id(config, k) for k in GROUPS],
    }
    collectors = foundry_audit_collectors(config)
    regions = {config["location"], config["documentIntelligenceLocation"], *(item["location"] for item in collectors)}
    extra = [audit[item["key"]]["id"] for item in collectors]
    _require(sorted(targets["regions"]) == sorted(regions)
             and sorted(targets["auditFoundry"]) == sorted(extra)
             and expected["workspace"] == state["monitoring"]["workspaceId"]
             and expected["appi"] == state["monitoring"]["appInsightsId"]
             and expected["firewall"] == ingress["firewallId"] and expected["apim"] == ingress["apimId"]
             and ingress["enableLogAlerts"] is config["monitoring"]["enableLogAlerts"],
             "Check monitoring resource ownership")
    if "inspection" in config["network"]["subnetPrefixes"]:
        jobs = []
        for kind in ("scheduler", "issuer", "applier"):
            name = f"caj-{stem}-ca-{kind}"
            jobs.append(name if len(name) <= 31 else f"caj-{stem}-{kind}")
        expected.update(firewallEnvironment=app + "-firewall-ca", firewallJobs=jobs)
    if "relay" in config["network"]["subnetPrefixes"]:
        payload = {
            "environmentId": app + "-audit",
            "appName": "ca-" + stem + "-audit",
            "indexEnvironmentId": monitor + "/providers/Microsoft.App/managedEnvironments/cae-" + stem + "-audit-index",
            "indexJobName": index_job_name(stem),
            "eventHubNamespaceId": monitor + "/providers/Microsoft.EventHub/namespaces/evhns-" + stem + "-audit",
        }
        _require(ingress.get("payloadAuditMonitoring") == payload, "Check payload audit monitoring resources")
        expected.update(payloadEnvironment=payload["environmentId"], payloadAppName=payload["appName"],
                        payloadIndexEnvironment=payload["indexEnvironmentId"], payloadIndexJobName=payload["indexJobName"],
                        payloadEventHub=payload["eventHubNamespaceId"])
    _require(set(targets) == set(expected) | {"auditFoundry", "regions"}
             and all(targets[key] == value for key, value in expected.items()),
             "Check notification targets before changing permission scopes")
    return plan


def _runtime_inputs(ctx, foundation):
    monitoring = ctx.config["monitoring"]
    return {**{key: foundation[key] for key in RUNTIME_FIELDS},
            "settings": {**monitoring["notificationSettings"], "imageDigest": notification_image.IMAGE_DIGEST},
            "contact": {"operatorEmailAddresses": monitoring["operatorEmailAddresses"]}}


def _template(source, params):
    template = run(["az", "bicep", "build", "--file", str(source), "--stdout"], timeout=180)
    spec = template["parameters"]
    _require(set(spec) == set(params) and all(spec[k]["type"].lower() == "secureobject"
             for k in ("settings", "contact") if k in spec), "Unexpected notification module contract")
    return template


def _requires_live_verification(history, params):
    if history is None:
        return False
    saved = history["parameters"]
    targets = saved["targets"].get("value")
    _require(isinstance(targets, dict), "Check saved notification targets")
    return (saved["registryName"].get("value") != params["registryName"]
            or any(targets.get(key) != params["targets"].get(key)
                   for key in ("payloadIndexEnvironment", "payloadIndexJobName")))


def _check_previous_targets(ctx, props, params):
    """過去の成功記録でも所属、配備先、監視対象の種類が異なる場合は引き継がない。"""
    saved = props["parameters"]
    registry = saved["registryName"].get("value")
    targets = saved["targets"].get("value")
    _require(props["provisioningState"] == "Succeeded"
             and isinstance(registry, str) and re.fullmatch("[a-z0-9]{5,50}", registry)
             and saved["registryServer"].get("value") == registry + ".azurecr.io"
             and all(saved[k].get("value") == params[k] for k in ("tags", "profile", "location"))
             and isinstance(targets, dict) and targets.keys() == params["targets"].keys(),
             "Unknown notification deployment parameters")
    monitor = cleanup._rg_id(ctx.config, "monitor") + "/providers/"
    providers = {"workspace": "Microsoft.OperationalInsights/workspaces/",
                 "payloadEventHub": "Microsoft.EventHub/namespaces/"}
    for key, value in targets.items():
        if key in providers:
            prefix = re.escape(monitor + providers[key])
            _require(isinstance(value, str) and re.fullmatch(prefix + "[a-zA-Z0-9-]+", value, re.IGNORECASE),
                     "Unexpected notification monitoring scope")
        elif key == "payloadIndexEnvironment":
            # 同じ基盤の同名環境に限り、現物の監視先と配信リンクの確認に進める。
            suffix = "/providers/Microsoft.App/managedEnvironments/cae-" + ctx.config["resourceStem"] + "-audit-index"
            _require(any(value == cleanup._rg_id(ctx.config, group) + suffix for group in GROUPS),
                     "Unexpected audit index environment")
        else:
            _require(value == params["targets"][key], "Unexpected notification target")


def _deployment(ctx, key, params):
    """同名の増分配備を上書きする前に、所属・状態・対象環境を照合する。"""
    layer = "nw" if key == "acs" else "monitor"
    name = ctx.config["resourceStem"] + "-notification-" + key
    path = cleanup._rg_id(ctx.config, layer) + "/providers/Microsoft.Resources/deployments/" + name
    response = ctx.request("GET", path, DEPLOYMENT_API)
    if response["statusCode"] == 404:
        return path, None
    _require(response["statusCode"] == 200, "Cannot read the existing deployment")
    item = response["body"]
    props = item["properties"]
    saved = props.get("parameters", {})
    keys = ("stem", "monitoringGroup", "firewallPolicyName", "mailPrefix") if key == "acs" else (
        "stem", "serviceGroupName", "networkGroupName", "senderSubnetId", "environmentId",
        "storageAccountName")
    _require(cleanup._same(item["id"], path)
             and isinstance(props.get("correlationId"), str) and props["correlationId"].strip()
             and props["mode"] == "Incremental" and set(saved) == set(params)
             and all(saved[k].get("value") == params[k] for k in keys)
             and props["provisioningState"] in (*PENDING, "Failed", "Canceled", "Succeeded"),
             "Unknown notification deployment")
    if key == "workloads":
        if _requires_live_verification(props, params):
            _check_previous_targets(ctx, props, params)
        else:
            _require(saved["registryServer"].get("value") == params["registryServer"], "Unexpected registry server")
    return path, props


def _deploy(ctx, key, params, template, verified=None):
    path, before = _deployment(ctx, key, params)
    _require(not before or before["provisioningState"] not in PENDING, "Deployment in progress")
    if key == "workloads" and (verified is not None or _requires_live_verification(before, params)):
        _require(before == verified, "Recheck notification deployment and live jobs before updating")
    body = {"properties": {"mode": "Incremental", "template": template,
                           "parameters": {k: {"value": v} for k, v in params.items()}}}
    reply = ctx.request("PUT", path, DEPLOYMENT_API, body=body)
    _require(reply["statusCode"] in (200, 201, 202), "Notification deployment rejected")
    accepted = ((reply.get("body") or {}).get("properties") or {}).get("correlationId")
    deadline = time.monotonic() + 1800
    while True:
        delay = poll_delay(reply)
        _require(delay < deadline - time.monotonic(), "Check pending deployment before retry")
        time.sleep(delay)
        _, actual = _deployment(ctx, key, params)
        if actual is None or (before and actual["correlationId"] == before["correlationId"]):
            continue
        _require(not accepted or actual["correlationId"] == accepted, "Deployment changed while waiting")
        _require(key != "workloads" or not _requires_live_verification(actual, params),
                 "Verify the deployed registry and audit index")
        if actual["provisioningState"] == "Succeeded":
            return
        _require(actual["provisioningState"] in PENDING, "Check the failed deployment before retry")
        reply = {}


def _verify_live_jobs(ctx, jobs, identities):
    """履歴を補う現物検査。定期ジョブの固定版、実行ID、監視先、送信側のリンク先を照合する。"""
    cfg = ctx.config
    plan = _foundation(ctx)
    targets = plan["targets"]
    notification_preflight.deployed("live", jobs, stem=plan["stem"], digest=notification_image.IMAGE_DIGEST)
    registry = (cleanup._rg_id(cfg, "svc") + "/providers/Microsoft.ContainerRegistry/registries/"
                + plan["registryName"])
    _require(cleanup._same(ctx.state["outputs"]["certificateBootstrap"].get("registryId"), registry),
             "Verify the registry resource")
    notification_image._check(ctx, registry, "None")
    for key, job in jobs.items():
        monitor = key == "notify"
        pull = cleanup._notification_identity(cfg, "notify-pull" if monitor else "mail-pull")
        entries = job["configuration"].get("registries")
        _require(isinstance(entries, list) and len(entries) == 1
                 and entries[0].get("server") == plan["registryServer"]
                 and cleanup._same(entries[0].get("identity"), pull)
                 and not entries[0].get("username") and not entries[0].get("passwordSecretRef"),
                 "Verify the active notification registry")
        env = {item["name"]: item.get("value") for item in job["template"]["containers"][0]["env"]}
        client = identities["notify" if monitor else "notify-send"].get("clientId")
        _require(client and env.get("AZURE_CLIENT_ID") == client
                 and env.get("NOTIFICATION_PROFILE") == plan["profile"], "Verify the active notification identity")
        if monitor:
            _require(env.get("NOTIFICATION_WORKSPACE_ID") == targets["workspace"]
                     and env.get("NOTIFICATION_SUBSCRIPTION_ID") == cfg["subscriptionId"]
                     and env.get("NOTIFICATION_RESOURCE_GROUP") == cfg["resourceGroupNames"]["monitor"]
                     and env.get("NOTIFICATION_STEM") == plan["stem"]
                     and json.loads(env["NOTIFICATION_TARGETS"]) == targets, "Verify the active notification targets")
        else:
            links = json.loads(env["NOTIFICATION_PORTAL_RESOURCES"])
            _require(links.get("workspace") == targets["workspace"]
                     and links.get("payloadEventHub") == targets.get("payloadEventHub", "")
                     and links.get("payloadAppName") == targets.get("payloadAppName", "")
                     and links.get("payloadIndexJobName") == targets.get("payloadIndexJobName", "")
                     and env.get("NOTIFICATION_PRODUCT_NAME") == cfg["productName"]
                     and env.get("NOTIFICATION_ENVIRONMENT_NAME") == cfg["environmentName"]
                     and env.get("NOTIFICATION_DOMAIN") == cfg["monitoring"]["notificationSettings"]["domainName"],
                     "Verify the active notification delivery settings")
    notification_alerts.verify_health(ctx)


def _verify_live_outbox(ctx, container, existing, identities, iam):
    """増分配備の履歴だけでは所有を確定できない場合は、保存先と2つの専用割当を必須とする。"""
    cfg = ctx.config
    svc = cleanup._rg_id(cfg, "svc")
    account = container.split("/blobServices/")[0]
    kind = "Microsoft.Storage/storageAccounts"
    _require(len(identities) == 4 and existing and cleanup._same(existing.get("type"), kind + "/blobServices/containers")
             and existing["properties"].get("metadata") == {"delivery": "live"}
             and cleanup._same(ctx.state["outputs"]["certificateBootstrap"].get("storageAccountId"), account),
             "Verify the live outbox and its identities")
    storage = ctx.verify_resource(account, cleanup.API["storage"], kind)
    props = cleanup._notification_properties(cfg, account, kind, cfg["location"], storage, module="svc")
    _require(props.get("provisioningState") == "Succeeded" and props.get("publicNetworkAccess") == "Disabled"
             and props.get("allowBlobPublicAccess") is False and props.get("allowSharedKeyAccess") is False,
             "Verify the private outbox account")
    grants, definitions = iam
    role = svc + "/providers/Microsoft.Authorization/roleDefinitions/" + cleanup._arm_guid(svc, "notification-outbox")
    _require(role in definitions, "Confirm the dedicated outbox role")
    definition = cleanup._notification_read(ctx.transport, role, "authorization")
    actions = cleanup._notification_roles(cfg, None)["outbox"][2]
    _require(definition and definition["properties"]["permissions"][0].get("actions") == actions,
             "Confirm delivery control access")
    principals = [identities[key].get("principalId") for key in ("notify", "notify-send")]
    assignments = container + "/providers/Microsoft.Authorization/roleAssignments/"
    _require(all(principals) and not cleanup._same(*principals)
             and all(assignments + cleanup._arm_guid(container, value, role) in grants for value in principals),
             "Verify both outbox grants")


def _guard_existing(ctx, phase, assets, jobs=None, history=None):
    """同名の手動作成資源に、配備から新しい権限や通知先を設定しない。"""
    cfg, stem = ctx.config, ctx.config["resourceStem"]
    kind = "Microsoft.ManagedIdentity/userAssignedIdentities"
    identities = {}
    for name in ("notify", "notify-send", "notify-pull", "mail-pull"):
        path = cleanup._notification_identity(cfg, name)
        obj = cleanup._notification_read(ctx.transport, path, "identity")
        if obj is not None:
            identities[name] = cleanup._notification_properties(cfg, path, kind, cfg["location"], obj, module="id")
    iam = cleanup._notification_iam(cfg, ctx.transport, assets)
    if phase == "live":
        check_live = _requires_live_verification(history, ctx.state["outputs"]["notificationPlan"])
        container = (cleanup._rg_id(cfg, "svc") + "/providers/Microsoft.Storage/storageAccounts/st"
                     + stem.replace("-", "") + "cert/blobServices/default/containers/notification-outbox")
        existing = cleanup._notification_read(ctx.transport, container, "storage")
        if existing is not None:
            _require(cleanup._same(existing.get("id"), container)
                     and existing["properties"].get("publicAccess") == "None"
                     and _valid_metadata(existing["properties"])
                     and not existing["properties"].get("hasImmutabilityPolicy")
                     and not existing["properties"].get("hasLegalHold"),
                     "Check the notification outbox before reusing it")
            delivery = (cleanup._rg_id(cfg, "svc") + "/providers/Microsoft.Resources/deployments/"
                        + stem + "-notification-outbox")
            response = ctx.request("GET", delivery, DEPLOYMENT_API)
            if response["statusCode"] == 404:
                check_live = True
            else:
                record = response.get("body") or {}
                _require(response["statusCode"] == 200 and cleanup._same(record.get("id"), delivery)
                         and record["properties"].get("provisioningState") == "Succeeded"
                         and any(cleanup._same(r.get("id"), container)
                                 for r in record["properties"].get("outputResources", [])),
                         "Unverified outbox deployment")
        if check_live:
            _verify_live_outbox(ctx, container, existing, identities, iam)
            _verify_live_jobs(ctx, jobs or {}, identities)


def _check_executions(ctx, jobs):
    """実行中や判定不能のジョブを更新してキューの参照先を変えない。"""
    targets = cleanup._notification_jobs(ctx.config)
    for name in jobs:
        scope = targets[name][0] + "/executions"
        for item in cleanup._notification_collection(ctx.transport, scope, "containerApps"):
            _require(cleanup._same(item["id"].rsplit("/", 1)[0], scope)
                     and item["properties"]["status"] in ("Succeeded", "Failed", "Stopped"),
                     "Wait for existing notification executions to finish")


def _valid_metadata(properties):
    return properties.get("metadata") in (None, {}, {"delivery": "paused"}, {"delivery": "live"})


def _delivery_gate(ctx, *, release=False, allow_legacy=False):
    """送信先を制御するのは配備者だけ。ジョブにコンテナー設定の変更権限は付与しない。"""
    account = "st" + ctx.config["resourceStem"].replace("-", "") + "cert"
    path = (cleanup._rg_id(ctx.config, "svc") + "/providers/Microsoft.Storage/storageAccounts/"
            + account + "/blobServices/default/containers/notification-outbox")
    current = ctx.request("GET", path, cleanup.API["storage"])
    body = current.get("body") or {}
    props = body.get("properties", {})
    _require(current["statusCode"] == 200 and cleanup._same(body.get("id"), path)
             and props.get("publicAccess") == "None" and _valid_metadata(props)
             and not props.get("hasImmutabilityPolicy") and not props.get("hasLegalHold"),
             "Verify the private delivery container")
    mode = (props.get("metadata") or {}).get("delivery")
    # 旧版の手動待機・定期送信では配信状態のメタデータがない。保留中と区別する。
    if mode is None and allow_legacy and not release:
        return "legacy"
    _require(mode in ("paused", "live"), "Check delivery control")
    if release and mode == "paused":
        result = ctx.request("PATCH", path, cleanup.API["storage"],
                             body={"properties": {"metadata": {"delivery": "live"}}},
                             headers={"If-Match": body["etag"]} if body.get("etag") else None)
        _require(result["statusCode"] == 200 and _delivery_gate(ctx) == "live", "Verify delivery activation")
        return "live"
    return mode


def _wait_healthy(ctx, started):
    """待機するのは今回の配備以降の定期実行と集計ログ。受信箱の合否とは分ける。"""
    deadline = time.monotonic() + 1200
    while True:
        try:
            notification_alerts.verify_health(ctx, since=started)
            return
        except OperationError:
            if time.monotonic() + 30 >= deadline:
                raise
            time.sleep(30)


def _runtime(ctx, args, stage):
    foundation = _foundation(ctx)
    params = _runtime_inputs(ctx, foundation)
    jobs, assets = notification_preflight.verify(ctx.config, ctx.transport)
    _check_executions(ctx, jobs)
    key = "workloads"
    _, history = _deployment(ctx, key, params)
    _require(not history or history["provisioningState"] not in PENDING, "Deployment is pending")
    _guard_existing(ctx, stage, assets, jobs, history)
    health_routes = notification_alerts.guard_health_rules(ctx)
    prepared = notification_alerts.plan(ctx)
    counts = notification_alerts.summary(prepared)
    # 初回は健全性と標準経路の解除を確認するまでメール送信を止める。既に切替済みなら止めない。
    delivery = _delivery_gate(ctx, allow_legacy=True) if jobs else "unconfigured"
    hold = delivery != "live" or bool(counts["changes"] or health_routes)
    params["settings"] = {**params["settings"], "holdDelivery": hold}
    firewall = notification_network.plan(ctx, foundation, assets, initial=not jobs)
    modules = [(key, params, _template(RUNTIME, params))]
    if firewall:
        _, previous = _deployment(ctx, "acs", firewall)
        _require(not previous or previous["provisioningState"] not in PENDING, "Deployment is pending")
        modules.insert(0, ("acs", firewall, _template(FIREWALL, firewall)))
    deployed_at = None
    if history and history["provisioningState"] == "Succeeded" and not _requires_live_verification(history, params):
        try:
            notification_preflight.deployed(stage, jobs, stem=foundation["stem"], digest=notification_image.IMAGE_DIGEST)
        except notification_preflight.NotificationConflict:
            pass  # 版の更新時やジョブが不足している場合は取り込み記録で判断する。
        else:
            deployed_at = history.get("timestamp")
    try:
        image_action = notification_image.ensure(ctx, execute=args.execute, deployed_at=deployed_at)
    except (Exception, KeyboardInterrupt):
        raise _ImageImportError("Check the registry before retry") from None
    if args.execute:
        for suffix, inputs, template in modules:
            if suffix == key:
                if jobs:
                    _check_executions(ctx, jobs)
                _require(notification_alerts.guard_health_rules(ctx) == health_routes,
                         "Recheck the existing health alert routes")
            _deploy(ctx, suffix, inputs, template, history if suffix == key else None)
            if suffix == "acs":
                _require(notification_network.plan(ctx, foundation, assets, initial=not jobs) is None,
                         "Confirm the dedicated ACS rule before granting permissions")
        started = datetime.now(timezone.utc)
        jobs, current = notification_preflight.verify(ctx.config, ctx.transport)
        _require(assets == current, "Check the communication service after deployment")
        notification_preflight.deployed(stage, jobs, stem=foundation["stem"], digest=params["settings"]["imageDigest"])
        _require(notification_network.plan(ctx, foundation, current) is None, "Check the delivery network")
        _require(_delivery_gate(ctx) == ("paused" if hold else "live"), "Unexpected delivery state")
        _wait_healthy(ctx, started)
        notification_alerts.apply(ctx, prepared)
        after = notification_alerts.summary(notification_alerts.plan(ctx))
        _require(after["changes"] == 0 and after["targeted"] == counts["targeted"], "Check the alert changes")
        _require(notification_alerts.guard_health_rules(ctx) == 0, "Check the health alert routes")
        delivery = _delivery_gate(ctx, release=True)
        _require(delivery == "live", "Verify delivery activation")
    return {"action": stage, "modules": [item[0] for item in modules], "deletions": 0,
            "imageDigest": notification_image.IMAGE_DIGEST, "imageAction": image_action,
            "alerts": counts, "healthRoutesToDetach": health_routes, "delivery": delivery,
            "scheduled": len(jobs) == 3 and all(job["configuration"]["triggerType"] == "Schedule"
                                              for job in jobs.values()), "deliveryVerified": False}


def _run(args):
    initial = OperationContext.load(args.config, runtime_root=args.runtime_root)
    with initial.locked():
        ctx = OperationContext.load(args.config, runtime_root=args.runtime_root)
        _require((ctx.config_path, ctx.workspace, ctx.config, ctx.state) ==
                 (initial.config_path, initial.workspace, initial.config, initial.state), "Deployment selection changed")
        stage = ctx.config["monitoring"]["notificationSettings"]["phase"]
        _require(stage == "live", "Select live for notification deployment")
        # 通信を初期化し、所属する監視RGとワークスペースを確認する。
        ctx.verify_resource(ctx.state["monitoring"]["workspaceId"], "2023-09-01",
                            "Microsoft.OperationalInsights/workspaces")
        plan = _runtime(ctx, args, stage)
        result = {"status": "applied" if args.execute else "planned", **plan}
        ctx.record("notification-deployment", result)
        return result


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise OperationError("Invalid arguments")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--execute", action="store_true", help="確認した段階を対象環境に適用する")
    try:
        result = _run(parser.parse_args(argv))
    except _FoundationRequired:
        print(json.dumps({"status": "failed", "requiredChapter": "05"}))
        return 1
    except _ImageImportError:
        print(json.dumps({"status": "failed", "checkRegistryBypass": True}))
        return 1
    except (Exception, KeyboardInterrupt):
        # 資源ID・入力・宛先・応答を出力しない。受付不明の変更要求を自動で再送しない。
        print(json.dumps({"status": "failed", "checkDeploymentBeforeRetry": True}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
