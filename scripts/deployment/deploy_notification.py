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
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "deployment"

from .helpers import cleanup, notification_alerts, notification_network, notification_preflight
from .helpers.log_privacy import foundry_audit_collectors
from .helpers.tags import resource_tags
from .lifecycle import run
from operations import import_notification_image as notification_image
from operations.common import OperationContext, OperationError, poll_delay


MODULES = Path(__file__).resolve().parents[2] / "infra/modules"
DEPLOYMENT_API = cleanup.API["deployments"]
RUNTIME = MODULES / "monitoring/notification-runtime.bicep"
FIREWALL = MODULES / "network/notification-acs.bicep"
PENDING = ("Accepted", "Creating", "Running", "Updating")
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
    registry = "acr" + stem.replace("-", "")
    app = svc + "/providers/Microsoft.App/managedEnvironments/cae-" + stem
    _require(set(plan) == set(RUNTIME_FIELDS) | {"mailPrefix", "firewallPolicyName"}
             and plan["stem"] == stem and plan["location"] == config["location"]
             and plan["profile"] == (config.get("capacityProfile") or "dev")
             and plan["tags"] == resource_tags(config, "monitor")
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
        "workspace": monitor + "/providers/Microsoft.OperationalInsights/workspaces/law-" + stem,
        "auditPlatform": audit["collectPlatform"]["id"],
        "auditDocument": audit["collectDocumentIntelligence"]["id"],
        "certificateEnvironment": cert["environmentId"], "certificateJobName": cert["jobName"],
        "resourceGroups": [cleanup._rg_id(config, k) for k in ("id", "nw", "monitor", "svc", "maint")],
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
        payload = ingress["payloadAuditMonitoring"]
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
        "stem", "serviceGroupName", "networkGroupName", "senderSubnetId", "environmentId", "registryName",
        "storageAccountName")
    _require(cleanup._same(item["id"], path)
             and isinstance(props.get("correlationId"), str) and props["correlationId"].strip()
             and props["mode"] == "Incremental" and set(saved) == set(params)
             and all(saved[k].get("value") == params[k] for k in keys)
             and props["provisioningState"] in (*PENDING, "Failed", "Canceled", "Succeeded"),
             "Unknown notification deployment")
    return path, props


def _deploy(ctx, key, params, template):
    path, before = _deployment(ctx, key, params)
    _require(not before or before["provisioningState"] not in PENDING, "Deployment in progress")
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
        if actual["provisioningState"] == "Succeeded":
            return
        _require(actual["provisioningState"] in PENDING, "Check the failed deployment before retry")
        reply = {}


def _guard_existing(ctx, phase, assets):
    """同名の手動作成資源に、配備から新しい権限や通知先を設定しない。"""
    cfg, stem = ctx.config, ctx.config["resourceStem"]
    ids = [("svc", "mail-pull"), ("monitor", "notify-send"), ("svc", "notify-pull"), ("monitor", "notify")]
    for layer, name in ids:
        kind = "Microsoft.ManagedIdentity/userAssignedIdentities"
        path = cleanup._rg_id(cfg, layer) + f"/providers/{kind}/id-{stem}-{name}"
        obj = cleanup._notification_read(ctx.transport, path, "identity")
        if obj is not None:
            # 監視ジョブの pull ID はサービス RG に置き、監視モジュールのタグを付ける。
            module = "monitor" if name == "notify-pull" else layer
            cleanup._notification_properties(cfg, path, kind, cfg["location"], obj, module=module)
    cleanup._notification_iam(cfg, ctx.transport, assets)
    if phase == "live":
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
                        + stem + "-notification-sender-job")
            record = cleanup._notification_read(ctx.transport, delivery, "deployments")
            _require(record and cleanup._same(record.get("id"), delivery)
                     and any(cleanup._same(r.get("id"), container)
                             for r in record["properties"].get("outputResources", [])),
                     "Unverified outbox deployment")


def _check_executions(ctx, jobs):
    """実行中や判定不能のジョブを更新してキューの参照先を変えない。"""
    base = cleanup._rg_id(ctx.config, "svc") + "/providers/Microsoft.App/jobs/job-" + ctx.config["resourceStem"]
    for name in jobs:
        scope = base + "-" + name + "/executions"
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
    _guard_existing(ctx, stage, assets)
    health_routes = notification_alerts.guard_health_rules(ctx)
    prepared = notification_alerts.plan(ctx)
    counts = notification_alerts.summary(prepared)
    # 初回は健全性と標準経路の解除を確認するまでメール送信を止める。既に切替済みなら止めない。
    delivery = _delivery_gate(ctx, allow_legacy=True) if jobs else "unconfigured"
    hold = delivery != "live" or bool(counts["changes"] or health_routes)
    params["settings"] = {**params["settings"], "holdDelivery": hold}
    firewall = notification_network.plan(ctx, foundation, assets, initial=not jobs)
    key = "workloads"
    modules = [(key, params, _template(RUNTIME, params))]
    if firewall:
        modules.insert(0, ("acs", firewall, _template(FIREWALL, firewall)))
    deployed_at = None
    for suffix, inputs, _ in modules:
        _, saved = _deployment(ctx, suffix, inputs)
        _require(not saved or saved["provisioningState"] not in PENDING, "Deployment is pending")
        if suffix == key and saved and saved["provisioningState"] == "Succeeded":
            try:
                notification_preflight.deployed(stage, jobs, stem=foundation["stem"],
                                                digest=notification_image.IMAGE_DIGEST)
            except notification_preflight.NotificationConflict:
                pass  # 版の更新時やジョブが不足している場合は取り込み記録で判断する。
            else:
                deployed_at = saved.get("timestamp")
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
            _deploy(ctx, suffix, inputs, template)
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
