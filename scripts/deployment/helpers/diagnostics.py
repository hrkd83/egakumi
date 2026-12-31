"""同名の基盤診断設定を、既存の転送先・分類を失わずに配備する純粋な準備処理。"""
from __future__ import annotations

import copy
import re

from .apim_naming import apim_name
from .registry_naming import registry_name
from .foundry_accounts import DOCUMENT_ACCOUNT_KEY, FOUNDRY_ACCOUNT_SUFFIXES, ai_account_location, ai_account_name
from .log_privacy import PRIVACY, audit_storage_account_name, foundry_audit_collector, foundry_audit_collectors
from .key_vault_naming import (apim_vault_name, application_vault_name, intermediate_ca_vault_name,
                               public_tls_vault_name, root_ca_vault_name)


API = "2021-05-01-preview"
FIREWALL_TRANSFORMED_URL_CATEGORIES = frozenset(category.casefold() for category in PRIVACY["firewallUrlTables"])
FIREWALL_URL_CATEGORIES = FIREWALL_TRANSFORMED_URL_CATEGORIES | {
    "azfwapplicationruleaggregation", "azurefirewallapplicationrule", "alllogs",
}
WRITABLE = {"workspaceId", "storageAccountId", "eventHubAuthorizationRuleId", "eventHubName",
            "serviceBusRuleId", "marketplacePartnerId", "logAnalyticsDestinationType", "logs", "metrics"}
SINKS = {"workspaceId", "storageAccountId", "eventHubAuthorizationRuleId", "serviceBusRuleId", "marketplacePartnerId"}
APIM_HTTP_LOGS = ("GatewayLogs", "GatewayLlmLogs")
NSG_LOGS = ("NetworkSecurityGroupEvent", "NetworkSecurityGroupRuleCounter")
BLOB_LOGS = ("StorageRead", "StorageWrite", "StorageDelete")
MANAGEMENT_PATCH_LOGS = ("SoftwareUpdateProfile", "SoftwareUpdates")


class DiagnosticPreservationError(ValueError):
    """読めない設定や曖昧な転送拡大を、新規・空設定へ置き換えずに停止する。"""


def _need(value, code):
    if not value:
        raise DiagnosticPreservationError("Infrastructure diagnostic preservation: " + code)


def _missing(response):
    """RP未登録や不明な404を、確認できた親・設定の不在と混同しない。"""
    _need(isinstance(response, dict) and response.get("statusCode") == 404, "missing-status")
    body = response.get("body")
    error = body.get("error", body) if isinstance(body, dict) else None
    _need(isinstance(error, dict) and error.get("code") in {"ResourceNotFound", "ResourceGroupNotFound", "ParentResourceNotFound", "NotFound"}, "unconfirmed-404")
    return True


def _same(actual, expected):
    return isinstance(actual, str) and isinstance(expected, str) and actual.casefold() == expected.casefold()


def _resource_exists(transport, identifier, provider, version, region, expected_tags):
    response = transport.request("GET", identifier + "?api-version=" + version)
    _need(isinstance(response, dict) and response.get("statusCode") in (200, 404), "owner-unreadable")
    if response["statusCode"] == 404:
        _missing(response)
        return False
    body = response.get("body")
    _need(isinstance(body, dict) and _same(body.get("id"), identifier) and _same(body.get("type"), provider)
          and isinstance(body.get("tags"), dict) and all(body["tags"].get(key) == value for key, value in expected_tags.items())
          and _same(str(body.get("location", "")).replace(" ", ""), str(region).replace(" ", "")), "owner-mismatch")
    return True


def _read_setting(transport, identifier, *, preserve_destination_type=False):
    response = transport.request("GET", identifier + "?api-version=" + API)
    _need(isinstance(response, dict) and response.get("statusCode") in (200, 404), "setting-unreadable")
    if response["statusCode"] == 404:
        _missing(response)
        return None
    body = response.get("body")
    _need(isinstance(body, dict) and _same(body.get("id"), identifier)
          and _same(body.get("type"), "Microsoft.Insights/diagnosticSettings")
          and _same(body.get("name"), identifier.rsplit("/", 1)[-1]), "setting-identity")
    properties = normalized_properties(body.get("properties"))
    if preserve_destination_type and body["properties"].get("logAnalyticsDestinationType") is not None:
        properties["logAnalyticsDestinationType"] = body["properties"]["logAnalyticsDestinationType"]
    return properties


def _entries(value, kind):
    """APIのnull既定値を分類し、分類の重複・不正型を黙って捨てない。"""
    if value is None:
        return {}
    _need(isinstance(value, list) and len(value) <= 256, "category-list")
    result = {}
    for item in value:
        _need(isinstance(item, dict) and set(item) <= {"category", "categoryGroup", "enabled", "retentionPolicy", "timeGrain"}, "category-shape")
        _need(type(item.get("enabled")) is bool, "category-enabled")
        selectors = [key for key in ("category", "categoryGroup") if item.get(key) is not None]
        _need(len(selectors) == 1 and (kind == "logs" or selectors == ["category"]), "category-selector")
        selector = selectors[0]
        _need(isinstance(item[selector], str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", item[selector]), "category-name")
        _need(kind == "metrics" or item.get("timeGrain") is None, "log-timegrain")
        if item.get("timeGrain") is not None:
            _need(isinstance(item["timeGrain"], str) and re.fullmatch(r"P[0-9A-Z.]{1,60}", item["timeGrain"]), "metric-timegrain")
        retention = item.get("retentionPolicy")
        if retention is not None:
            _need(isinstance(retention, dict) and set(retention) == {"enabled", "days"}
                  and type(retention["enabled"]) is bool and type(retention["days"]) is int
                  and 0 <= retention["days"] <= 2**31 - 1, "category-retention")
        key = (selector, item[selector].casefold())
        _need(key not in result, "duplicate-category")
        result[key] = copy.deepcopy(item)
    if kind == "logs" and any(key[0] == "categoryGroup" for key in result):
        _need(len(result) == 1, "mixed-log-category-group")
        _need(next(iter(result)) == ("categoryGroup", "alllogs"), "unknown-category-group")
    return result


def normalized_properties(value):
    """書込契約の全項目を保持し、読取専用情報とnull既定値だけを比較用に整理する。"""
    _need(isinstance(value, dict) and not set(value) - WRITABLE - {"provisioningState"}, "properties-shape")
    result = {key: copy.deepcopy(item) for key, item in value.items() if key in WRITABLE and item is not None}
    for name in SINKS:
        if name in result:
            _need(isinstance(result[name], str) and re.fullmatch(r"/subscriptions/[A-Za-z0-9-]+/(?:resourceGroups/[A-Za-z0-9_.()-]+/)?providers/[A-Za-z0-9./_()-]+", result[name], re.I), "sink-resource-id")
    if "eventHubName" in result:
        _need(isinstance(result["eventHubName"], str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,260}", result["eventHubName"])
              and "eventHubAuthorizationRuleId" in result, "eventhub-pair")
    if "logAnalyticsDestinationType" in result:
        _need(result["logAnalyticsDestinationType"] in ("Dedicated", "AzureDiagnostics")
              and "workspaceId" in result, "workspace-mode")
        # ARM は既定の AzureDiagnostics を明示して返す。null/省略と同じ sink として比較する。
        if result["logAnalyticsDestinationType"] == "AzureDiagnostics":
            result.pop("logAnalyticsDestinationType")
    for kind in ("logs", "metrics"):
        if kind in result:
            entries = _entries(result[kind], kind)
            result[kind] = list(entries.values())
    return result


def _pairs(properties):
    """有効分類と送信先の組を比較し、個別fieldのunionによる新しい転送を検出する。"""
    sinks = []
    for key in SINKS:
        if properties.get(key):
            suffix = (properties.get("logAnalyticsDestinationType"),) if key == "workspaceId" else (properties.get("eventHubName"),) if key == "eventHubAuthorizationRuleId" else ()
            sinks.append((key, properties[key].casefold(), *suffix))
    result = set()
    for kind in ("logs", "metrics"):
        for key, entry in _entries(properties.get(kind), kind).items():
            if entry["enabled"]:
                name = "*" if key == ("categoryGroup", "alllogs") else key[1]
                result.update((kind, name, sink) for sink in sinks)
    return result


def _firewall_url_categories(properties):
    return {name for (_, name), entry in _entries(properties.get("logs"), "logs").items()
            if entry["enabled"] and name in FIREWALL_URL_CATEGORIES}


def _enabled_logs(properties):
    return {name for (_, name), entry in _entries(properties.get("logs"), "logs").items() if entry["enabled"]}


def merge_properties(existing, desired):
    """明示した基盤設定を優先し、既存追加分だけを転送範囲を広げず保持する。"""
    before, canonical = normalized_properties({} if existing is None else existing), normalized_properties(desired)
    result = {**copy.deepcopy(before), **copy.deepcopy(canonical)}
    for kind in ("logs", "metrics"):
        old, required = _entries(before.get(kind), kind), _entries(canonical.get(kind), kind)
        groups = [entry for key, entry in old.items() if key[0] == "categoryGroup"]
        if groups and required:
            _need(groups[0]["enabled"] and not any(key[0] == "categoryGroup" for key in required), "disabled-or-conflicting-group")
            result[kind] = list(old.values())
        elif old or required:
            merged = copy.deepcopy(old)
            for key, item in required.items():
                merged[key] = {**merged.get(key, {}), **copy.deepcopy(item)}
            result[kind] = list(merged.values())
        elif kind in before or kind in canonical:
            result[kind] = []
    old_pairs, desired_pairs, final_pairs = _pairs(before), _pairs(canonical), _pairs(result)
    allowed = old_pairs | desired_pairs
    _need(all(pair in allowed or (pair[0] == "logs" and (pair[0], "*", pair[2]) in allowed)
              for pair in final_pairs), "routing-cross-product")
    return result


def canonical_settings(config, phase, preserve_collection=False):
    """基盤の診断分類・送信先・スコープを配備段階ごとに定義する。"""
    _need(phase in ("monitoring", "core", "firewall-ca"), "phase")
    subscription, stem = config["subscriptionId"], config["resourceStem"]
    groups, location = config["resourceGroupNames"], config["location"]
    base = f"/subscriptions/{subscription}"
    resource = lambda group, provider, name: f"{base}/resourceGroups/{groups[group]}/providers/{provider}/{name}"
    workspace = resource("monitor", "Microsoft.OperationalInsights/workspaces", "log-" + stem)
    settings = {}

    def add(key, parent, provider, version, name, *, logs=None, metrics=None, storage=None, dedicated=False, owner=None, owner_type=None, owner_version=None, region=location):
        props = {"workspaceId": workspace}
        if logs is not None:
            props["logs"] = [{"category": item, "enabled": True} for item in logs]
        if metrics is not None:
            props["metrics"] = [{"category": item, "enabled": True} for item in metrics]
        if storage:
            props["storageAccountId"] = storage
        if dedicated:
            props["logAnalyticsDestinationType"] = "Dedicated"
        settings[key] = {"id": parent + "/providers/Microsoft.Insights/diagnosticSettings/" + name,
                         "parentId": parent, "parentType": provider, "parentApi": version,
                         "ownerId": owner or parent, "ownerType": owner_type or provider,
                         "ownerApi": owner_version or version, "location": region,
                         "properties": props}

    if phase == "firewall-ca":
        nsg_type = "Microsoft.Network/networkSecurityGroups"
        vault_type = "Microsoft.KeyVault/vaults"
        add("nsg-inspection", resource("nw", nsg_type, f"nsg-{stem}-inspection"),
            nsg_type, "2025-01-01", "core-audit", logs=NSG_LOGS)
        for key, name in (("root-ca-vault-logs", root_ca_vault_name(stem)),
                          ("intermediate-ca-vault-logs", intermediate_ca_vault_name(stem))):
            add(key, resource("svc", vault_type, name), vault_type, "2023-07-01", "core-audit", logs=["AuditEvent"])
        return settings

    document_region = ai_account_location(config, DOCUMENT_ACCOUNT_KEY)
    archive_regions = {"collectPlatform": location, "collectDocumentIntelligence": document_region}
    archive_regions.update({collector["key"]: collector["location"] for collector in foundry_audit_collectors(config)})
    archives = {collector: resource("monitor", "Microsoft.Storage/storageAccounts",
                                    audit_storage_account_name(stem, collector, document_region=document_region))
                for collector in archive_regions}
    platform_storage = archives["collectPlatform"]
    for collector, region in archive_regions.items():
        account = archives[collector]
        add("blob-" + collector, account + "/blobServices/default", "Microsoft.Storage/storageAccounts/blobServices", "2023-05-01",
            f"diag-{stem}-{collector}-blob", logs=BLOB_LOGS, dedicated=True,
            owner=account, owner_type="Microsoft.Storage/storageAccounts", region=region)
    add("law", workspace, "Microsoft.OperationalInsights/workspaces", "2023-09-01", f"diag-{stem}-law",
        logs=["Audit"], dedicated=True)
    if phase == "monitoring":
        return settings
    firewall = resource("nw", "Microsoft.Network/azureFirewalls", "afw-" + stem)
    firewall_logs = ["AZFWNetworkRule"]
    if config["network"].get("firewall", {}).get("sku", "Premium") == "Premium":
        firewall_logs.append("AZFWIdpsSignature")
    add("fw-logs", firewall, "Microsoft.Network/azureFirewalls", "2025-01-01", f"diag-{stem}-fw", logs=firewall_logs, storage=platform_storage, dedicated=True)
    # 既存の所有済み設定をマージする場合も、この2分類の直接転送を停止します。
    settings["fw-logs"]["properties"]["logs"].extend(
        {"category": category, "enabled": False} for category in PRIVACY["firewallUrlTables"]
    )
    add("fw-url-logs", firewall, "Microsoft.Network/azureFirewalls", "2025-01-01", f"diag-{stem}-fw-url-logs",
        logs=PRIVACY["firewallUrlTables"], dedicated=True)
    add("fw-dns-logs", firewall, "Microsoft.Network/azureFirewalls", "2025-01-01", f"diag-{stem}-fw-dns-logs",
        logs=["AZFWDnsQuery", "AZFWFqdnResolveFailure"], dedicated=True)
    add("fw-metrics", firewall, "Microsoft.Network/azureFirewalls", "2025-01-01", f"diag-{stem}-fw-metrics", metrics=["AllMetrics"])
    payload_audit = "relay" in config["network"].get("subnetPrefixes", {})
    nsg_suffixes = ("agw", "apim", "pep", "management", "build", "portal", "broker", "acme")
    if "pii" in config["network"].get("subnetPrefixes", {}):
        nsg_suffixes += ("pii",)
        add("pii-aca", resource("svc", "Microsoft.App/managedEnvironments", "cae-" + stem + "-pii"),
            "Microsoft.App/managedEnvironments", "2025-07-01", "pii-logs",
            logs=["ContainerAppConsoleLogs", "ContainerAppSystemLogs"])
    public_ips = {"afw": f"pip-afw-{stem}", "agw": f"pip-agw-{stem}",
                  "apim": f"pip-{apim_name(config)}-management", "firewall-ca": f"pip-{stem}-firewall-ca-egress"}
    if config.get("management", {}).get("accessMode") == "bastion":
        public_ips["bastion"] = f"pip-{stem}-bastion"
        add("bastion-logs", resource("nw", "Microsoft.Network/bastionHosts", "bas-" + stem),
            "Microsoft.Network/bastionHosts", "2025-01-01", f"diag-{stem}-bastion",
            logs=["BastionAuditLogs"], dedicated=True)
        add("nsg-bastion", resource("nw", "Microsoft.Network/networkSecurityGroups", "nsg-" + stem + "-bastion"),
            "Microsoft.Network/networkSecurityGroups", "2025-01-01", f"diag-{stem}-bastion-nsg",
            logs=NSG_LOGS, storage=platform_storage)
    for purpose, name in public_ips.items():
        add(f"pip-{purpose}", resource("nw", "Microsoft.Network/publicIPAddresses", name),
            "Microsoft.Network/publicIPAddresses", "2025-01-01", f"diag-{stem}-pip-{purpose}", metrics=["AllMetrics"])
    for suffix in (*nsg_suffixes, *(("relay", "index") if payload_audit else ())):
        nsg = resource("nw", "Microsoft.Network/networkSecurityGroups", f"nsg-{stem}-{suffix}")
        add(f"nsg-{suffix}", nsg, "Microsoft.Network/networkSecurityGroups", "2025-01-01", "core-audit",
            logs=NSG_LOGS, storage=platform_storage)
    vaults = {"vault": application_vault_name(stem), "apim-vault": apim_vault_name(stem),
              "certificate-vault": public_tls_vault_name(stem)}
    for key, name in vaults.items():
        vault = resource("svc", "Microsoft.KeyVault/vaults", name)
        add(f"{key}-logs", vault, "Microsoft.KeyVault/vaults", "2023-07-01", "core-audit",
            logs=["AuditEvent"], storage=platform_storage)
        if key != "certificate-vault":
            add(f"{key}-metrics", vault, "Microsoft.KeyVault/vaults", "2023-07-01", "core-metrics", metrics=["AllMetrics"])
    for key, group, suffix in (("certificate", "svc", "cert"), ("maintenance", "maint", "ops")):
        account = resource(group, "Microsoft.Storage/storageAccounts", "st" + stem.replace("-", "") + suffix)
        add(f"{key}-blob-logs", account + "/blobServices/default", "Microsoft.Storage/storageAccounts/blobServices",
            "2025-01-01", "core-audit", logs=BLOB_LOGS, storage=platform_storage, dedicated=True, owner=account,
            owner_type="Microsoft.Storage/storageAccounts")
    registry = resource("svc", "Microsoft.ContainerRegistry/registries", registry_name(stem))
    add("acr-logs", registry, "Microsoft.ContainerRegistry/registries", "2025-11-01", "core-audit",
        logs=["ContainerRegistryLoginEvents", "ContainerRegistryRepositoryEvents"], storage=platform_storage, dedicated=True)
    sql = resource("svc", "Microsoft.Sql/servers", "sql-" + stem)
    add("sql-logs", sql + "/databases/master", "Microsoft.Sql/servers/databases", "2023-08-01", "core-audit",
        logs=["SQLSecurityAuditEvents"], storage=platform_storage, owner=sql, owner_type="Microsoft.Sql/servers")
    foundry_type = "Microsoft.CognitiveServices/accounts"
    for key, suffix in FOUNDRY_ACCOUNT_SUFFIXES.items():
        foundry_region = ai_account_location(config, key)
        foundry_storage = archives[foundry_audit_collector(config, key)]
        account = resource("svc", foundry_type, ai_account_name(stem, key))
        diagnostic_key = "foundry" + suffix
        add(f"{diagnostic_key}-logs", account, foundry_type, "2025-06-01", "core-audit",
            logs=["Audit", "RequestResponse"], storage=foundry_storage, region=foundry_region)
        add(f"{diagnostic_key}-usage", account, foundry_type, "2025-06-01", "core-usage",
            logs=["AzureOpenAIRequestUsage"], storage=foundry_storage, region=foundry_region)
        add(f"{diagnostic_key}-project-logs", f"{account}/projects/proj-{stem}{suffix}", f"{foundry_type}/projects",
            "2025-06-01", "core-audit", logs=["Audit"], storage=foundry_storage, owner=account,
            owner_type=foundry_type, region=foundry_region)
    document_storage = archives["collectDocumentIntelligence"]
    document = resource("svc", foundry_type, ai_account_name(stem, DOCUMENT_ACCOUNT_KEY))
    add("document-audit", document, foundry_type, "2025-06-01", "core-audit",
         logs=["Audit"], storage=document_storage, region=document_region)
    add("document-metrics", document, foundry_type, "2025-06-01", "core-metrics",
         metrics=["AllMetrics"], region=document_region)
    apim = resource("svc", "Microsoft.ApiManagement/service", apim_name(config))
    add("apim-logs", apim, "Microsoft.ApiManagement/service", "2024-05-01", "core-gateway-logs",
        logs=APIM_HTTP_LOGS, dedicated=True)
    if any(api.get("apiType", "http") == "websocket" for api in config.get("infrastructureApiDefinitions", config["apiDefinitions"])):
        add("apim-websocket", apim, "Microsoft.ApiManagement/service", "2024-05-01", "core-audit",
            logs=["WebSocketConnectionLogs"], storage=platform_storage, dedicated=True)
        settings["apim-websocket"]["properties"]["logs"].extend({"category": category, "enabled": False} for category in APIM_HTTP_LOGS)
    add("apim-metrics", apim, "Microsoft.ApiManagement/service", "2024-05-01", "core-metrics", metrics=["AllMetrics"])
    gateway = resource("nw", "Microsoft.Network/applicationGateways", "agw-" + stem)
    waf = config["gateway"]["skuName"] == "WAF_v2"
    add("agw-logs", gateway, "Microsoft.Network/applicationGateways", "2025-01-01", f"diag-{stem}-agw",
        logs=["ApplicationGatewayFirewallLog" if waf else "ApplicationGatewayAccessLog"], dedicated=True)
    if waf:
        add("agw-access", gateway, "Microsoft.Network/applicationGateways", "2025-01-01", f"diag-{stem}-agw-access", logs=["ApplicationGatewayAccessLog"], dedicated=True)
    add("agw-metrics", gateway, "Microsoft.Network/applicationGateways", "2025-01-01", f"diag-{stem}-agw-metrics", metrics=["AllMetrics"])
    add("portal", resource("svc", "Microsoft.App/managedEnvironments", "cae-" + stem), "Microsoft.App/managedEnvironments", "2025-01-01", "portal-logs", logs=["ContainerAppConsoleLogs", "ContainerAppSystemLogs"])
    add("broker", resource("svc", "Microsoft.App/managedEnvironments", "cae-" + stem + "-broker"),
        "Microsoft.App/managedEnvironments", "2025-07-01", "broker-logs", logs=["ContainerAppConsoleLogs", "ContainerAppSystemLogs"])
    add("certificate-logs", resource("svc", "Microsoft.App/managedEnvironments", "cae-" + stem + "-certificate"),
        "Microsoft.App/managedEnvironments", "2025-01-01", "certificate-jobs", logs=["ContainerAppConsoleLogs", "ContainerAppSystemLogs"])
    if payload_audit:
        add("audit-aca", resource("svc", "Microsoft.App/managedEnvironments", "cae-" + stem + "-audit"),
            "Microsoft.App/managedEnvironments", "2025-07-01", "gateway-audit",
            logs=["ContainerAppConsoleLogs", "ContainerAppSystemLogs"])
        add("audit-index-aca", resource("monitor", "Microsoft.App/managedEnvironments", "cae-" + stem + "-audit-index"),
            "Microsoft.App/managedEnvironments", "2025-07-01", "gateway-audit",
            logs=["ContainerAppConsoleLogs", "ContainerAppSystemLogs"])
        event_categories = ["ArchiveLogs", "OperationalLogs", "DiagnosticErrorLogs", "EventHubVNetConnectionEvent"]
        if config.get("capacityProfile") in ("prod", "stg"):
            event_categories.append("RuntimeAuditLogs")
        add("audit-event-hubs", resource("monitor", "Microsoft.EventHub/namespaces", "evhns-" + stem + "-audit"),
            "Microsoft.EventHub/namespaces", "2024-01-01", "gateway-audit",
            logs=event_categories, metrics=["AllMetrics"], dedicated=True)
    add("activity", base, "Microsoft.Resources/subscriptions", "2022-12-01", f"diag-{stem}-activity", logs=["Administrative", "ServiceHealth", "ResourceHealth", "Alert", "Autoscale", "Security", "Recommendation", "Policy"], storage=platform_storage)
    return settings


def ensure_firewall_ca_logs(config, transport):
    """初回 CA 発行前に、専用 NSG と Vault の環境内監査を有効化する。"""
    expected_tags = {"azd-product": config["productName"], "azd-env-name": config["environmentName"]}
    settings = canonical_settings(config, "firewall-ca")
    workspace = canonical_settings(config, "monitoring")["law"]
    _need(_resource_exists(transport, workspace["ownerId"], workspace["ownerType"], workspace["ownerApi"],
                           workspace["location"], expected_tags), "firewall-ca-workspace-missing")

    missing = []
    for item in settings.values():
        _need(_resource_exists(transport, item["ownerId"], item["ownerType"], item["ownerApi"],
                               item["location"], expected_tags), "firewall-ca-parent-missing")
        current = _read_setting(transport, item["id"])
        if current is None:
            missing.append(item)
            continue
        _need(not (current.keys() & (SINKS - {"workspaceId"}))
              and _pairs(current) == _pairs(item["properties"]), "firewall-ca-setting-conflict")

    for item in missing:
        path = item["id"] + "?api-version=" + API
        response = transport.request("PUT", path, body={"properties": item["properties"]})
        _need(response.get("statusCode") in (200, 201), "firewall-ca-setting-write")
        actual = _read_setting(transport, item["id"])
        _need(actual is not None and not (actual.keys() & (SINKS - {"workspaceId"}))
              and _pairs(actual) == _pairs(item["properties"]), "firewall-ca-setting-readback")


def ensure_management_patch_logs(config, outputs, transport):
    """作成済み管理VMが公開するパッチ分類だけを専用の診断設定で収集する。"""
    management = config.get("management", {})
    if "AutomaticByPlatform" not in (management.get("patchAssessmentMode"), management.get("patchMode")):
        return
    vm = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['maint']}"
          f"/providers/Microsoft.Compute/virtualMachines/vm-{config['resourceStem']}-management")
    _need(_same(outputs.get("managementVm", {}).get("id"), vm), "management-vm-identity")
    scope = vm + "/providers/Microsoft.Insights/"
    categories = transport.request("GET", scope + "diagnosticSettingsCategories?api-version=" + API)
    body = categories.get("body")
    _need(categories.get("statusCode") == 200 and isinstance(body, dict)
          and isinstance(body.get("value"), list) and not body.get("nextLink"), "management-patch-categories")
    available = set()
    for item in body["value"]:
        _need(isinstance(item, dict) and isinstance(item.get("name"), str)
              and isinstance(item.get("properties"), dict), "management-patch-category")
        if item["properties"].get("categoryType") == "Logs":
            available.add(item["name"].casefold())
    logs = [{"category": name, "enabled": True} for name in MANAGEMENT_PATCH_LOGS if name.casefold() in available]
    if not logs:
        print("管理 VM: パッチの診断カテゴリはこの VM で提供されていません。", flush=True)
        return

    identifier = scope + "diagnosticSettings/core-patch-logs"
    path = identifier + "?api-version=" + API
    current = transport.request("GET", path)
    if current.get("statusCode") == 404:
        _missing(current)
        previous = {}
    else:
        _need(current.get("statusCode") == 200, "management-patch-setting-unreadable")
        body = current.get("body")
        _need(isinstance(body, dict) and _same(body.get("id"), identifier), "management-patch-setting-identity")
        previous = normalized_properties(body.get("properties"))
    workspace = canonical_settings(config, "monitoring")["law"]["parentId"]
    _need(not previous.get("workspaceId") or _same(previous["workspaceId"], workspace), "management-patch-workspace")
    desired = merge_properties(previous, {"workspaceId": workspace, "logs": logs})
    if desired != previous:
        response = transport.request("PUT", path, body={"properties": desired})
        _need(response.get("statusCode") in (200, 201), "management-patch-setting-write")
        actual = transport.request("GET", path)
        body = actual.get("body")
        _need(actual.get("statusCode") == 200 and isinstance(body, dict) and _same(body.get("id"), identifier)
              and _pairs(normalized_properties(body.get("properties"))) == _pairs(desired), "management-patch-setting-readback")
    print("管理 VM: 対応するパッチの診断カテゴリを確認しました。", flush=True)


def prepare_settings(config, transport, phase, preserve_collection=False):
    """最初の監視PUTより前に資材が管理する診断設定を照合し、その段階に必要なpropertiesを返す。"""
    all_settings = canonical_settings(config, "core", True)
    requested = canonical_settings(config, phase, preserve_collection)
    expected_tags = {"azd-product": config["productName"], "azd-env-name": config["environmentName"]}
    owners, observed = {}, {}
    archive = all_settings["blob-collectPlatform"]["ownerId"]
    archive_settings = {key for key in all_settings if key.startswith("blob-")}
    archives = {all_settings[key]["ownerId"].casefold() for key in archive_settings}
    private_logs = {
        "agw-logs": {"applicationgatewayaccesslog", "applicationgatewayfirewalllog"},
        "agw-access": {"applicationgatewayaccesslog", "applicationgatewayfirewalllog"},
        "apim-logs": {category.casefold() for category in APIM_HTTP_LOGS},
        "law": {"audit"},
    }

    def owner(identifier, provider, version, region):
        key = identifier.casefold()
        if key not in owners:
            owners[key] = _resource_exists(transport, identifier, provider, version, region, expected_tags)
        return owners[key]

    for key, item in all_settings.items():
        if key != "activity":
            exists = owner(item["ownerId"], item["ownerType"], item["ownerApi"], item["location"])
        else:
            exists = True  # Subscription identity is fixed by the authenticated transport; its setting needs a Core-owned LAW below.
        if exists and item["ownerId"] != item["parentId"]:
            parent = transport.request("GET", item["parentId"] + "?api-version=" + item["parentApi"])
            _need(isinstance(parent, dict) and parent.get("statusCode") in (200, 404), "parent-unreadable")
            if parent["statusCode"] == 404:
                _missing(parent)
            exists = parent["statusCode"] == 200
            if exists:
                _need(isinstance(parent.get("body"), dict) and _same(parent["body"].get("id"), item["parentId"])
                      and _same(parent["body"].get("type"), item["parentType"]), "parent-identity")
        if not exists:
            observed[key] = None
            continue
        props = _read_setting(transport, item["id"])
        if props is None:
            observed[key] = None
            continue
        # 管理対象の単一sinkを置換する場合は、以前のsinkも基盤の管理対象と確認する。
        # 外部追加sinkは同じfieldの別primaryと決めつけず、衝突として止める。
        for field, provider, version, region in (("workspaceId", "Microsoft.OperationalInsights/workspaces", "2023-09-01", config["location"]),
                                                  ("storageAccountId", "Microsoft.Storage/storageAccounts", "2023-05-01", item["location"])):
            previous, desired = props.get(field), item["properties"].get(field)
            if previous and desired and not _same(previous, desired):
                prefix = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['monitor']}/providers/{provider}/"
                _need(previous.casefold().startswith(prefix.casefold()) and owner(previous, provider, version, region), "managed-primary-conflict")
        if key == "activity":
            primary = props.get("workspaceId")
            prefix = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['monitor']}/providers/Microsoft.OperationalInsights/workspaces/"
            _need(isinstance(primary, str) and primary.casefold().startswith(prefix.casefold())
                  and owner(primary, "Microsoft.OperationalInsights/workspaces", "2023-09-01", config["location"]), "subscription-setting-owner")
        # 既知の診断設定から既存監査Storageへ直送した分類だけ、変換後exportに切り替える。
        # 取り込み経路を共有する別の分類・送信先を意図せず外さない。
        if key in ("agw-logs", "law") and _same(props.get("storageAccountId"), archive):
            _need(_enabled_logs(props) <= private_logs[key]
                  and not any(entry["enabled"] for entry in _entries(props.get("metrics"), "metrics").values()),
                  "raw-archive-has-other-logs")
            props.pop("storageAccountId")
        observed[key] = props
        merged = merge_properties(props, item["properties"])
        if key in private_logs or key in ("agw-metrics", "apim-metrics", "apim-websocket"):
            categories = private_logs.get(key, private_logs["agw-logs"] if key.startswith("agw-") else private_logs["apim-logs"])
            active = _enabled_logs(merged) & (categories | {"alllogs"})
            _need(not active or not any(merged.get(sink) for sink in SINKS - {"workspaceId"}), "raw-log-route")
        if key in ("fw-logs", "fw-url-logs", "fw-dns-logs", "fw-metrics"):
            url_categories = _firewall_url_categories(merged)
            _need(not url_categories or (
                key == "fw-url-logs" and url_categories <= FIREWALL_TRANSFORMED_URL_CATEGORIES
                and not any(merged.get(sink) for sink in SINKS - {"workspaceId"})
            ), "raw-firewall-url-route")
        if key in archive_settings:
            _need(merged.get("storageAccountId", "").casefold() not in archives, "recursive-archive-route")
    return {key: merge_properties(observed[key], item["properties"]) for key, item in requested.items()}
