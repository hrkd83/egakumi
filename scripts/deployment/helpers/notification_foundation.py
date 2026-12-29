"""通常配備で使用する通知先と監視スコープを現在の構築入力から決める。"""
from . import cleanup, fixed_nsg, log_privacy
from .current_foundation import _owned, base_state, public_gateway
from .monitoring_checkpoint import audit_storage
from .payload_audit import index_job_name
from .portal_gateway import gateway_id, NETWORK_API
from .registry_naming import registry_name
from .subnet_names import subnet_resource_id
from .tags import resource_tags


def _network_ids(config):
    """network.bicep の monitoredResourceIds と同じ範囲を監視する。"""
    stem = config["resourceStem"]
    root = cleanup._rg_id(config, "nw") + "/providers/Microsoft.Network/"
    groups = list(fixed_nsg._active_groups(config))
    if "acme" in config["network"]["subnetPrefixes"]:
        groups.append("acme")
    paths = [f"virtualNetworks/vnet-{stem}", f"azureFirewalls/afw-{stem}", f"firewallPolicies/afwp-{stem}"]
    paths.extend(f"routeTables/rt-{stem}-{key}" for key in groups if key != "pep")
    if config["management"]["accessMode"] == "bastion":
        groups.append("bastion")
    paths.extend(f"networkSecurityGroups/nsg-{stem}-{key}" for key in groups)
    return [root + path for path in paths]


def _payload_targets(config):
    if "relay" not in config["network"]["subnetPrefixes"]:
        return {}
    stem = config["resourceStem"]
    monitor, svc = (cleanup._rg_id(config, key) + "/providers/" for key in ("monitor", "svc"))
    return {
        "environmentId": svc + f"Microsoft.App/managedEnvironments/cae-{stem}-audit",
        "appName": f"ca-{stem}-audit",
        "indexEnvironmentId": monitor + f"Microsoft.App/managedEnvironments/cae-{stem}-audit-index",
        "indexJobName": index_job_name(stem),
        "eventHubNamespaceId": monitor + f"Microsoft.EventHub/namespaces/evhns-{stem}-audit",
    }


def monitoring_state(config):
    """アラートと配信状態の読取先を限定する。配備済みかどうかは ARM の応答で判断する。"""
    state = base_state(config)
    stem = config["resourceStem"]
    monitor, nw = (cleanup._rg_id(config, key) + "/providers/" for key in ("monitor", "nw"))
    monitoring = {"workspaceId": log_privacy.resource_ids(config)["workspace"],
                  "appInsightsId": monitor + "Microsoft.Insights/components/appi-" + stem}
    storage = audit_storage(config)
    storage["collectorKeys"] = ["collectPlatform", "collectDocumentIntelligence",
                                *(entry["key"] for entry in log_privacy.foundry_audit_collectors(config))]
    for key in storage["collectorKeys"]:
        storage[key]["blobServiceId"] = storage[key]["id"] + "/blobServices/default"
    ingress = {
        "resourceGroup": config["resourceGroupNames"]["monitor"], "resourceStem": stem,
        "monitoring": monitoring, "storage": storage, "apimId": state["serviceResourceIds"]["apim"],
        "firewallId": nw + "Microsoft.Network/azureFirewalls/afw-" + stem,
        "networkResourceIds": _network_ids(config),
        "resourceGroupIds": [cleanup._rg_id(config, key) for key in ("id", "nw", "monitor", "svc", "maint")],
        "enableLogAlerts": config["monitoring"]["enableLogAlerts"], "apimSkuName": config["services"]["apimSkuName"],
        "payloadAuditMonitoring": _payload_targets(config),
        "certificateMonitoring": {"jobName": f"caj-{stem}-tls"} if "acme" in config["network"]["subnetPrefixes"] else {},
    }
    state.update(storage=storage, monitoring=monitoring)
    state["outputs"].update(ingressMonitoringPlan=ingress)
    return state


def gateway_exists(config, transport):
    """初回は入口がない。再配備時は所有を確認し、既存の通知経路を保護する。"""
    return _owned(config, transport, gateway_id(config), NETWORK_API, "nw", optional=True) is not None


def _plan(config, state):
    stem, groups = config["resourceStem"], config["resourceGroupNames"]
    ingress = state["outputs"]["ingressMonitoringPlan"]
    monitor, storage = state["monitoring"], state["storage"]
    collectors = log_privacy.foundry_audit_collectors(config)
    svc = cleanup._rg_id(config, "svc") + "/providers/"
    environment = svc + "Microsoft.App/managedEnvironments/cae-" + stem
    registry = registry_name(stem)
    account = "st" + stem.replace("-", "") + "cert"
    cert = {"storageAccountName": account, "registryName": registry, "registryServer": registry + ".azurecr.io",
            "environmentId": environment + "-certificate"}
    targets = {
        "gateway": gateway_id(config), "gatewayPublicHost": config["gateway"]["publicHostName"],
        "portalPublicHost": config["portal"]["publicHostName"], "firewall": ingress["firewallId"],
        "apim": ingress["apimId"], "apimPremium": ingress["apimSkuName"] == "Premium",
        "appi": monitor["appInsightsId"], "workspace": monitor["workspaceId"],
        "auditPlatform": storage["collectPlatform"]["id"],
        "auditDocument": storage["collectDocumentIntelligence"]["id"],
        "auditFoundry": [storage[item["key"]]["id"] for item in collectors],
        "certificateEnvironment": cert["environmentId"], "certificateJobName": f"caj-{stem}-tls",
        "regions": list(dict.fromkeys([config["location"], config["documentIntelligenceLocation"],
                                       *(entry["location"] for entry in collectors)])),
        "resourceGroups": ingress["resourceGroupIds"],
    }
    if "inspection" in config["network"]["subnetPrefixes"]:
        jobs = []
        for kind in ("scheduler", "issuer", "applier"):
            name = f"caj-{stem}-ca-{kind}"
            jobs.append(name if len(name) <= 31 else f"caj-{stem}-{kind}")
        targets.update(firewallEnvironment=environment + "-firewall-ca", firewallJobs=jobs)
    payload = ingress["payloadAuditMonitoring"]
    if payload:
        targets.update(payloadEnvironment=payload["environmentId"], payloadAppName=payload["appName"],
                       payloadIndexEnvironment=payload["indexEnvironmentId"], payloadIndexJobName=payload["indexJobName"],
                       payloadEventHub=payload["eventHubNamespaceId"])
    state["outputs"]["certificateBootstrap"] = {
        **cert, "jobName": targets["certificateJobName"], "registryId": svc + "Microsoft.ContainerRegistry/registries/" + registry,
        "storageAccountId": svc + "Microsoft.Storage/storageAccounts/" + account,
    }
    return {
        **cert, "stem": stem, "location": config["location"], "profile": config.get("capacityProfile") or "dev",
        "tags": resource_tags(config, "monitor"), "serviceGroupName": groups["svc"], "networkGroupName": groups["nw"],
        "senderSubnetId": subnet_resource_id(config, "mail"), "mailPrefix": config["network"]["subnetPrefixes"]["mail"],
        "firewallPolicyName": "afwp-" + stem, "targets": targets,
    }


def current_notification(config, transport):
    """配備履歴を使わずに、通知ジョブが参照する既存の基盤を確認する。"""
    if config["monitoring"]["notificationSettings"]["phase"] != "live":
        # ドメインのリンクでは監視基盤・ジョブを変更しない。ACS と DNS はリンク直前に確認する。
        return base_state(config)
    state = monitoring_state(config)
    plan = _plan(config, state)
    targets = plan["targets"]
    cert = state["outputs"]["certificateBootstrap"]
    gateway = public_gateway(config, transport)
    _owned(config, transport, targets["firewall"], cleanup.API["network"], "nw")
    _owned(config, transport, targets["apim"], cleanup.API["apim"], "svc")
    _owned(config, transport, targets["workspace"], log_privacy.WORKSPACE_API, "monitor")
    _owned(config, transport, targets["certificateEnvironment"], cleanup.API["containerApps"], "svc")
    _owned(config, transport, cert["storageAccountId"], cleanup.API["storage"], "svc")
    regions = {"collectPlatform": config["location"], "collectDocumentIntelligence": config["documentIntelligenceLocation"],
               **{item["key"]: item["location"] for item in log_privacy.foundry_audit_collectors(config)}}
    for key, region in regions.items():
        _owned(config, transport, state["storage"][key]["id"], cleanup.API["storage"], "monitor", location=region)
    state["outputs"].update(notificationPlan=plan, gateway={"id": gateway["id"]})
    return state
