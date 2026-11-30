"""論理的な本人接続プロファイルからCMの物理プールを組み立てる。

UPNや要求ヘッダーからプロバイダー名を作らず、検証済みの構築設定だけを使う。
設定ファイルは変更しない。秘密値を読む処理もここには置かない。
"""
from __future__ import annotations

import copy
import string

from .credential_provider_federation import read_provider_federation


def physical_providers(configuration: dict) -> list[dict]:
    result = []
    for source in configuration.get("credentialProviders", []):
        pool = source.get("pool")
        suffixes = list(string.ascii_lowercase[:pool["count"]]) if pool else [None]
        for suffix in suffixes:
            provider = copy.deepcopy(source)
            provider.pop("pool", None)
            provider["sourceName"] = source["name"]
            provider["name"] = source["name"] + ("-" + suffix if suffix else "")
            provider["displayName"] = source["displayName"] + (" " + suffix.upper() if suffix else "")
            if pool:
                provider["poolCapacity"] = pool["capacity"]
            result.append(provider)
    return result


def verify_existing_provider_registrations(configuration: dict, apim_id: str, transport) -> None:
    """Gateway配備前に、対象のすべてのCM providerのフェデレーション設定を照合する。"""
    for expected in physical_providers(configuration):
        read_provider_federation(expected, apim_id, transport)


def logical_profiles(configuration: dict) -> dict:
    login = configuration.get("gateway", {}).get("authentication", {}).get("credentialLogin", {})
    selected = login.get("providerNames", [])
    if not selected:
        return {}
    identity = login["identity"]
    physical = physical_providers(configuration)
    result = {}
    for name in selected:
        provider = next(item for item in configuration["credentialProviders"] if item["name"] == name)
        result[name] = {
            "tenantId": identity["tenantId"],
            "clientId": identity["clientId"],
            "identityEndpoint": provider["identityEndpoint"],
            "identityIdProperty": provider["identityIdProperty"],
            "pools": [{"name": item["name"], "capacity": item.get("poolCapacity", 8000)}
                      for item in physical if item["sourceName"] == name],
        }
    return result


def resource_names(configuration: dict) -> dict:
    stem = configuration["resourceStem"]
    return {
        "sqlServer": f"sql-{stem}",
        "database": f"sqldb-{stem}-credentials",
        "application": f"ca-{stem}-credentials",
        "schemaJob": f"caj-{stem}-schema",
        "reconcileJob": f"caj-{stem}-recon",
        "runtimeIdentity": f"id-{stem}-credential-broker",
        "schemaIdentity": f"id-{stem}-credential-schema",
    }


def credential_login_enabled(configuration: dict) -> bool:
    """本人接続APIの業務設定を判定する。Broker基盤の作成条件には使わない。"""
    return bool(configuration.get("gateway", {}).get("authentication", {}).get("credentialLogin"))


def broker_session_settings(configuration: dict) -> dict:
    """常設Brokerの期限設定を返し、公開認証設定や架空providerは追加しない。"""
    from .credential_login import SESSION_POLICY_DEFAULTS
    defaults = {**SESSION_POLICY_DEFAULTS, "transactionLifetimeSeconds": 300, "loginCallsPerMinute": 10}
    login = configuration.get("gateway", {}).get("authentication", {}).get("credentialLogin", {})
    return {field: login.get(field, default) for field, default in defaults.items()}
