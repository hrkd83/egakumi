"""初期構築で選んだ Foundry・監査・維持管理 Storage に承認済み IPv4 を一時許可する。"""
from ipaddress import IPv4Network
import re
import time

from ..arm_response import require_success
from .current_foundation import _owned, _prefix
from .foundry_accounts import FOUNDRY_ACCOUNT_SUFFIXES, ai_account_location, foundry_account_ids
from .log_privacy import resource_ids

_FOUNDRY = {"foundry" + suffix: key for key, suffix in FOUNDRY_ACCOUNT_SUFFIXES.items()}
_AUDIT = "audit-blob"
MAINTENANCE = "maintenance"
SERVICES = (*_FOUNDRY, _AUDIT)


def resource_id(config, service):
    """入力で管理する固定のアカウントだけを対象にする。"""
    if service == _AUDIT:
        return resource_ids(config)["storage"]
    if service == MAINTENANCE:
        return _prefix(config, "maint") + "Microsoft.Storage/storageAccounts/st" + config["resourceStem"].replace("-", "") + "ops"
    if service not in _FOUNDRY:
        raise ValueError("Unknown construction service")
    return foundry_account_ids(config)[_FOUNDRY[service]]


def _version(service):
    return "2023-05-01" if service in (_AUDIT, MAINTENANCE) else "2025-06-01"


def _read(config, transport, service, *, pending=False):
    identifier = resource_id(config, service)
    module = {_AUDIT: "monitor", MAINTENANCE: "maint"}.get(service, "svc")
    location = config["location"] if module != "svc" else ai_account_location(config, _FOUNDRY[service])
    account = _owned(config, transport, identifier, _version(service), module,
                     ready=not pending, location=location)
    props = account["properties"]
    if module != "svc":
        if (account.get("kind") != "StorageV2" or props.get("allowBlobPublicAccess") is not False
                or props.get("supportsHttpsTrafficOnly") is not True):
            raise ValueError("Check the audit account type and HTTPS and anonymous access settings")
        if service == MAINTENANCE and (props.get("allowSharedKeyAccess") is not False
                                       or props.get("minimumTlsVersion") != "TLS1_2"):
            raise ValueError("Check the maintenance account access settings")
    elif (account.get("kind") != "AIServices" or (account.get("sku") or {}).get("name") != "S0"
          or props.get("disableLocalAuth") is not True):
        raise ValueError("Check the Foundry account type, SKU and Entra authentication")
    return account


def source_networks(value) -> list[IPv4Network]:
    """単独の IPv4 は /32 として扱い、CIDR の正規表記と重複・重なりを検査する。"""
    # 公開ユニキャストの検査は共通 CLI 側。件数は ARM 用の展開前に数える。
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not 1 <= len(values) <= 100:
        raise ValueError("Construction access requires 1 to 100 IPv4 addresses or CIDRs")
    networks = []
    try:
        for value in values:
            if not isinstance(value, str):
                raise ValueError()
            network = IPv4Network(value, strict=True)
            canonical = str(network) if "/" in value else str(network.network_address)
            if value != canonical or network.prefixlen == 0 or any(network.overlaps(other) for other in networks):
                raise ValueError()
            networks.append(network)
    except ValueError:
        raise ValueError("Construction access requires canonical non-overlapping IPv4 addresses or CIDRs") from None
    return networks


def _addresses(ip, services):
    """承認済みの送信元を ARM の IP 規則に変換し、サービスの上限を照合する。"""
    rules = []
    for network in source_networks(ip):
        # Storage と Foundry は /31 と /32 を個別の IP で登録する。
        if network.prefixlen >= 31:
            rules.extend(str(address) for address in network)
        else:
            rules.append(str(network))
    # https://learn.microsoft.com/azure/ai-services/cognitive-services-virtual-networks
    # Storage は最大 400 件。100 件の /31 をすべて展開しても 200 件まで。
    if len(rules) > 100 and any(service in _FOUNDRY for service in services):
        raise ValueError("Foundry allows up to 100 IP network rules after /31 expansion")
    return tuple(rules)


def validate_selection(services, value) -> None:
    """対象サービスの IP 規則を Azure への変更前に確認する。"""
    _addresses(value, services)


def _matches(rules, service, addresses):
    if not addresses or not isinstance(rules, list) or len(rules) != len(addresses):
        return False
    remaining = set(addresses)
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("value"), str):
            return False
        if set(rule) != {"value"} and not (service in (_AUDIT, MAINTENANCE)
                and set(rule) == {"value", "action"} and rule["action"] == "Allow"):
            return False
        # ARM が単一ホストを /32 に正規化した場合も、各アドレスを一度だけ照合する。
        value = rule["value"]
        if value.count("/") == 1:
            value = value.removesuffix("/32")
        if value not in remaining:
            return False
        remaining.remove(value)
    return not remaining


def resource_rules_ok(config, service, rules):
    """監査・維持管理用 Storage に限り、同一テナント・サブスクリプションの既存スキャナー1件を認める。"""
    if rules in (None, []):
        return True
    if service not in (_AUDIT, MAINTENANCE) or not isinstance(rules, list) or len(rules) != 1:
        return False
    tenant = config.get("tenantId")
    if not isinstance(tenant, str) or not tenant:
        return False
    rule = rules[0]
    prefix = f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Security/dataScanners/"
    return (isinstance(rule, dict) and set(rule) == {"tenantId", "resourceId"}
            and isinstance(rule["tenantId"], str) and rule["tenantId"].casefold() == tenant.casefold()
            and isinstance(rule["resourceId"], str)
            and re.fullmatch(re.escape(prefix) + r"[a-z0-9][a-z0-9_-]*", rule["resourceId"], re.I | re.ASCII) is not None)


def _state(config, account, service, addresses):
    props = account["properties"]
    acl = props.get("networkAcls")
    audit = service == _AUDIT
    bypass = "AzureServices" if audit else "None"
    fields = {"defaultAction", "bypass", "ipRules", "virtualNetworkRules", "resourceAccessRules"}
    if service in (_AUDIT, MAINTENANCE):
        fields.add("ipv6Rules")
    if (not isinstance(acl, dict) or acl.get("defaultAction") != "Deny" or acl.get("bypass") != bypass
            or acl.get("virtualNetworkRules") not in (None, []) or acl.get("ipv6Rules", []) != []
            or not resource_rules_ok(config, service, acl.get("resourceAccessRules")) or set(acl) - fields):
        raise ValueError("Check unexpected network access settings before changing construction access")
    access = props.get("publicNetworkAccess")
    rules = acl.get("ipRules")
    # 監査の既定は Azure Monitor 転送用の例外を維持する Enabled + Deny。
    if rules in (None, []) and access == ("Enabled" if audit else "Disabled"):
        return "closed"
    if access == "Enabled" and _matches(rules, service, addresses):
        return "open"
    raise ValueError("Public access or IP rules differ from the selected construction access")


def inspect_service(config, transport, service, ip):
    """閉鎖状態または承認済み IP・CIDR を展開した規則と完全に一致する状態だけを受け入れる。"""
    addresses = None if ip is None else _addresses(ip, (service,))
    return _state(config, _read(config, transport, service), service, addresses)


def _change(config, transport, service, ip, expected):
    addresses = _addresses(ip, (service,))
    account = _read(config, transport, service)
    if _state(config, account, service, addresses) == expected:
        return
    opening = expected == "open"
    audit = service == _AUDIT
    action = {"action": "Allow"} if service in (_AUDIT, MAINTENANCE) else {}
    rules = [{"value": value, **action} for value in addresses] if opening else []
    acl = {"defaultAction": "Deny", "bypass": "AzureServices" if audit else "None",
           "virtualNetworkRules": [], "ipRules": rules}
    resource_rules = account["properties"]["networkAcls"].get("resourceAccessRules")
    if resource_rules:
        acl["resourceAccessRules"] = resource_rules
    properties = {"networkAcls": acl}
    if not audit:
        properties["publicNetworkAccess"] = "Enabled" if opening else "Disabled"
    # アカウント全体の PUT や Private Endpoint の書き換えをしない。
    path = resource_id(config, service) + "?api-version=" + _version(service)
    options = {"headers": {"If-Match": account["etag"]}} if account.get("etag") else {}
    response = transport.request("PATCH", path, body={"properties": properties}, **options)
    require_success(response, "Update construction network access", allowed=(200, 202))
    # 非同期の反映中は同一資源を読み直し、変更要求を再送しない。
    for attempt in range(61):
        if attempt:
            time.sleep(5)
        current = _read(config, transport, service, pending=True)
        status = current["properties"].get("provisioningState")
        if status == "Succeeded":
            if (current["properties"]["networkAcls"].get("resourceAccessRules") or []) != (resource_rules or []):
                raise ValueError("Storage resource access rules changed during the construction update")
            if _state(config, current, service, addresses) == expected:
                return
        elif status not in ("Accepted", "Creating", "Updating", "ResolvingDNS"):
            break
    raise ValueError("Could not confirm construction network access. Check the service before retrying")


def open_service(config, transport, service, ip):
    """初期構築の明示的な対象だけを開き、ARM の反映を確認する。"""
    _change(config, transport, service, ip, "open")


def close_service(config, transport, service, ip):
    """記録された IP だけを撤去し、元のネットワーク制限を確認する。"""
    _change(config, transport, service, ip, "closed")
