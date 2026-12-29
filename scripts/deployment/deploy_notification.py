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
    """第05章の基盤と現在の構築入力を照合する。外部のIDやテンプレートは受け取らない。"""
    config, state = ctx.config, ctx.state
    outputs = state["outputs"]
    plan = outputs.get("notificationPlan")
    if not plan or not outputs.get("gateway"):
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


def _image_timestamp(history, plan, jobs):
    """旧記録は同じ ACR で同じ版が稼働するときだけ、取り込みの省略に使う。"""
    if not history or history["provisioningState"] != "Succeeded":
        return None
    try:
        saved = history["parameters"]
        if any(saved[k]["value"] != plan[k] for k in ("registryName", "registryServer")):
            return None
        notification_preflight.deployed("live", jobs, stem=plan["stem"], digest=notification_image.IMAGE_DIGEST)
        stamp = history["timestamp"]
        if isinstance(stamp, str) and datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo is not None:
            return stamp
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _deployment(ctx, key):
    """同名配備の状態と今回の操作を識別する。過去のテンプレート入力には依存しない。"""
    layer = "nw" if key == "acs" else "monitor"
    name = ctx.config["resourceStem"] + "-notification-" + key
    path = cleanup._rg_id(ctx.config, layer) + "/providers/Microsoft.Resources/deployments/" + name
    response = ctx.request("GET", path, DEPLOYMENT_API)
    if response["statusCode"] == 404:
        return path, None
    _require(response["statusCode"] == 200, "Cannot read the existing deployment")
    item = response["body"]
    props = item["properties"]
    _require(cleanup._same(item["id"], path)
             and isinstance(props.get("correlationId"), str) and props["correlationId"].strip()
             and props["provisioningState"] in (*PENDING, "Failed", "Canceled", "Succeeded"),
             "Unknown notification deployment")
    return path, props


def _deploy(ctx, key, params, template, verified):
    path, before = _deployment(ctx, key)
    _require(not before or before["provisioningState"] not in PENDING, "Deployment in progress")
    _require((before or {}).get("correlationId") == (verified or {}).get("correlationId"),
             "Recheck notification deployment and live jobs before updating")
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
        _, actual = _deployment(ctx, key)
        if actual is None or (before and actual["correlationId"] == before["correlationId"]):
            continue
        _require(not accepted or actual["correlationId"] == accepted, "Deployment changed while waiting")
        if actual["provisioningState"] == "Succeeded":
            saved = actual.get("parameters") or {}
            _require(actual.get("mode") == "Incremental" and set(saved) == set(params)
                     and all(saved[k].get("value") == value for k, value in params.items()
                             if k not in ("settings", "contact")),
                     "Verify the submitted notification deployment")
            return
        _require(actual["provisioningState"] in PENDING, "Check the failed deployment before retry")
        reply = {}


def _verify_live_jobs(ctx, jobs, identities, *, deployed):
    """既存ジョブの配備元、実行ID、監視先、送信側のリンク先を照合する。版の更新を許可する。"""
    cfg = ctx.config
    plan = _foundation(ctx)
    targets = plan["targets"]
    notification_preflight.check_transition("live", jobs, stem=plan["stem"])
    registry = (cleanup._rg_id(cfg, "svc") + "/providers/Microsoft.ContainerRegistry/registries/"
                + plan["registryName"])
    _require(cleanup._same(ctx.state["outputs"]["certificateBootstrap"].get("registryId"), registry),
             "Verify the registry resource")
    notification_image._check(ctx, registry, "None")
    for key, job in jobs.items():
        monitor = key == "notify"
        pull = cleanup._notification_identity(cfg, "notify-pull" if monitor else "mail-pull")
        entries = job["configuration"].get("registries")
        image = job["template"]["containers"][0].get("image")
        _require(isinstance(entries, list) and len(entries) == 1
                 and entries[0].get("server") == plan["registryServer"]
                 and isinstance(image, str)
                 and re.fullmatch(re.escape(plan["registryServer"]) + "/notification-worker@sha256:[0-9a-f]{64}", image)
                 and cleanup._same(entries[0].get("identity"), pull)
                 and not entries[0].get("username") and not entries[0].get("passwordSecretRef"),
                 "Verify the active notification registry")
        env = {item["name"]: item.get("value") for item in job["template"]["containers"][0]["env"]}
        client = identities["notify" if monitor else "notify-send"].get("clientId")
        _require(client and env.get("AZURE_CLIENT_ID") == client
                 and (not deployed or env.get("NOTIFICATION_PROFILE") == plan["profile"]),
                 "Verify the active notification identity")
        if monitor:
            current_targets = json.loads(env["NOTIFICATION_TARGETS"])
            # 更新前は稼働中の資源スコープを確認し、公開ホストや SKU の切替を妨げない。
            if not deployed:
                for field in ("gatewayPublicHost", "portalPublicHost", "apimPremium"):
                    current_targets[field] = targets[field]
            _require(env.get("NOTIFICATION_WORKSPACE_ID") == targets["workspace"]
                     and env.get("NOTIFICATION_SUBSCRIPTION_ID") == cfg["subscriptionId"]
                     and env.get("NOTIFICATION_RESOURCE_GROUP") == cfg["resourceGroupNames"]["monitor"]
                     and env.get("NOTIFICATION_STEM") == plan["stem"]
                     and current_targets == targets, "Verify the active notification targets")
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


def _verify_live_outbox(ctx, container, existing, identities, iam):
    """既存の保存先と2つの専用割当を、実際の権限で照合する。"""
    cfg = ctx.config
    svc = cleanup._rg_id(cfg, "svc")
    account = container.split("/blobServices/")[0]
    kind = "Microsoft.Storage/storageAccounts"
    _require(len(identities) == 4 and existing and cleanup._same(existing.get("type"), kind + "/blobServices/containers")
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
    legacy = not existing["properties"].get("metadata")
    _require(definition and (legacy or definition["properties"]["permissions"][0].get("actions") == actions),
             "Confirm delivery control access")
    principals = [identities[key].get("principalId") for key in ("notify", "notify-send")]
    assignments = container + "/providers/Microsoft.Authorization/roleAssignments/"
    _require(all(principals) and not cleanup._same(*principals)
             and all(assignments + cleanup._arm_guid(container, value, role) in grants for value in principals),
             "Verify both outbox grants")


def _guard_existing(ctx, phase, assets, jobs=None, *, deployed=False):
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
        container = (cleanup._rg_id(cfg, "svc") + "/providers/Microsoft.Storage/storageAccounts/st"
                     + stem.replace("-", "") + "cert/blobServices/default/containers/notification-outbox")
        existing = cleanup._notification_read(ctx.transport, container, "storage")
        _require(existing is not None or not jobs and not deployed, "Check the outbox used by notification jobs")
        if existing is not None:
            _require(cleanup._same(existing.get("id"), container)
                     and existing["properties"].get("publicAccess") == "None"
                     and _valid_metadata(existing["properties"])
                     and not existing["properties"].get("hasImmutabilityPolicy")
                     and not existing["properties"].get("hasLegalHold"),
                     "Check the notification outbox before reusing it")
            _verify_live_outbox(ctx, container, existing, identities, iam)
            _verify_live_jobs(ctx, jobs or {}, identities, deployed=deployed)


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
    _, history = _deployment(ctx, key)
    _require(not history or history["provisioningState"] not in PENDING, "Deployment is pending")
    _guard_existing(ctx, stage, assets, jobs)
    health_routes = notification_alerts.guard_health_rules(ctx)
    prepared = notification_alerts.plan(ctx)
    counts = notification_alerts.summary(prepared)
    # 初回は健全性と標準経路の解除を確認するまでメール送信を止める。既に切替済みなら止めない。
    delivery = _delivery_gate(ctx, allow_legacy=True) if jobs else "unconfigured"
    hold = delivery != "live" or bool(counts["changes"] or health_routes)
    params["settings"] = {**params["settings"], "holdDelivery": hold}
    firewall = notification_network.plan(ctx, foundation, assets, initial=not jobs)
    modules = [(key, params, _template(RUNTIME, params), history)]
    if firewall:
        _, previous = _deployment(ctx, "acs")
        _require(not previous or previous["provisioningState"] not in PENDING, "Deployment is pending")
        modules.insert(0, ("acs", firewall, _template(FIREWALL, firewall), previous))
    deployed_at = _image_timestamp(history, foundation, jobs)
    try:
        image_action = notification_image.ensure(ctx, execute=args.execute, deployed_at=deployed_at)
    except (Exception, KeyboardInterrupt):
        raise _ImageImportError("Check the registry before retry") from None
    if args.execute:
        for suffix, inputs, template, verified in modules:
            if suffix == key:
                if jobs:
                    _check_executions(ctx, jobs)
                _require(notification_alerts.guard_health_rules(ctx) == health_routes,
                         "Recheck the existing health alert routes")
            _deploy(ctx, suffix, inputs, template, verified)
            if suffix == "acs":
                _require(notification_network.plan(ctx, foundation, assets, initial=not jobs) is None,
                         "Confirm the dedicated ACS rule before granting permissions")
        started = datetime.now(timezone.utc)
        jobs, current = notification_preflight.verify(ctx.config, ctx.transport)
        _require(assets == current, "Check the communication service after deployment")
        notification_preflight.deployed(stage, jobs, stem=foundation["stem"], digest=params["settings"]["imageDigest"])
        _guard_existing(ctx, stage, current, jobs, deployed=True)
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
    initial = OperationContext.for_deployment(args.config, runtime_root=args.runtime_root)
    with initial.locked():
        ctx = OperationContext.for_deployment(args.config, runtime_root=args.runtime_root, component="notification")
        _require((ctx.config_path, ctx.workspace, ctx.config) ==
                 (initial.config_path, initial.workspace, initial.config), "Deployment selection changed")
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
