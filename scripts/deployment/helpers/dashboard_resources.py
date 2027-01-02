"""第17章の監視先を現在の構築入力から求め、ARM の設定を読み取り専用で照合する。"""
from concurrent.futures import ThreadPoolExecutor
import re

from ..arm_response import DeploymentError, same_azure_location
from . import construction_services, key_vault_naming, log_privacy
from .current_foundation import _prefix, base_state
from .management_client_assets import _expected_targets
from .pii_foundation import receipt_account_name
from .portal_gateway import gateway_id
from .registry_naming import registry_name


BOARD_API = "2025-09-01-preview"
_SQL = "Microsoft.Sql/servers/databases"
_VERSIONS = {
    "Microsoft.Dashboard/dashboards": BOARD_API,
    "Microsoft.Network/applicationGateways": "2025-01-01",
    "Microsoft.Network/azureFirewalls": "2025-01-01",
    "Microsoft.Network/natGateways": "2025-01-01",
    "Microsoft.ApiManagement/service": "2024-05-01",
    "Microsoft.App/containerApps": "2025-07-01",
    "Microsoft.App/managedEnvironments": "2025-07-01",
    "Microsoft.DocumentDB/databaseAccounts": "2024-11-15",
    "Microsoft.EventHub/namespaces": "2024-01-01",
    _SQL: "2023-08-01",
    "Microsoft.Compute/virtualMachines": "2024-07-01",
    "Microsoft.ContainerRegistry/registries": "2025-11-01",
    "Microsoft.OperationalInsights/workspaces": log_privacy.WORKSPACE_API,
    "Microsoft.CognitiveServices/accounts": "2025-06-01",
    "Microsoft.KeyVault/vaults": "2024-11-01",
    "Microsoft.Storage/storageAccounts": "2023-05-01",
}


class DashboardResourceError(DeploymentError):
    """固定の監視対象キーと理由だけを CLI に通知する。"""


def board_id(config: dict) -> str:
    """第5章で作った監視用ダッシュボードの親リソースを返す。"""
    return _prefix(config, "monitor") + f"Microsoft.Dashboard/dashboards/dash-{config['resourceStem']}-health"


def _targets(config):
    stem = config["resourceStem"]
    svc = _prefix(config, "svc")
    nw = _prefix(config, "nw")
    monitor = _prefix(config, "monitor")
    archives = monitor + "Microsoft.Storage/storageAccounts/"
    vaults = svc + "Microsoft.KeyVault/vaults/"
    accounts = base_state(config)
    apps = _expected_targets(config)
    logs = log_privacy.resource_ids(config)
    document_region = config["documentIntelligenceLocation"]
    ids = {
        "board": board_id(config),
        "gateway": gateway_id(config),
        "firewall": nw + f"Microsoft.Network/azureFirewalls/afw-{stem}",
        "nat": nw + f"Microsoft.Network/natGateways/ng-{stem}-firewall-ca",
        **accounts["serviceResourceIds"],
        "broker": apps["gateway"]["applicationIds"][0],
        "pii": svc + f"Microsoft.App/containerApps/ca-{stem}-pii",
        "portal": apps["portal"]["applicationIds"][0],
        "brokerDb": apps["gateway"]["sqlDatabaseIds"][0],
        "portalDb": apps["portal"]["sqlDatabaseIds"][0],
        "cosmos": svc + "Microsoft.DocumentDB/databaseAccounts/" + receipt_account_name(stem),
        "vm": _prefix(config, "maint") + f"Microsoft.Compute/virtualMachines/vm-{stem}-management",
        "registry": svc + "Microsoft.ContainerRegistry/registries/" + registry_name(stem),
        "workspace": logs["workspace"],
        "rootVault": vaults + key_vault_naming.root_ca_vault_name(stem),
        "intermediateVault": vaults + key_vault_naming.intermediate_ca_vault_name(stem),
        "tlsVault": vaults + key_vault_naming.public_tls_vault_name(stem),
        "certEnv": svc + f"Microsoft.App/managedEnvironments/cae-{stem}-certificate",
        "firewallEnv": svc + f"Microsoft.App/managedEnvironments/cae-{stem}-firewall-ca",
        "certStorage": svc + "Microsoft.Storage/storageAccounts/st" + stem.replace("-", "") + "cert",
        "maintenanceStorage": construction_services.resource_id(config, construction_services.MAINTENANCE),
        "collectPlatform": logs["storage"],
        "collectDocumentIntelligence": archives + log_privacy.audit_storage_account_name(
            stem, "collectDocumentIntelligence", document_region=document_region),
    }
    locations = {**accounts["serviceLocations"], "collectDocumentIntelligence": document_region}
    for collector in log_privacy.foundry_audit_collectors(config):
        key = "collect" + collector["role"].capitalize()
        ids[key] = archives + collector["name"]
        locations[key] = collector["location"]
    subnets = config["network"]["subnetPrefixes"]
    if "relay" in subnets:
        ids["audit"] = svc + f"Microsoft.App/containerApps/ca-{stem}-audit"
        ids["hub"] = monitor + f"Microsoft.EventHub/namespaces/evhns-{stem}-audit"
        ids["auditEnv"] = monitor + f"Microsoft.App/managedEnvironments/cae-{stem}-audit-index"
    return ids, locations


def _deployed_portal(config, properties):
    """第5章で作成される同名の初期アプリと、第16章で配備した本体を区別する。"""
    template = properties.get("template")
    containers = template.get("containers") if isinstance(template, dict) else None
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        return False
    image = containers[0].get("image")
    prefix = registry_name(config["resourceStem"]) + ".azurecr.io/portal@"
    return (containers[0].get("name") == "portal" and isinstance(image, str)
            and image.startswith(prefix) and re.fullmatch(r"sha256:[0-9a-f]{64}", image[len(prefix):]) is not None)


def discover(config: dict, transport) -> dict[str, dict]:
    """配備済みの SKU・台数を含む ARM 応答を返す。応答本文は記録・表示しない。"""
    if "pii" not in config["network"]["subnetPrefixes"]:
        raise DashboardResourceError("PII マスク中継に必要な第4章の pii サブネット設定を確認してください。")
    ids, locations = _targets(config)
    modules = {name: module for module, name in config["resourceGroupNames"].items()}

    def read(key):
        identifier = ids[key]
        # SQL DB のような子リソースでも、型名には親のリソース名を含めない。
        parent, name = identifier.split("/providers/")[1].rsplit("/", 1)
        kind = _SQL if key in ("brokerDb", "portalDb") else parent
        path = identifier + "?api-version=" + _VERSIONS[kind]
        try:
            response = transport.request("GET", path)
        except DeploymentError:
            raise DashboardResourceError(f"監視対象（{key}）を取得できません。Azure への接続を確認してください。") from None
        status = response.get("statusCode")
        if status == 404:
            chapter = {"broker": "第15章", "pii": "第15章", "portal": "第16章"}.get(key, "第5章")
            raise DashboardResourceError(f"監視対象（{key}）が見つかりません。{chapter}の配備先と完了状況を確認してください。")
        if status in (401, 403):
            raise DashboardResourceError(f"監視対象（{key}）の読み取り権限と Azure CLI のログイン先を確認してください。")
        if status != 200:
            raise DashboardResourceError(f"監視対象（{key}）の読み取りに失敗しました。Azure の状態を確認してください。")
        body = response.get("body")
        tags = body.get("tags") if isinstance(body, dict) else None
        if (not isinstance(tags, dict) or tags.get("module") != modules[identifier.split("/")[4]]
                or tags.get("azd-env-name") != config["environmentName"] or tags.get("azd-product") != config["productName"]
                or str(body.get("id")).casefold() != identifier.casefold()
                or str(body.get("name")).casefold() != name.casefold()
                or str(body.get("type")).casefold() != kind.casefold()
                or not same_azure_location(body.get("location"), locations.get(key, config["location"]))):
            raise DashboardResourceError(f"監視対象（{key}）の所有タグ、ID、種類、リージョンを確認してください。")
        props = body.get("properties")
        if (not isinstance(props, dict)
                or (props.get("status") != "Online" if kind == _SQL else props.get("provisioningState") != "Succeeded")):
            raise DashboardResourceError(f"監視対象（{key}）の配備状態を確認してください。")
        if key == "portal" and not _deployed_portal(config, props):
            raise DashboardResourceError("Portal 本体のイメージを確認できません。第16章の個別配備を確認してください。")
        return key, body

    if getattr(transport, "supports_concurrent_reads", False) is True:
        with ThreadPoolExecutor(max_workers=8) as pool:
            return dict(pool.map(read, ids))
    return dict(map(read, ids))
