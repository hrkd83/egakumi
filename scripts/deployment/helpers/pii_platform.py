"""切替直前に現在の PII 専用環境と内部接続先を照合する。"""
from ipaddress import IPv4Address, IPv4Network
import re

from .current_foundation import _identity, _owned, _prefix
from .foundry_accounts import ai_account_name, foundry_service_endpoint
from .key_vault_naming import apim_vault_name, application_vault_origin
from .pii_foundation import receipt_account_name, receipt_database_name
from .subnet_names import subnet_resource_id


def read_pii_environment(config, transport):
    """初回のアプリ配備でも使えるよう、内部環境から固定の転送先を解決する。"""
    prefix = config["network"]["subnetPrefixes"].get("pii")
    if not prefix or IPv4Network(prefix).prefixlen != 26:
        raise ValueError("PII masking requires its dedicated /26 subnet")
    stem = config["resourceStem"]
    name = f"cae-{stem}-pii"
    identifier = _prefix(config, "svc") + "Microsoft.App/managedEnvironments/" + name
    environment = _owned(config, transport, identifier, "2025-07-01", "svc")
    props = environment["properties"]
    network = props.get("vnetConfiguration") or {}
    domain = props.get("defaultDomain")
    subnet_id = subnet_resource_id(config, "pii")
    if (environment.get("name") != name or not isinstance(network, dict)
            or network.get("internal") is not True or props.get("publicNetworkAccess") != "Disabled"
            or str(network.get("infrastructureSubnetId")).casefold() != subnet_id.casefold()
            or not isinstance(domain, str) or len(domain) > 225
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+azurecontainerapps\.io", domain)):
        raise ValueError("The PII relay requires the selected private Container Apps environment")
    try:
        address = IPv4Address(props.get("staticIp"))
        subnet = IPv4Network(prefix)
        if not subnet[4] <= address < subnet.broadcast_address:
            raise ValueError()
    except (TypeError, ValueError):
        raise ValueError("The PII relay address is outside the selected subnet") from None
    app = f"ca-{stem}-pii"
    return {"environmentName": name, "environmentId": identifier, "infrastructureSubnetId": subnet_id,
            "privateIp": str(address), "defaultDomain": domain, "appName": app, "backendHost": f"{app}.{domain}"}


def _verify_private_dns(config, transport, platform):
    """APIMと同じVNetから専用環境の内部VIPを引ける構成を確認する。"""
    zone = _prefix(config, "nw") + "Microsoft.Network/privateDnsZones/" + platform["defaultDomain"]
    link = zone + "/virtualNetworkLinks/link-" + config["resourceStem"] + "-pii"
    vnet = platform["infrastructureSubnetId"].rsplit("/subnets/", 1)[0]

    def properties(identifier):
        result = transport.request("GET", identifier + "?api-version=2024-06-01")
        body = result.get("body")
        if (result.get("statusCode") != 200 or not isinstance(body, dict)
                or str(body.get("id")).replace("%2A", "*").casefold() != identifier.casefold()
                or not isinstance(body.get("properties"), dict)):
            raise ValueError("Check the PII relay private DNS link and wildcard record")
        return body["properties"]

    binding = properties(link)
    target = binding.get("virtualNetwork")
    if (binding.get("registrationEnabled") is not False or binding.get("provisioningState") != "Succeeded"
            or binding.get("virtualNetworkLinkState") != "Completed" or not isinstance(target, dict)
            or str(target.get("id")).casefold() != vnet.casefold()):
        raise ValueError("Check the PII relay private DNS link to the APIM virtual network")
    records = properties(zone + "/A/*").get("aRecords")
    if (not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict)
            or records[0].get("ipv4Address") != platform["privateIp"]):
        raise ValueError("Check the PII relay private DNS wildcard address")


def _verify_keys(config, app, settings):
    """鍵は実行 ID で参照し、取得専用 ID をコンテナーに公開しない。"""
    stem = config["resourceStem"]
    runtime = _prefix(config, "id") + f"Microsoft.ManagedIdentity/userAssignedIdentities/id-{stem}-pii"
    identity = app.get("identity")
    assigned = identity.get("userAssignedIdentities") if isinstance(identity, dict) else None
    expected_ids = {runtime.casefold(): "Main", runtime.casefold() + "-pull": "None"}
    lifecycles = settings.get("identitySettings")
    registries = settings.get("registries")
    if (not isinstance(assigned, dict) or identity.get("type") != "UserAssigned"
            or len(assigned) != len(expected_ids) or {str(key).casefold() for key in assigned} != expected_ids.keys()
            or not isinstance(lifecycles, list) or len(lifecycles) != len(expected_ids)
            or any(not isinstance(item, dict) for item in lifecycles)
            or {str(item.get("identity")).casefold(): item.get("lifecycle") for item in lifecycles} != expected_ids
            or not isinstance(registries, list) or len(registries) != 1 or not isinstance(registries[0], dict)
            or str(registries[0].get("identity")).casefold() != runtime.casefold() + "-pull"
            or registries[0].get("passwordSecretRef") or registries[0].get("username")):
        raise ValueError("Check the PII relay runtime and image pull identities")
    expected = {
        "pii-ingress-key": f"https://{apim_vault_name(stem)}.vault.azure.net/secrets/core-pii-ingress-key",
        "pii-receipt-key": f"{application_vault_origin(stem)}/secrets/core-pii-receipt-key",
    }
    secrets = settings.get("secrets")
    if (not isinstance(secrets, list) or len(secrets) != len(expected)
            or any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                   or str(item.get("identity")).casefold() != runtime.casefold() for item in secrets)
            or {item["name"]: item.get("keyVaultUrl") for item in secrets} != expected):
        raise ValueError("Check the PII relay Key Vault references and runtime identity")


def _verify_destinations(config, props, client_id):
    """同種の別アカウントや、検査記録用と入口用の鍵の入れ替わりを検出する。"""
    stem = config["resourceStem"]
    language = ai_account_name(stem, "foundryLanguage")
    creative = ai_account_name(stem, "foundryCreative")
    cosmos = f"https://{receipt_account_name(stem)}.documents.azure.com"
    expected = {
        "AZURE_CLIENT_ID": client_id,
        "PII_LANGUAGE_ENDPOINT": f"https://{language}.cognitiveservices.azure.com",
        "PII_LANGUAGE_ORIGIN": f"https://{language}.openai.azure.com",
        "PII_CREATIVE_ORIGIN": f"https://{creative}.openai.azure.com",
        "PII_FLUX_ORIGIN": foundry_service_endpoint(creative),
        "PII_COSMOS_DATABASE": receipt_database_name(stem),
        "PII_COSMOS_CONTAINER": "receipts",
    }
    references = {"PII_INGRESS_KEY": "pii-ingress-key", "PII_RECEIPT_KEY": "pii-receipt-key"}
    template = props.get("template")
    containers = template.get("containers") if isinstance(template, dict) else None
    if (not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict)
            or containers[0].get("name") != "pii-relay"):
        raise ValueError("Check the PII relay application container")
    env = containers[0].get("env")
    if (not isinstance(env, list) or any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                                         for item in env)):
        raise ValueError("Check the PII relay application settings")
    rows = {item["name"]: item for item in env}
    origin = rows.get("PII_COSMOS_ENDPOINT", {})
    if (len(rows) != len(env) or origin.get("secretRef")
            or origin.get("value") not in (cosmos, cosmos + "/", cosmos + ":443", cosmos + ":443/")
            or any(rows.get(name, {}).get("value") != value or rows[name].get("secretRef")
                   for name, value in expected.items())
            or any(rows.get(name, {}).get("secretRef") != ref or rows[name].get("value")
                   for name, ref in references.items())):
        raise ValueError("Check the PII relay inference, Language, Cosmos and key bindings")


def verify_pii_platform(config, transport):
    """対象環境の稼働中アプリだけをAPIMからの転送先にする。"""
    platform = read_pii_environment(config, transport)
    identifier = _prefix(config, "svc") + "Microsoft.App/containerApps/" + platform["appName"]
    app = _owned(config, transport, identifier, "2025-07-01", "svc")
    props = app["properties"]
    references = [props[k] for k in ("environmentId", "managedEnvironmentId") if props.get(k)]
    settings = props.get("configuration") or {}
    ingress = settings.get("ingress") if isinstance(settings, dict) else None
    restrictions = ingress.get("ipSecurityRestrictions") if isinstance(ingress, dict) else None
    if (app.get("name") != platform["appName"] or not references
            or any(str(item).casefold() != platform["environmentId"].casefold() for item in references)
            or not isinstance(ingress, dict) or settings.get("activeRevisionsMode") != "Single"
            or ingress.get("fqdn") != platform["backendHost"]
            or ingress.get("external") is not True or ingress.get("allowInsecure") is not False
            or ingress.get("targetPort") != 8080 or str(ingress.get("transport")).lower() != "auto"
            or not isinstance(restrictions, list) or len(restrictions) != 1
            or not isinstance(restrictions[0], dict) or restrictions[0].get("action") != "Allow"
            or restrictions[0].get("ipAddressRange") != config["network"]["subnetPrefixes"]["apim"]
            or not props.get("latestRevisionName") or props["latestRevisionName"] != props.get("latestReadyRevisionName")
            or props.get("runningStatus") != "Running"):
        raise ValueError("Check the selected PII relay, private ingress and ready revision before switching traffic")
    _verify_keys(config, app, settings)
    # 同名で再作成された実行 ID はリソース ID が同じでもクライアント ID が変わる。
    _verify_destinations(config, props, _identity(config, transport, "pii")["clientId"])
    _verify_private_dns(config, transport, platform)
    return platform
