"""Azure Portal destinations from deployment configuration. No URLs from the queue."""
import json
import re


PORTAL = "https://portal.azure.com/"
RESOURCE = (r"/subscriptions/[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
            r"/resourceGroups/[\w.-]+/providers/Microsoft\.[a-z]+/[a-z]+/[\w.-]+")
NAME = r"[a-z0-9][a-z0-9-]{0,62}"
ARM_IDS = {"gateway", "firewall", "apim", "appi", "workspace", "auditPlatform", "auditDocument",
           "certificateEnvironment", "firewallEnvironment", "payloadEventHub", "monitorJob", "senderJob", "watchJob"}
NAMES = {"certificateJobName", "payloadAppName", "payloadIndexJobName"}
OPTIONAL = {"firewallEnvironment", "payloadEventHub", "payloadAppName", "payloadIndexJobName"}


def resources(raw):
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != ARM_IDS | NAMES | {"auditFoundry", "firewallJobs"}
            or not isinstance(data["auditFoundry"], list) or not isinstance(data["firewallJobs"], list)):
        raise ValueError("Unexpected portal targets")
    for keys, array, pattern in ((ARM_IDS, "auditFoundry", RESOURCE), (NAMES, "firewallJobs", NAME)):
        values = [data[k] for k in keys if k not in OPTIONAL or data[k] != ""]
        if any(not isinstance(v, str) or not re.fullmatch(pattern, v, re.I | re.ASCII)
               for v in values + data[array]):
            raise ValueError("Invalid portal target")
    return data


def links(targets, message):
    """Select links only after delivery.render has validated the notification."""
    def resource(label, identifier):
        return label, PORTAL + "#resource" + identifier + "/overview"

    def app(label, name, app_type="jobs", *, group_source="certificateEnvironment"):
        group = targets[group_source].rsplit("/", 4)[0]
        return resource(label, f"{group}/providers/Microsoft.App/{app_type}/{name}")

    kind = message["kind"]
    workspace = resource("Log Analytics", targets["workspace"])
    if kind.startswith("health."):
        key, title = {"health.monitor": ("monitorJob", "監視判定ジョブ"), "health.send": ("senderJob", "メール送信ジョブ"),
                      "health.watch": ("watchJob", "死活確認ジョブ")}[kind]
        return [resource(title, targets[key])]
    if kind == "daily" or kind.startswith("certificate."):
        if kind == "daily" and message["fields"] is None:
            return [resource("監視判定ジョブ", targets["monitorJob"]), workspace]
        if kind == "certificate.ca-job" and targets["firewallJobs"]:
            roles = ("確認", "発行", "適用")
            return [app(f"Firewall CA の{role}ジョブ", job) for role, job in zip(roles, targets["firewallJobs"])]
        destinations = []
        if kind == "daily" or "tls" in kind:
            destinations.append(app("公開 TLS の確認ジョブ", targets["certificateJobName"]))
        if targets["firewallJobs"] and (kind == "daily" or "tls" not in kind):
            destinations.append(app("Firewall CA の確認ジョブ", targets["firewallJobs"][0]))
        return destinations or [workspace]
    family, code = kind.split(".")
    if family == "activity":
        if code.startswith(("service-", "action-")) or code == "maintenance":
            return [("Service Health", PORTAL + "#view/Microsoft_Azure_Health/AzureHealthBrowseBlade")]
        if code.startswith("ingestion"):
            return [resource("Application Insights", targets["appi"])]
        if code == "law-export-failed":
            return [workspace]
        if not code.startswith(("gateway-", "firewall-", "apim-", "payload-")):
            return [("アクティビティ ログ", PORTAL + "#view/Microsoft_Azure_Monitoring/AzureMonitoringBrowseBlade/~/activityLog")]
    if code.startswith("gateway-"):
        return [resource("Application Gateway", targets["gateway"])]
    if code.startswith("firewall"):
        return [resource("Azure Firewall", targets["firewall"])]
    if code.startswith(("api-", "apim-")) or code == "capacity":
        return [resource("API Management", targets["apim"])]
    if code == "blob":
        accounts = [targets["auditPlatform"], targets["auditDocument"], *targets["auditFoundry"]]
        index = message["fields"][0]
        if type(index) is int and 0 <= index < len(accounts):
            return [resource("監査ストレージ", accounts[index])]
    if code in ("payload-capture-failed", "capture-progress") and targets["payloadEventHub"]:
        return [resource("Event Hubs", targets["payloadEventHub"])]
    if code == "index" and targets["payloadIndexJobName"]:
        return [app("監査索引ジョブ", targets["payloadIndexJobName"], group_source="workspace")]
    if (code.startswith("loss") or code == "audit-gap") and targets["payloadAppName"]:
        return [app("監査中継アプリ", targets["payloadAppName"], "containerApps")]
    return [workspace]
