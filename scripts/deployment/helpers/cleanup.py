"""azd downの前後に、モデルの先行削除と削除結果の確認を行う。

Azureへの接続自体は呼出元から渡されたTransportに任せる。ここでは設定と
配備記録を照合して、今回所有する5つのRG・Foundry・Key Vault・APIMだけを
処理する。pre_downは監査ログの保持状態を調べ、モデルを親リソースより
先に削除し、設定済みのCredential Manager providerを回収した後、別RGのsubnetを
使用するAPIMも先に削除する。Firewall CAのジョブはモデルとAPIMの削除前に回収する。
PortalはCA→CAEの順で削除し、ACA subnetの
IP参照とサービス関連付けが解除されたことを確認してからazdへ引き渡す。post_downは
RGが消えたことを確認してから、対象を限定して
サービスの論理削除データを完全削除する。
保持ロックやpurge保護を回避しない。既存の保護対象は理由を返して残す。
この処理はAzureの削除・変更を伴う。削除要求の受付だけでは課金停止や
クォータ返却を証明できないため、確認できた範囲を結果として分けて返す。
"""
from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID, uuid5

from deployment.arm_response import same_azure_location

from .configuration import API_NAME, RG_KINDS, load_configuration
from .ingress import apim_name_matches
from .apim_naming import apim_instance_id, apim_name
from .credential_pools import resource_names
from .credential_provider_federation import FIC_GRANT, PROVIDER_API
from .foundry_accounts import AI_ACCOUNT_KEYS, DOCUMENT_ACCOUNT_KEY, ai_account_ids, ai_account_location, ai_account_name
from .log_privacy import audit_collector_containers, audit_storage_account_name, foundry_audit_collectors
from .key_vault_naming import (
    apim_vault_name, application_vault_name, intermediate_ca_vault_name, public_tls_vault_name, root_ca_vault_name,
)
from .payload_audit import retention_is_released
from .portal_resources import resource_names as portal_resource_names
from .subnet_names import subnet_resource_id


class CleanupError(RuntimeError):
    """対象IDと固定の理由コードを持つ撤去例外。HTTP本文や秘密値は含めない。"""

    def __init__(self, code: str, message: str, *, resource_id: str | None = None):
        """機械判定用コードと人向け理由を、対象リソースIDに結び付ける。"""
        super().__init__(message)
        self.code = code
        self.resource_id = resource_id


class Transport(Protocol):
    """呼出元が用意するARM通信の最小インターフェース。"""
    def request(self, method: str, path: str, *, body: dict | None = None,
                headers: dict | None = None) -> Mapping[str, Any]:
        """ARM要求の契約を示す。実際の認証・通信方法は呼出元が実装する。"""
        ...


AI_ACCOUNT_API = "2025-06-01"
FIREWALL_CA_PURPOSE = "firewall-tls-inspection-ca"
FIREWALL_CA_VAULTS = {"firewallRootVault": root_ca_vault_name, "firewallIntermediateVault": intermediate_ca_vault_name}
API = {
    "communication": "2026-03-18",
    "authorization": "2022-04-01",
    "identity": "2023-01-31",
    "groups": "2024-03-01",
    "storage": "2023-05-01",
    "diagnostics": "2021-05-01-preview",
    "keyVault": "2023-07-01",
    "apimVault": "2023-07-01",
    "certificateVault": "2023-07-01",
    **dict.fromkeys(AI_ACCOUNT_KEYS, AI_ACCOUNT_API),
    "apim": "2024-05-01",
    "resources": "2021-04-01",
    "deployments": "2022-09-01",
    "compute": "2024-11-01",
    "network": "2024-05-01",
    "containerApps": "2025-01-01",
    "firewallCaEnvironment": "2025-07-01",
    **dict.fromkeys(FIREWALL_CA_VAULTS, "2026-02-01"),
}
SERVICE_TYPES = {
    "keyVault": ("Microsoft.KeyVault", "vaults"),
    "apimVault": ("Microsoft.KeyVault", "vaults"),
    "certificateVault": ("Microsoft.KeyVault", "vaults"),
    **dict.fromkeys(AI_ACCOUNT_KEYS, ("Microsoft.CognitiveServices", "accounts")),
    "apim": ("Microsoft.ApiManagement", "service"),
    **dict.fromkeys(FIREWALL_CA_VAULTS, ("Microsoft.KeyVault", "vaults")),
}


def _error(code: str, message: str, resource_id: str | None = None) -> None:
    """理由コード・説明・対象IDを持つ撤去エラーを発生させる。"""
    raise CleanupError(code, message, resource_id=resource_id)


def _same(left: Any, right: Any) -> bool:
    """Resource IDや公開IDを、大文字小文字の差を除いて照合する。"""
    return isinstance(left, str) and isinstance(right, str) and left.strip("/").lower() == right.strip("/").lower()


def _request(transport: Transport, method: str, resource_id: str, api: str,
             *, headers: dict | None = None, path: str | None = None,
             allow_apim_service_locked: bool = False) -> dict:
    """指定API版でARM要求し、想定外の状態や結果を撤去エラーへ変換する。"""
    try:
        response = transport.request(method, path or f"{resource_id}?api-version={api}",
                                     body=None, headers=headers)
    except Exception:
        raise CleanupError("transport-failed", "Azureへの撤去操作に失敗しました。再実行前に接続と権限を確認してください。",
                           resource_id=resource_id) from None
    if not isinstance(response, Mapping) or isinstance(response.get("statusCode"), bool) or not isinstance(response.get("statusCode"), int):
        _error("invalid-response", "撤去操作のHTTP結果を確認できません。", resource_id)
    status = response["statusCode"]
    body = response.get("body")
    # 親APIMの既知の一時ロックだけを、所有再確認付きの有限待機へ渡す。
    # 任意の409や子providerの競合を再試行へ広げず、外部エラー本文も返さない。
    if (allow_apim_service_locked and method == "DELETE" and api == API["apim"]
        and status == 409 and isinstance(body, Mapping)
        and isinstance(body.get("error"), Mapping)
        and body["error"].get("code") == "ServiceLocked"):
        return {"statusCode": 409, "body": {}, "headers": {}}
    if status not in (200, 201, 202, 204, 404):
        _error("azure-request-failed", f"撤去操作がHTTP {status}で失敗しました。削除済みとは判定していません。", resource_id)
    if body is not None and not isinstance(body, Mapping):
        _error("invalid-response", "撤去操作の応答形式を確認できません。", resource_id)
    return {"statusCode": status, "body": dict(body or {}), "headers": response.get("headers") or {}}


def _expect_read(response: dict, resource_id: str) -> dict | None:
    """読取結果から存在する資源を返す。404は既に存在しない状態として扱う。"""
    if response["statusCode"] == 404:
        return None
    if response["statusCode"] != 200:
        _error("read-incomplete", "対象資源の現在状態を取得できません。", resource_id)
    return response["body"]


def _parts(resource_id: Any) -> list[str]:
    """ARM IDを分解し、対象サブスクとRGを照合できる形にする。"""
    if not isinstance(resource_id, str) or not resource_id.startswith("/") or any(char in resource_id for char in ("?", "#", "\\")):
        _error("invalid-state", "現在の配備記録に不正なResource IDがあります。")
    parts = resource_id.strip("/").split("/")
    if any(not part or part in (".", "..") for part in parts):
        _error("invalid-state", "現在の配備記録に不正なResource IDがあります。")
    return parts


def _rg_id(configuration: dict, kind: str) -> str:
    """設定された5RGのうち、指定した用途の正確なResource IDを組み立てる。"""
    return f"/subscriptions/{configuration['subscriptionId']}/resourceGroups/{configuration['resourceGroupNames'][kind]}"


def _validate_state(configuration: dict, state: Mapping[str, Any]) -> dict:
    """配備記録を現在の設定と照合し、別環境のIDで削除を始めないようにする。"""
    if not isinstance(state, Mapping):
        _error("invalid-state", "現在の環境の配備記録が必要です。")
    for key in ("subscriptionId", "tenantId", "resourceStem"):
        if not _same(state.get(key), configuration[key]):
            _error("state-environment-mismatch", "配備記録が対象の環境・テナント・サブスクリプションと一致しません。")
    if (state.get("apimInstanceId") != apim_instance_id(configuration)
            or state.get("capacityProfile") != configuration.get("capacityProfile")):
        _error("state-environment-mismatch", "配備記録のAPIM構築識別子または容量プロファイルが今回の設定と一致しません。")
    if state.get("resourceGroupNames") != configuration["resourceGroupNames"]:
        _error("state-environment-mismatch", "配備記録の5つのResource Groupが対象環境と一致しません。")

    storage = state.get("storage") or {}
    if not isinstance(storage, Mapping):
        _error("invalid-state", "監査Storageの配備出力が不正です。")
    accounts: list[str] = []
    storage_prefix = _rg_id(configuration, "monitor") + "/providers/Microsoft.Storage/storageAccounts/"
    extra_archives = {archive["key"]: archive for archive in foundry_audit_collectors(configuration)}
    collectors = ('collectPlatform', 'collectDocumentIntelligence', 'collectFoundry', *extra_archives)
    if any(isinstance(key, str) and key.startswith("collectFoundry-") and key not in extra_archives for key in storage):
        _error("invalid-state", "構成にない地域別の監査Storageが配備記録に残っています。保全先を確認してください。")
    for collector in collectors:
        account = storage.get(collector)
        if account:
            account_id = account.get("id") if isinstance(account, Mapping) else None
            expected = storage_prefix + audit_storage_account_name(configuration["resourceStem"], collector,
                                                                  document_region=configuration["documentIntelligenceLocation"])
            if not _same(account_id, expected):
                _error("invalid-state", "監査Storageの用途とリソースIDが今回の配備先と一致しません。")
            accounts.append(account_id)
    policy_ids = storage.get("immutabilityPolicyIds") or []
    if not isinstance(policy_ids, list) or any(not isinstance(item, str) for item in policy_ids) or len(set(policy_ids)) != len(policy_ids):
        _error("invalid-state", "監査保持ポリシーの配備出力が不正です。")
    for policy_id in policy_ids:
        parts = _parts(policy_id)
        if len(parts) != 14 or not any(_same("/" + "/".join(parts[:8]), account) for account in accounts):
            _error("invalid-state", "監査保持ポリシーが対象の監査Storageに属していません。")
        if [part.lower() for part in parts[8:]] != ["blobservices", "default", "containers", parts[11].lower(), "immutabilitypolicies", "default"] or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", parts[11]):
            _error("invalid-state", "監査保持ポリシーのResource IDが不正です。")

    if 'relay' in configuration['network']['subnetPrefixes']:
        audit_container = storage_prefix + audit_storage_account_name(configuration['resourceStem'], 'collectPlatform')
        body_policy = audit_container + '/blobServices/default/containers/gateway-audit-payload/immutabilityPolicies/default'
        if not any(_same(policy, body_policy) for policy in policy_ids):
            policy_ids = [*policy_ids, body_policy]

    outputs = state.get("outputs", {})
    if isinstance(outputs, Mapping) and outputs.get("auditEvidence"):
        _error("prior-audit-deployment", "本文証跡を保全するため、この資材から以前の専用監査環境を撤去しません。")

    service_ids = state.get("serviceResourceIds") or {}
    if not isinstance(service_ids, Mapping) or set(service_ids) - SERVICE_TYPES.keys():
        _error("invalid-state", "完全削除の対象が今回の管理対象サービスに一致しません。")
    for key, resource_id in service_ids.items():
        parts = _parts(resource_id)
        provider, resource_type = SERVICE_TYPES[key]
        expected_prefix = _rg_id(configuration, "svc") + f"/providers/{provider}/{resource_type}/"
        if len(parts) != 8 or not resource_id.lower().startswith(expected_prefix.lower()) or not re.fullmatch(r"[A-Za-z0-9-]+", parts[-1]):
            _error("invalid-state", "完全削除の対象が現在のsvc RGの資源と一致しません。")
        if key in AI_ACCOUNT_KEYS and not _same(parts[-1], ai_account_name(configuration["resourceStem"], key)):
            _error("model-owner-mismatch", "AIアカウント名が今回の配備先と一致しません。", resource_id)
        if key == "keyVault" and parts[-1] != application_vault_name(configuration["resourceStem"]):
            _error("invalid-state", "アプリ用Vaultの名前が今回の配備先と一致しません。", resource_id)
        if key == "certificateVault" and parts[-1] != public_tls_vault_name(configuration["resourceStem"]):
            _error("invalid-state", "公開TLS証明書用Vaultの名前が今回の配備先と一致しません。", resource_id)
        if key == "apimVault" and parts[-1] != apim_vault_name(configuration["resourceStem"]):
            _error("invalid-state", "APIM用Vaultの名前が今回の配備先と一致しません。", resource_id)
        if key == "apim" and not apim_name_matches(configuration, parts[-1]):
            _error("apim-owner-mismatch", "APIMの削除先が今回の命名・配置先と一致しません。", resource_id)
        if key in FIREWALL_CA_VAULTS and parts[-1] != FIREWALL_CA_VAULTS[key](configuration["resourceStem"]):
            _error("invalid-state", "Firewall CA用Vaultの名前が今回の配備先と一致しません。", resource_id)

    locations = state.get("serviceLocations") or {}
    if not isinstance(locations, Mapping):
        _error("invalid-state", "サービスの配置リージョンの配備出力が不正です。")
    for key in service_ids:
        expected_location = ai_account_location(configuration, key) if key in AI_ACCOUNT_KEYS else configuration["location"]
        if locations.get(key) != expected_location or not re.fullmatch(r"[a-z][a-z0-9]+", locations[key]):
            _error("invalid-state", "サービスの実配置region codeが配備記録と環境設定で一致しません。")
    regional_archives = {storage_prefix + archive["name"]: (archive["location"], audit_collector_containers(key))
                         for key, archive in extra_archives.items()}
    document_archive = storage_prefix + audit_storage_account_name(
        configuration["resourceStem"], "collectDocumentIntelligence", document_region=configuration["documentIntelligenceLocation"])
    regional_archives[document_archive] = (configuration["documentIntelligenceLocation"],
                                          audit_collector_containers("collectDocumentIntelligence"))
    return {"storage": storage, "policyIds": policy_ids, "serviceIds": service_ids,
            "locations": locations, "regionalArchives": regional_archives}


def _wait_absent(transport: Transport, resource_id: str, api: str, *,
                 max_checks: int, wait_seconds: float, sleep: Callable[[float], None]) -> None:
    """削除要求後に読取を続け、404になるまで対象が消えたとは報告しない。"""
    for attempt in range(max_checks):
        response = _request(transport, "GET", resource_id, api)
        if response["statusCode"] == 404:
            return
        _expect_read(response, resource_id)
        if attempt + 1 < max_checks:
            sleep(wait_seconds)
    _error("cleanup-pending", "削除要求後も資源が残っています。撤去完了とは判定していません。同じ対象の確認を再実行してください。", resource_id)


def _options(max_checks: int, wait_seconds: float) -> None:
    """削除確認の回数と待機時間を検査し、有限の確認処理にする。"""
    if (isinstance(max_checks, bool) or not isinstance(max_checks, int) or not 1 <= max_checks <= 300
        or isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float))
        or not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 60):
        _error("invalid-options", "撤去確認の回数・間隔が不正です。")


def _purge_header(response: dict, name: str, tombstone_id: str) -> str | None:
    """操作URLや署名を表示せず、重複のないHTTPヘッダーだけを読む。"""
    headers = response.get("headers", {})
    if not isinstance(headers, Mapping):
        _error("invalid-purge-response", "完全削除の応答ヘッダーを確認できません。", tombstone_id)
    values = [value for key, value in headers.items() if isinstance(key, str) and key.casefold() == name]
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
        _error("invalid-purge-response", "完全削除の応答ヘッダーが不正です。", tombstone_id)
    return values[0]


def _purge_target(response: dict, tombstone_id: str) -> tuple[str | None, bool]:
    """同じサブスクリプション・Key Vault・リージョンの操作URLだけをメモリー内で追跡する。"""
    asynchronous = _purge_header(response, "azure-asyncoperation", tombstone_id)
    target = asynchronous if asynchronous is not None else _purge_header(response, "location", tombstone_id)
    if target is None:
        return None, False
    try:
        if (len(target) > 8192 or any(ord(char) <= 32 or ord(char) == 127 for char in target)
            or "#" in target or "\\" in target):
            raise ValueError()
        parsed = urlsplit(target)
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        query = dict(pairs)
        # purgeの対象IDは呼出前に所有照合済み。別リージョンや任意資源のURLへ広げない。
        prefix = "/".join(tombstone_id.split("/")[:7])
        # Key VaultのoperationResultsにはサービス署名が付く。値は保存・表示しない。
        allowed_query = {"api-version", "t", "c", "s", "h"}
        if (parsed.scheme != "https" or parsed.netloc.lower() not in ("management.azure.com", "management.azure.com:443")
            or not re.fullmatch(re.escape(prefix) + r"/(?:operationResults|operationStatuses|operations)/[A-Za-z0-9_-]{1,2048}", parsed.path, re.IGNORECASE)
            or len(query) != len(pairs) or set(query) - allowed_query or query.get("api-version") != API["keyVault"]):
            raise ValueError()
    except (ValueError, TypeError):
        _error("invalid-purge-operation", "完全削除の完了確認URLが今回の所有範囲・API契約と一致しません。", tombstone_id)
    return target, asynchronous is not None


def _purge_delay(response: dict, tombstone_id: str, default: float) -> float:
    """ARMのRetry-After秒数を短縮せず、未対応の指示では停止する。"""
    value = _purge_header(response, "retry-after", tombstone_id)
    if value is None:
        return default
    digits = value.strip(" \t")
    if not re.fullmatch(r"[0-9]+", digits):
        _error("invalid-purge-retry-after", "完全削除の待機間隔を確認できません。", tombstone_id)
    digits = digits.lstrip("0") or "0"
    # 巨大な整数を変換せず、有限の待機予算より長い指示として扱う。
    return max(default, float(int(digits))) if len(digits) <= 4 else math.inf


def _wait_purge(transport: Transport, tombstone_id: str, response: dict, *,
                timeout_seconds: float, sleep: Callable[[float], None],
                monotonic: Callable[[], float]) -> None:
    """Key Vaultのpurge要求は再送せず、操作完了と最後の正確な墓標404を有限に確認する。

    ARM async契約: https://learn.microsoft.com/azure/azure-resource-manager/management/async-operations
    操作結果が失効した404も、墓標404の代わりには使わない。署名付きURLを例外や結果へ含めない。
    """
    target, asynchronous = _purge_target(response, tombstone_id)
    deadline = monotonic() + timeout_seconds
    delay = _purge_delay(response, tombstone_id, 5 if target or response["statusCode"] == 202 else 0)
    # 壁時計とは別に読取回数も制限する。遅いHTTP要求の終了後に次の要求を始めない。
    for _ in range(180):
        if delay >= deadline - monotonic():
            break
        remaining_delay = delay
        while remaining_delay > 0:
            remaining_budget = deadline - monotonic()
            if remaining_budget <= 0:
                break
            interval = min(remaining_delay, 60, remaining_budget)
            sleep(interval)
            remaining_delay -= interval
        if monotonic() >= deadline:
            break
        observed = _request(transport, "GET", tombstone_id, API["keyVault"], path=target)
        if target is not None:
            status = observed["body"].get("status")
            if status in ("Failed", "Canceled", "Cancelled"):
                _error("purge-operation-failed", "完全削除の非同期操作が正常終了しませんでした。", tombstone_id)
            if observed["statusCode"] == 404 or status == "Succeeded" or (
                not asynchronous and observed["statusCode"] in (200, 204) and status is None
            ):
                target = None
                delay = _purge_delay(observed, tombstone_id, 0)
                continue
            if (observed["statusCode"] not in (200, 202) or
                (asynchronous and (not isinstance(status, str) or not status))):
                _error("invalid-purge-response", "完全削除の非同期状態を確認できません。", tombstone_id)
        else:
            deleted = _expect_read(observed, tombstone_id)
            if deleted is None:
                return
            if not _same(deleted.get("id"), tombstone_id):
                _error("tombstone-mismatch", "完全削除の確認対象が今回の墓標と一致しません。", tombstone_id)
        delay = _purge_delay(observed, tombstone_id, 5)
    _error("cleanup-pending", "完全削除の確認が待機上限に達しました。要求は再送していません。操作と墓標の現在状態を確認してください。", tombstone_id)


def _model_page_path(value: Any, collection_id: str) -> str:
    """今回のFoundryだけを指す一覧の継続URLか確認し、別ホスト・別範囲への追跡を拒否する。"""
    try:
        if not isinstance(value, str) or not value:
            raise ValueError()
        parsed = urlsplit(value)
        if (parsed.fragment or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.scheme not in ("", "https") or parsed.netloc and parsed.hostname != "management.azure.com"
            or not _same(parsed.path, collection_id)
            or parse_qs(parsed.query).get("api-version") != [AI_ACCOUNT_API]):
            raise ValueError()
        return parsed.path + "?" + parsed.query
    except (ValueError, AttributeError):
        _error("model-list-unverified", "対象Foundryのモデル一覧の継続先を検証できません。", collection_id)


def owned_model_deployments(transport: Transport, account_id: str) -> list[dict]:
    """Foundryの全ページからモデル配備を読み、対象外IDや循環する継続URLを拒否する。"""
    collection_id = account_id + "/deployments"
    next_page = collection_id + "?api-version=" + AI_ACCOUNT_API
    visited, deployments = set(), []
    while next_page:
        path = _model_page_path(next_page, collection_id)
        if path in visited:
            _error("model-list-unverified", "モデル一覧の継続先が循環しています。", collection_id)
        visited.add(path)
        page = _expect_read(_request(transport, "GET", collection_id, AI_ACCOUNT_API, path=path), collection_id)
        if page is None or not isinstance(page.get("value"), list):
            _error("model-list-unverified", "対象Foundryのモデル一覧を取得できません。", collection_id)
        for model in page["value"]:
            resource_id = model.get("id") if isinstance(model, Mapping) else None
            parts = _parts(resource_id)
            if (len(parts) != 10 or not _same("/" + "/".join(parts[:8]), account_id)
                or parts[8].lower() != "deployments" or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", parts[9])
                or not _same(model.get("name"), parts[9])
                or str(model.get("type", "")).lower() != "microsoft.cognitiveservices/accounts/deployments"
                or resource_id.lower() in {value["id"].lower() for value in deployments}):
                _error("model-owner-mismatch", "モデル一覧に対象Foundry以外または不明な資源が含まれるため削除しません。", collection_id)
            deployments.append(model)
        next_page = page.get("nextLink")
        if next_page is not None and not isinstance(next_page, str):
            _error("model-list-unverified", "モデル一覧の継続先を確認できません。", collection_id)
    return deployments


def _model_inventory(transport: Transport, account_id: str) -> list[str]:
    return [model["id"] for model in owned_model_deployments(transport, account_id)]


def _delete_models_first(configuration: dict, current: dict, transport: Transport, *,
                         max_checks: int, wait_seconds: float, sleep: Callable[[float], None]) -> dict:
    """すべての所有Foundryを照合し、親が存在する間にモデル配備を削除する。

    モデルの割当を残したまま親だけを消すと利用枠の確認が難しくなる。
    配備削除の確認とクォータ返却の確認は同じではないため、結果で明確に分ける。
    """
    # A partly deployed Core may have created an account that its checkpoint does not record yet.
    recorded = {current["serviceIds"][key].casefold() for key in AI_ACCOUNT_KEYS
                if key in current["serviceIds"]}
    for expected in ai_account_ids(configuration).values():
        if expected.casefold() not in recorded:
            account = _expect_read(_request(transport, "GET", expected, AI_ACCOUNT_API), expected)
            if account is not None:
                _error("foundry-not-recorded", "配備記録にないAIアカウントが残っているため撤去しません。", expected)

    results, inventories = {}, {}
    for key in AI_ACCOUNT_KEYS:
        account_id = current["serviceIds"].get(key)
        if account_id is None:
            continue
        account = _expect_read(_request(transport, "GET", account_id, API[key]), account_id)
        if account is not None:
            tags = account.get("tags") or {}
            kind = "FormRecognizer" if key == DOCUMENT_ACCOUNT_KEY else "AIServices"
            if (not _same(account.get("id"), account_id)
                or str(account.get("type", "")).lower() != "microsoft.cognitiveservices/accounts"
                or not same_azure_location(account.get("location"), ai_account_location(configuration, key))
                or account.get("kind") != kind or not isinstance(tags, Mapping)
                or tags.get("azd-product") != configuration["productName"] or tags.get("azd-env-name") != configuration["environmentName"]):
                _error("model-owner-mismatch", "対象AIアカウントのID・種類・region・環境タグを確認できないため撤去しません。", account_id)
        if key == DOCUMENT_ACCOUNT_KEY:
            continue
        results[key] = {"status": "account-already-absent", "accountId": account_id,
                        "modelDeletionVerified": False, "quotaReleaseVerified": False,
                        "quotaStatus": "not-read", "deployments": []}
        if account is None:
            continue
        # すべての親と一覧を先に確認し、別アカウントの異常で部分削除しない。
        inventories[key] = _model_inventory(transport, account_id)
    for key, deployments in inventories.items():
        result = results[key]
        account_id = result["accountId"]
        for resource_id in deployments:
            _request(transport, "DELETE", resource_id, API[key])
            _wait_absent(transport, resource_id, API[key], max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
            result["deployments"].append({"resourceId": resource_id, "status": "absent", "httpStatus": 404})
        for attempt in range(max_checks):
            if not _model_inventory(transport, account_id):
                result.update(status="models-absent", modelDeletionVerified=True)
                break
            if attempt + 1 < max_checks:
                sleep(wait_seconds)
        else:
            _error("model-cleanup-pending", "Foundryのモデル一覧に資源が残っています。本体・RGの削除へ進まず同じ対象の撤去を再確認してください。", account_id)
    if len(results) == 1:
        return next(iter(results.values()))
    verified = bool(results) and all(item["modelDeletionVerified"] for item in results.values())
    summary = {"status": "models-absent" if verified else "account-already-absent" if results else "not-deployed",
               "modelDeletionVerified": verified, "quotaReleaseVerified": False, "quotaStatus": "not-read",
               "deployments": [row for item in results.values() for row in item["deployments"]]}
    if results:
        summary["accounts"] = results
    return summary


def _credential_provider_ids(configuration: dict, apim_id: str) -> list[str]:
    """設定した provider 名だけを、所有照合済み APIM の完全な子 ID にする。

    他 APIM や未設定 provider を探索して削除しない。下流 OAuth の grant や Entra
    アプリはこの処理の対象外であり、provider の削除とは別に管理する。
    """
    from .credential_pools import physical_providers
    providers = physical_providers(configuration)
    if not isinstance(providers, list):
        _error("credential-provider-config-invalid", "撤去するOAuth providerの設定を確認できません。", apim_id)
    names = []
    for provider in providers:
        name = provider.get("name") if isinstance(provider, Mapping) else None
        if not isinstance(name, str) or not API_NAME.fullmatch(name) or name.casefold() in names:
            _error("credential-provider-config-invalid", "撤去するOAuth provider名が不正または重複しています。", apim_id)
        names.append(name.casefold())
    return [apim_id + "/authorizationProviders/" + provider["name"] for provider in providers]


def _credential_provider_identity(provider_id: str, provider: Mapping) -> dict:
    """所有対象を照合し、再確認に使う公開識別項目だけを取り出す。

    clientSecret・token・任意の応答はコピーせず、既知の項目だけをメモリー内で
    比較する。この比較用辞書を削除結果やエラーメッセージへ出力しない。
    """
    if (not isinstance(provider.get("id"), str) or provider["id"].casefold() != provider_id.casefold()
        or not isinstance(provider.get("name"), str)
        or provider["name"].casefold() != provider_id.rsplit("/", 1)[-1].casefold()
        or str(provider.get("type", "")).casefold() != "microsoft.apimanagement/service/authorizationproviders"):
        _error("credential-provider-owner-mismatch", "OAuth providerのID・種類・名前が対象APIMと一致しません。", provider_id)
    properties = provider.get("properties", {})
    if not isinstance(properties, Mapping):
        _error("credential-provider-metadata-invalid", "OAuth providerの公開識別情報を確認できません。", provider_id)
    result = {}
    grant = "oauth2.grantTypes." + FIC_GRANT
    federation = "oauth2.federatedIdentityCredentialsProperties"
    for path in ("identityProvider", "oauth2.redirectUrl", grant + ".clientId", grant + ".tenantId",
                 grant + ".resourceUri", federation + ".issuer", federation + ".subject", federation + ".audience"):
        current: Any = properties
        for part in path.split("."):
            if not isinstance(current, Mapping):
                _error("credential-provider-metadata-invalid", "OAuth providerの公開識別情報の構造が不正です。", provider_id)
            if part not in current:
                break
            current = current[part]
        else:
            if current is not None and not isinstance(current, str):
                _error("credential-provider-metadata-invalid", "OAuth providerの公開識別情報の形式が不正です。", provider_id)
            result[path] = current
    return result


def _credential_provider_etag(response: dict, provider_id: str) -> str | None:
    """有効なETagを優先し、不正・重複ヘッダーと未提供を区別する。"""
    headers = response["headers"]
    if not isinstance(headers, Mapping):
        _error("credential-provider-etag-missing", "OAuth providerのETagヘッダー形式を確認できません。", provider_id)
    matches = [value for key, value in headers.items() if str(key).casefold() == "etag"]
    if not matches:
        return None
    etag = matches[0]
    if (len(matches) != 1 or not isinstance(etag, str)
        or not re.fullmatch(r'(?:W/)?"[^"\r\n\x00-\x1f\x7f]+"', etag)
        or etag in ('"*"', 'W/"*"') or len(etag) > 8192):
        _error("credential-provider-etag-missing", "OAuth providerのETagが不正または重複しているため削除しません。", provider_id)
    return etag


def _credential_child_identity(resource_id: str, resource: Mapping, kind: str) -> dict:
    """子のID・種類・名前と公開識別項目を照合し、秘密を含まない比較値だけ残す。"""
    expected_type = "microsoft.apimanagement/service/authorizationproviders/authorizations"
    if kind == "accessPolicies":
        expected_type += "/accesspolicies"
    # APIM の access policy は、実際の一覧・個別 GET の両方で種類名の末尾に
    # 「/」を一つ付けることがあります。既知のこの表記だけを受け入れ、ID・名前・
    # 親の所有照合は省略しません。任意の末尾削除や別の種類への置換は行いません。
    accepted_types = {expected_type}
    if kind == "accessPolicies":
        accepted_types.add(expected_type + "/")
    if (not isinstance(resource.get("id"), str) or resource["id"].casefold() != resource_id.casefold()
        or not isinstance(resource.get("name"), str)
        or resource["name"].casefold() != resource_id.rsplit("/", 1)[-1].casefold()
        or str(resource.get("type", "")).casefold() not in accepted_types):
        _error("credential-child-owner-mismatch", "OAuth接続または接続権限のID・種類・名前が所有対象と一致しません。", resource_id)
    properties = resource.get("properties", {})
    if not isinstance(properties, Mapping):
        _error("credential-child-metadata-invalid", "OAuth接続または接続権限の公開情報を確認できません。", resource_id)
    keys = ("objectId", "tenantId") if kind == "accessPolicies" else ("authorizationType", "oauth2grantType")
    identity = {}
    for key in keys:
        if key in properties:
            if properties[key] is not None and not isinstance(properties[key], str):
                _error("credential-child-metadata-invalid", "OAuth接続または接続権限の公開情報の形式が不正です。", resource_id)
            identity[key] = properties[key]
    return identity


def _credential_collection_page(value: str, collection_id: str, api_version: str, *, unfiltered: bool = False) -> str:
    """継続URLを同じARMホスト・同じ子一覧・同じAPI版に限定する。"""
    try:
        if (not isinstance(value, str) or not value
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
            raise ValueError()
        parsed = urlsplit(value)
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        if (parsed.fragment or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.scheme not in ("", "https")
            or parsed.netloc and parsed.hostname != "management.azure.com"
            or parsed.scheme and not parsed.netloc
            or parsed.path.casefold() != collection_id.casefold()
            or query.get("api-version") != [api_version]
            or unfiltered and (set(query) - {"api-version", "$skip", "$top", "$skiptoken", "$skipToken"}
                               or any(len(values) != 1 for values in query.values()))):
            # 一覧からの消失を証明するとき、継続先へfilter等が追加されて対象が
            # 除外されないようにする。ページ送り用の値だけを引き継ぐ。
            raise ValueError()
        return parsed.path + "?" + parsed.query
    except (ValueError, AttributeError):
        _error("credential-child-list-unverified", "OAuth接続または接続権限の一覧の継続先を検証できません。", collection_id)


def _credential_child_inventory(parent_id: str, kind: str, transport: Transport) -> list[str]:
    """所有APIM/provider配下の一覧を全ページ読み、直下の正確な子IDだけ返す。

    authorizationProvidersの一覧にも同じホスト・API版・親IDの制約を使う。
    一覧で別provider・別RGのIDを受け取っても、そのIDへ照会や削除を広げない。
    初期一覧だけでなく削除後にも使い、新しい子が残った状態で親を消さない。
    親を200で所有確認した後の一覧404は、空配列へ読み替えず検証不能として止める。
    """
    collection_id = parent_id + "/" + kind
    version = API["apim"] if kind == "accessPolicies" else PROVIDER_API
    page_path = collection_id + "?api-version=" + version
    visited, seen, result = set(), set(), []
    while page_path:
        path = _credential_collection_page(page_path, collection_id, version, unfiltered=kind == "authorizationProviders")
        if path in visited or len(visited) >= 1000:
            _error("credential-child-list-unverified", "OAuth接続または接続権限の一覧が循環または過大です。", collection_id)
        visited.add(path)
        page = _expect_read(_request(transport, "GET", collection_id, version, path=path), collection_id)
        if page is None or not isinstance(page.get("value"), list):
            _error("credential-child-list-unverified", "OAuth接続または接続権限の一覧を確認できません。", collection_id)
        for child in page["value"]:
            child_id = child.get("id") if isinstance(child, Mapping) else None
            prefix = collection_id + "/"
            if (not isinstance(child_id, str) or not child_id.casefold().startswith(prefix.casefold())
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}", child_id[len(prefix):])
                or child_id.casefold() in seen):
                _error("credential-child-owner-mismatch", "OAuth接続または接続権限の一覧に対象外・重複の資源が含まれています。", collection_id)
            if kind == "authorizationProviders":
                _credential_provider_identity(child_id, child)
            else:
                _credential_child_identity(child_id, child, kind)
            seen.add(child_id.casefold())
            result.append(child_id)
        page_path = page.get("nextLink")
        # Authorization 一覧の公式例は、最後のページに nextLink:"" を返します。
        # 未指定・null・空文字だけを終端にし、空白や非文字列を空扱いしません。
        if page_path == "":
            page_path = None
        if page_path is not None and not isinstance(page_path, str):
            _error("credential-child-list-unverified", "OAuth接続または接続権限の一覧の継続先が不正です。", collection_id)
    return result


def _credential_child_snapshot(resource_id: str, kind: str, transport: Transport) -> dict:
    """一覧に載る子を個別GETし、最初の削除前に所有情報とETagを確認する。"""
    version = API["apim"] if kind == "accessPolicies" else PROVIDER_API
    response = _request(transport, "GET", resource_id, version)
    resource = _expect_read(response, resource_id)
    if resource is None:
        _error("credential-child-read-unverified", "一覧に載るOAuth接続または接続権限を個別に確認できません。", resource_id)
    return {"id": resource_id, "kind": kind,
            "identity": _credential_child_identity(resource_id, resource, kind),
            "etag": _credential_provider_etag(response, resource_id)}


def _delete_credential_entity(entity: dict, transport: Transport, *, refresh: bool,
                              max_checks: int, wait_seconds: float,
                              sleep: Callable[[float], None]) -> dict:
    """所有確認済みの一資源だけをIf-Match付きで削除し、実際の確認結果を返す。

    接続・権限はGET404が必須。providerの同期削除で個別GETだけが残る場合は、
    所有不変と全ページ一覧での消失を確認し、親の削除確認を要する中間結果にする。

    子を削除すると親のETagも変わり得るため、子のある親は削除直前に再取得する。
    ETagを返さない実サービスでも、公開識別項目を再照合した後だけ、公式APIが
    認めるIf-Match:*を使う。同時更新を版で保護できない点は結果へ明記する。
    """
    resource_id, etag = entity["id"], entity["etag"]
    version = API["apim"] if entity["kind"] == "accessPolicies" else PROVIDER_API
    concurrency = {}
    if entity["kind"] == "provider":
        # 中断したdownを再開すると、既に一覧から消えたproviderの個別GETだけが
        # 200を返す場合がある。再DELETEでサービスの遷移を繰り返さない。
        apim_id = resource_id.rsplit("/", 2)[0]
        listed = _credential_child_inventory(apim_id, "authorizationProviders", transport)
        if resource_id.casefold() not in {item.casefold() for item in listed}:
            read = _request(transport, "GET", resource_id, version)
            resource = _expect_read(read, resource_id)
            if resource is None:
                return {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
                        "deletionVerified": True, "deleteRequested": False}
            identity = _credential_provider_identity(resource_id, resource)
            if any(key not in identity or identity[key] != value for key, value in entity["identity"].items()):
                _error("credential-provider-metadata-changed", "一覧から消えたOAuth providerの公開識別情報が変わったためAPIMを削除しません。", resource_id)
            return {"resourceId": resource_id, "status": "list-absent-individual-get-unresolved",
                    "httpStatus": 200, "individualGetStatus": 200, "deletionVerified": False,
                    "listAbsenceVerified": True, "identityRevalidated": True,
                    "parentDeletionRequired": True, "deleteRequested": False}
    if refresh or etag is None:
        response = _request(transport, "GET", resource_id, version)
        resource = _expect_read(response, resource_id)
        if resource is None:
            return {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
                    "deletionVerified": True, "deleteRequested": False}
        identity = (_credential_provider_identity(resource_id, resource) if entity["kind"] == "provider"
                    else _credential_child_identity(resource_id, resource, entity["kind"]))
        if any(key not in identity or identity[key] != value for key, value in entity["identity"].items()):
            _error("credential-provider-metadata-changed" if entity["kind"] == "provider" else "credential-child-metadata-changed",
                   "OAuth資源の公開識別情報が再確認時に変わったため削除しません。", resource_id)
        etag = _credential_provider_etag(response, resource_id)
        concurrency = {"identityRevalidated": True, "versionPreconditionApplied": etag is not None,
                       "ifMatchMode": "etag-after-refresh" if etag is not None else "documented-wildcard-missing-etag"}
    response = _request(transport, "DELETE", resource_id, version, headers={"If-Match": etag if etag is not None else "*"})
    if response["statusCode"] not in (200, 202, 204, 404):
        _error("credential-provider-delete-unverified", "OAuth資源の削除要求を確認できません。", resource_id)
    if entity["kind"] == "provider":
        # providerの公式DELETEは200/204が同期成功。202は完了とは扱わず、
        # 接続・権限と同じ404確認や親APIM削除へ勝手に進めない。
        if response["statusCode"] == 202:
            _error("credential-provider-delete-unverified", "OAuth providerの同期削除を確認できないためAPIMを削除しません。", resource_id)
        if response["statusCode"] in (200, 204):
            read = _request(transport, "GET", resource_id, version)
            resource = _expect_read(read, resource_id)
            if resource is not None:
                # 実サービスではDELETE成功後に一覧から消えても、個別GETだけが
                # 元のproviderを200で返すことがある。キャッシュとは断定しない。
                # ID・種類・名前と公開設定を再照合し、別資源への変更なら停止する。
                identity = _credential_provider_identity(resource_id, resource)
                if any(key not in identity or identity[key] != value for key, value in entity["identity"].items()):
                    _error("credential-provider-metadata-changed", "削除後のOAuth providerの公開識別情報が変わったためAPIMを削除しません。", resource_id)
                apim_id = resource_id.rsplit("/", 2)[0]
                listed = _credential_child_inventory(apim_id, "authorizationProviders", transport)
                if resource_id.casefold() in {item.casefold() for item in listed}:
                    _error("cleanup-pending", "同期削除後もOAuth provider一覧に対象が残るためAPIMを削除しません。", resource_id)
                # これは個別GET404の証明ではない。所有APIMの削除へ進むための
                # 中間記録に留め、親のGET404確認後にだけ親の削除確認を追記する。
                return {"resourceId": resource_id, "status": "list-absent-individual-get-unresolved",
                        "httpStatus": 200, "individualGetStatus": 200,
                        "deleteHttpStatus": response["statusCode"], "deletionVerified": False,
                        "listAbsenceVerified": True, "identityRevalidatedAfterDelete": True,
                        "parentDeletionRequired": True, "deleteRequested": True, **concurrency}
            return {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
                    "deletionVerified": True, "deleteRequested": True, **concurrency}
    # 本人接続とaccess policyは、一覧が空でも必ず個別GET404を確認する。
    _wait_absent(transport, resource_id, version, max_checks=max_checks,
                 wait_seconds=wait_seconds, sleep=sleep)
    return {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
            "deletionVerified": True, "deleteRequested": True, **concurrency}


def _delete_credential_providers(provider_ids: list[str], transport: Transport, *,
                                 max_checks: int, wait_seconds: float,
                                 sleep: Callable[[float], None]) -> list[dict]:
    """接続権限→本人接続→providerの順で削除し、各確認結果を分けて残す。

    接続権限・本人接続はGET404を確認してから次へ進む。providerは同期削除と一覧不在を
    確認できても個別GET200が残れば未解消と記録し、親APIMの削除へ引き渡す。

    全providerと全ての子一覧を変更前に照合する。削除の途中で不明な応答・競合・
    残存があれば親APIMの削除へ進まない。一覧や比較に秘密値を残さず、結果には
    対象ID・不在確認・同時更新保護の有無だけを記録する。
    公開APIで消失を確認できても、Microsoft内部credential-store accountの解放や
    同名再構築までは保証しない。下流OAuth同意やEntraアプリ自体は操作しない。
    https://learn.microsoft.com/rest/api/apimanagement/authorization-access-policy/delete
    https://learn.microsoft.com/rest/api/apimanagement/authorization/delete
    https://learn.microsoft.com/rest/api/apimanagement/authorization-provider/delete
    """
    pending, results = [], []
    for provider_id in provider_ids:
        response = _request(transport, "GET", provider_id, PROVIDER_API)
        provider = _expect_read(response, provider_id)
        if provider is None:
            results.append({"resourceId": provider_id, "status": "absent", "httpStatus": 404,
                            "deletionVerified": True, "deleteRequested": False})
            continue
        entry = {"id": provider_id, "kind": "provider",
                 "identity": _credential_provider_identity(provider_id, provider),
                 "etag": _credential_provider_etag(response, provider_id), "authorizations": []}
        for authorization_id in _credential_child_inventory(provider_id, "authorizations", transport):
            authorization = _credential_child_snapshot(authorization_id, "authorizations", transport)
            authorization["accessPolicies"] = [_credential_child_snapshot(policy_id, "accessPolicies", transport)
                for policy_id in _credential_child_inventory(authorization_id, "accessPolicies", transport)]
            entry["authorizations"].append(authorization)
        pending.append(entry)
    for provider in pending:
        authorization_results = []
        for authorization in provider["authorizations"]:
            policy_results = [_delete_credential_entity(policy, transport, refresh=False,
                max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
                for policy in authorization["accessPolicies"]]
            if _credential_child_inventory(authorization["id"], "accessPolicies", transport):
                _error("credential-children-remain", "OAuth接続権限が残るため本人接続・provider・APIMを削除しません。", authorization["id"])
            result = _delete_credential_entity(authorization, transport, refresh=bool(policy_results),
                max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
            result.update(accessPolicies=policy_results, childrenDeletionVerified=True)
            authorization_results.append(result)
        if _credential_child_inventory(provider["id"], "authorizations", transport):
            _error("credential-children-remain", "OAuth本人接続が残るためprovider・APIMを削除しません。", provider["id"])
        result = _delete_credential_entity(provider, transport, refresh=bool(authorization_results),
            max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
        result.update(authorizations=authorization_results, childrenDeletionVerified=True,
                      internalAccountReleaseVerified=False)
        results.append(result)
    return results


def _resource_group_inventory(group_id: str, transport: Transport) -> set[str] | None:
    """azdと同じRG資源一覧を全ページ読み、別RG・型違い・絞り込みを拒否する。

    個別GET404の直後でも、ARMのRG一覧に古い資源が残る場合がある。azdは
    この一覧を使ってpurge対象の詳細を読むため、先行削除したAPIMが消えるまで確認する。
    RG自身の404を別に確認できた場合だけNoneを返し、一覧404を空配列とは呼ばない。
    """
    collection = group_id + "/resources"
    path = collection + "?api-version=" + API["resources"]
    visited, found = set(), set()
    while path:
        try:
            parsed = urlsplit(path)
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            if (not isinstance(path, str) or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or parsed.fragment or parsed.username or parsed.password or parsed.port not in (None, 443)
                or parsed.scheme not in ("", "https") or parsed.scheme and not parsed.netloc
                or parsed.netloc and parsed.hostname != "management.azure.com"
                or parsed.path.casefold() != collection.casefold()
                or query.get("api-version") != [API["resources"]]
                or set(query) - {"api-version", "$skiptoken", "$skip", "$top"}
                or any(len(values) != 1 for values in query.values())):
                raise ValueError()
            request_path = parsed.path + "?" + parsed.query
        except (TypeError, ValueError, AttributeError):
            _error("resource-inventory-unverified", "RG資源一覧の継続先が対象RG・ARMホスト・API版と一致しません。", group_id)
        if request_path in visited or len(visited) >= 1000:
            _error("resource-inventory-unverified", "RG資源一覧が循環または過大です。", group_id)
        visited.add(request_path)
        response = _request(transport, "GET", collection, API["resources"], path=request_path)
        if response["statusCode"] == 404:
            if _request(transport, "GET", group_id, API["groups"])["statusCode"] == 404:
                return None
            _error("resource-inventory-unverified", "RGが存在するのに資源一覧を確認できません。", group_id)
        page = _expect_read(response, collection)
        if not isinstance(page.get("value"), list):
            _error("resource-inventory-unverified", "RG資源一覧の形式を確認できません。", group_id)
        for item in page["value"]:
            resource_id = item.get("id") if isinstance(item, Mapping) else None
            if (not isinstance(resource_id, str) or not resource_id.casefold().startswith((group_id + "/providers/").casefold())
                or any(c in resource_id for c in ("%", "?", "#", "\\"))
                or any(ord(c) < 32 or ord(c) == 127 for c in resource_id)):
                _error("resource-inventory-owner-mismatch", "RG資源一覧に対象外または不正なIDがあります。", group_id)
            parts = _parts(resource_id)
            last_provider = max(i for i, part in enumerate(parts) if part.casefold() == "providers")
            tail = parts[last_provider + 1:]
            expected_type = "/".join([tail[0], *tail[1::2]]) if len(tail) >= 3 and len(tail) % 2 == 1 else ""
            if (not expected_type or str(item.get("type", "")).casefold() != expected_type.casefold()
                or resource_id.casefold() in found):
                _error("resource-inventory-owner-mismatch", "RG資源一覧の種類・IDまたは重複を確認できません。", group_id)
            found.add(resource_id.casefold())
        path = page.get("nextLink")
        if path == "":
            path = None
        if path is not None and (not isinstance(path, str) or not path):
            _error("resource-inventory-unverified", "RG資源一覧の継続先の形式が不正です。", group_id)
    return found


def _wait_resource_inventory_absent(configuration: dict, resource_id: str, transport: Transport, *,
                                    max_checks: int, wait_seconds: float,
                                    sleep: Callable[[float], None]) -> dict:
    """個別404を偽装せず、同じsvc RGの一覧からもexact APIM IDが消えるまで待つ。"""
    group_id = _rg_id(configuration, "svc")
    for attempt in range(max_checks):
        inventory = _resource_group_inventory(group_id, transport)
        if inventory is None or resource_id.casefold() not in inventory:
            return {"resourceGroupId": group_id, "apiVersion": API["resources"],
                    "targetAbsenceVerified": True, "listReadVerified": inventory is not None,
                    "resourceGroupAbsentVerified": inventory is None}
        if attempt + 1 < max_checks:
            sleep(wait_seconds)
    _error("resource-inventory-pending", "個別GET404後もRG一覧にAPIMが残るためazdへ引き渡しません。", resource_id)


def _management_resource_owner(resource_id: str, resource: Mapping, expected_type: str,
                               configuration: dict) -> None:
    """管理VM/NICの完全ID・名前・種類・region・所有タグを、削除の直前にも確認する。"""
    tags = resource.get("tags")
    if (not isinstance(resource.get("id"), str) or resource["id"].casefold() != resource_id.casefold()
        or str(resource.get("name", "")).casefold() != resource_id.rsplit("/", 1)[-1].casefold()
        or str(resource.get("type", "")).casefold() != expected_type.casefold()
        or str(resource.get("location", "")).replace(" ", "").casefold() != configuration["location"].casefold()
        or not isinstance(tags, Mapping) or tags.get("azd-product") != configuration["productName"]
        or tags.get("azd-env-name") != configuration["environmentName"]):
        _error("management-owner-mismatch", "管理VMまたはNICの所有ID・種類・region・タグが一致しません。", resource_id)


def _management_snapshot(configuration: dict, targets: dict, transport: Transport) -> dict:
    """VMと専用NICの実参照を照合する。他のNIC・disk・subnetへ削除を広げない。"""
    vm = _expect_read(_request(transport, "GET", targets["vmId"], API["compute"]), targets["vmId"])
    nic = _expect_read(_request(transport, "GET", targets["nicId"], API["network"]), targets["nicId"])
    record = targets["record"]
    if not record and (vm is not None or nic is not None):
        _error("management-state-missing", "管理VM/NICが存在しますが、今回の配備出力を確認できないため削除しません。", targets["vmId"])
    if vm is not None:
        _management_resource_owner(targets["vmId"], vm, "Microsoft.Compute/virtualMachines", configuration)
        properties = vm.get("properties")
        identity = vm.get("identity")
        if (not isinstance(properties, Mapping) or not isinstance(identity, Mapping)
            or not isinstance(properties.get("networkProfile"), Mapping)
            or not isinstance(properties.get("storageProfile"), Mapping)
            or not isinstance(properties["storageProfile"].get("osDisk"), Mapping)):
            _error("management-binding-mismatch", "管理VMのNIC・disk・IDの公開情報を確認できません。", targets["vmId"])
        interfaces = properties["networkProfile"].get("networkInterfaces")
        disk = properties["storageProfile"]["osDisk"]
        # Azure DNSの証明書更新では、システムIDと事前作成したDNS用IDを併用します。
        # Bicepと同じ条件で割り当て先を照合し、共有のDNS用IDは削除対象に含めません。
        certificate = configuration["certificate"]
        dns_identity = (certificate.get("azureDnsManagedIdentityResourceId")
                        if certificate["mode"] == "dnsPlugin" and certificate.get("plugin") == "Azure" else None)
        expected_user_ids = {dns_identity.casefold()} if dns_identity else set()
        expected_types = {"systemassigned", "userassigned"} if dns_identity else {"systemassigned"}
        identity_type = identity.get("type")
        identity_types = [part.strip().casefold() for part in identity_type.split(",")] if isinstance(identity_type, str) else []
        user_ids = identity.get("userAssignedIdentities")
        if user_ids is None:
            user_ids = {}
        identity_matches = (set(identity_types) == expected_types and len(identity_types) == len(expected_types)
                            and isinstance(user_ids, Mapping)
                            and all(isinstance(key, str) and isinstance(value, Mapping) for key, value in user_ids.items())
                            and len(user_ids) == len(expected_user_ids)
                            and {key.casefold() for key in user_ids} == expected_user_ids)
        if (not isinstance(interfaces, list) or len(interfaces) != 1 or not isinstance(interfaces[0], Mapping)
            or not _same(interfaces[0].get("id"), targets["nicId"])
            or not isinstance(interfaces[0].get("properties"), Mapping)
            or interfaces[0]["properties"].get("deleteOption") != "Delete"
            or not isinstance(disk.get("managedDisk"), Mapping)
            or not _same(disk["managedDisk"].get("id"), record["osDiskId"])
            or disk.get("deleteOption") != "Delete" or properties.get("storageProfile", {}).get("dataDisks", []) != []
            or not identity_matches or not _same(identity.get("principalId"), record["principalId"])):
            _error("management-binding-mismatch", "管理VMの専用NIC・OS disk・マネージドIDが配備記録と一致しません。", targets["vmId"])
    if nic is not None:
        _management_resource_owner(targets["nicId"], nic, "Microsoft.Network/networkInterfaces", configuration)
        properties = nic.get("properties")
        if not isinstance(properties, Mapping):
            _error("management-binding-mismatch", "管理NICの公開接続情報を確認できません。", targets["nicId"])
        interfaces = properties.get("ipConfigurations")
        attached = properties.get("virtualMachine")
        if (not isinstance(interfaces, list) or len(interfaces) != 1 or not isinstance(interfaces[0], Mapping)
            or not isinstance(interfaces[0].get("properties"), Mapping)
            or not isinstance(interfaces[0]["properties"].get("subnet"), Mapping)
            or not _same(interfaces[0]["properties"]["subnet"].get("id"), targets["subnetId"])
            or interfaces[0]["properties"].get("publicIPAddress") is not None
            or attached is not None and (not isinstance(attached, Mapping) or not _same(attached.get("id"), targets["vmId"]))):
            _error("management-binding-mismatch", "管理NICが別のVM・subnet・公開IPを参照しているため削除しません。", targets["nicId"])
    return {"vm": vm, "nic": nic}


def _validate_management_record(record: Any, targets: dict) -> None:
    """保存出力も成功済みmodule出力も、同じ固定IDとprincipalの条件で照合する。"""
    if (not isinstance(record, Mapping) or record and (not _same(record.get("id"), targets["vmId"])
        or not _same(record.get("name"), targets["vmId"].rsplit("/", 1)[-1])
        or not _same(record.get("nicId"), targets["nicId"]) or not _same(record.get("osDiskId"), targets["diskId"]))):
        _error("management-state-mismatch", "管理VM・NIC・OS diskの配備出力が今回の命名とmaint RGに一致しません。", targets["vmId"])
    if record:
        try:
            if not UUID(record.get("principalId")).int:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            _error("management-state-mismatch", "管理VMの配備出力に有効なマネージドIDがありません。", targets["vmId"])


def _management_preflight(configuration: dict, state: Mapping, transport: Transport) -> dict:
    """他の資源を一つも変更する前に、配備出力の全IDと管理VM/NICを照合する。

    本体の途中失敗では、管理VMのmoduleだけ成功していてもmainの出力が保存されない。
    その場合だけ同じmaint RGの正確なmoduleを読み、成功した実出力をメモリーへ回復する。
    保存済みの出力が不正な場合は置き換えず停止し、別の配備を探索することもしない。
    """
    group = _rg_id(configuration, "maint")
    stem = configuration["resourceStem"]
    targets = {
        "vmId": group + "/providers/Microsoft.Compute/virtualMachines/vm-" + stem + "-management",
        "nicId": group + "/providers/Microsoft.Network/networkInterfaces/nic-" + stem + "-management",
        "diskId": group + "/providers/Microsoft.Compute/disks/osdisk-" + stem + "-management",
        "subnetId": subnet_resource_id(configuration, "management"),
    }
    outputs = state.get("outputs", {})
    record = outputs.get("managementVm", {}) if isinstance(outputs, Mapping) else None
    _validate_management_record(record, targets)
    targets.update(record=record, recordSource="saved-output" if record else "not-created")
    if not record:
        # 名前だけでは削除しない。まず実在を読み、両方404ならmodule回復も不要。
        vm = _expect_read(_request(transport, "GET", targets["vmId"], API["compute"]), targets["vmId"])
        nic = _expect_read(_request(transport, "GET", targets["nicId"], API["network"]), targets["nicId"])
        if vm is None and nic is None:
            return targets
        module_id = group + "/providers/Microsoft.Resources/deployments/" + stem + "-management"
        module = _expect_read(_request(transport, "GET", module_id, API["deployments"]), module_id)
        properties = module.get("properties", {}) if isinstance(module, Mapping) else {}
        module_outputs = properties.get("outputs", {}) if isinstance(properties, Mapping) else {}
        output = module_outputs.get("managementVm", {}) if isinstance(module_outputs, Mapping) else {}
        if (not isinstance(module, Mapping) or not _same(module.get("id"), module_id)
            or module.get("name") != stem + "-management"
            or str(module.get("type", "")).casefold() != "microsoft.resources/deployments"
            or not isinstance(properties, Mapping) or properties.get("provisioningState") != "Succeeded"
            or not isinstance(output, Mapping) or str(output.get("type", "")).casefold() != "object"
            or not isinstance(output.get("value"), Mapping) or not output["value"]):
            _error("management-output-unverified", "今回の管理VM moduleの成功と実出力を確認できないため削除しません。", module_id)
        record = output["value"]
        _validate_management_record(record, targets)
        targets.update(record=record, recordSource="management-deployment-output", recordSourceId=module_id)
    _management_snapshot(configuration, targets, transport)
    return targets


def _delete_management_before_network(configuration: dict, targets: dict, transport: Transport, *,
                                      max_checks: int, wait_seconds: float,
                                      sleep: Callable[[float], None]) -> dict:
    """VM→専用NICを先に回収し、azdのRG削除順にかかわらずNWを削除できるようにする。"""
    current = _management_snapshot(configuration, targets, transport)
    vm_requested = False
    if current["vm"] is not None:
        if str(current["vm"].get("properties", {}).get("provisioningState", "")).casefold() != "deleting":
            _request(transport, "DELETE", targets["vmId"], API["compute"])
            vm_requested = True
        _wait_absent(transport, targets["vmId"], API["compute"], max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    # deleteOption:DeleteでNICも消えるのが通常。残っているときだけ、同じ専用NICを
    # 所有・接続先から再検査する。VMの404を確認する前にNICを削除しない。
    current = _management_snapshot(configuration, targets, transport)
    if current["vm"] is not None:
        _error("cleanup-pending", "管理VMの不存在を再確認できないためNICを削除しません。", targets["vmId"])
    nic = current["nic"]
    nic_requested = False
    if nic is not None:
        if str(nic.get("properties", {}).get("provisioningState", "")).casefold() != "deleting":
            _request(transport, "DELETE", targets["nicId"], API["network"])
            nic_requested = True
        _wait_absent(transport, targets["nicId"], API["network"], max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    return {"vm": {"resourceId": targets["vmId"], "status": "absent", "httpStatus": 404, "deleteRequested": vm_requested},
            "nic": {"resourceId": targets["nicId"], "status": "absent", "httpStatus": 404, "deleteRequested": nic_requested},
            "crossResourceGroupSubnetReferenceRemoved": True,
            "recordSource": targets["recordSource"],
            **({"recordSourceId": targets["recordSourceId"]} if "recordSourceId" in targets else {})}


def _validate_portal_record(record: Any, targets: dict, configuration: dict) -> None:
    """Portalの保存出力を、サービスRGに配置するCA・CAEの固定IDと照合する。"""
    if not isinstance(record, Mapping):
        _error("portal-state-mismatch", "Portalの配備出力を確認できません。", targets["applicationId"])
    if not record:
        return
    expected = {
        "applicationId": targets["applicationId"], "applicationName": "ca-" + configuration["resourceStem"] + "-portal",
        "environmentId": targets["environmentId"], "environmentName": "cae-" + configuration["resourceStem"],
        "resourceGroup": configuration["resourceGroupNames"]["svc"],
        "applicationResourceGroup": configuration["resourceGroupNames"]["svc"],
        "environmentResourceGroup": configuration["resourceGroupNames"]["svc"],
    }
    if any(not _same(record.get(key), value) for key, value in expected.items()):
        _error("portal-state-mismatch", "PortalのCA・CAEの配備出力が今回の命名とsvc RGに一致しません。", targets["applicationId"])


def _portal_resource_owner(configuration: dict, targets: dict, kind: str, resource: Mapping) -> None:
    """CA・CAEの所有情報と接続先を照合し、別環境へ削除を広げない。"""
    resource_id = targets[kind + "Id"]
    expected_type = "Microsoft.App/containerApps" if kind == "application" else "Microsoft.App/managedEnvironments"
    tags = resource.get("tags")
    if (not _same(resource.get("id"), resource_id)
        or not _same(resource.get("name"), resource_id.rsplit("/", 1)[-1])
        or str(resource.get("type", "")).casefold() != expected_type.casefold()
        or str(resource.get("location", "")).replace(" ", "").casefold() != configuration["location"].casefold()
        or not isinstance(tags, Mapping) or tags.get("azd-product") != configuration["productName"]
        or tags.get("azd-env-name") != configuration["environmentName"]
        or (targets.get('purpose') is not None and tags.get('purpose') != targets['purpose'])):
        _error("portal-owner-mismatch", "PortalのID・名前・種類・region・所有タグが一致しません。", resource_id)
    properties = resource.get("properties")
    if not isinstance(properties, Mapping):
        _error("portal-binding-mismatch", "Portalの接続先情報を確認できません。", resource_id)
    if kind == "application":
        # ARMの返却に含まれる環境参照をすべて照合し、今回のCAEに属するCAを削除します。
        references = [properties[key] for key in ("managedEnvironmentId", "environmentId")
                      if key in properties and properties[key] not in (None, "")]
        matches = (all(_same(value, targets["environmentId"]) for value in references)
                   and (bool(references) or _incomplete_app_resource(properties)))
    else:
        network = properties.get("vnetConfiguration")
        subnet = network.get("infrastructureSubnetId") if isinstance(network, Mapping) else None
        matches = (_same(subnet, targets["subnetId"]) or
                   (network is None or isinstance(network, Mapping) and subnet in (None, ""))
                   and _incomplete_app_resource(properties))
    if not matches:
        _error("portal-binding-mismatch", "PortalのCA→CAE、またはCAE→ACA subnetの参照が今回の配備先と一致しません。", resource_id)
    if kind == 'environment' and targets.get('infrastructureFrozen'):
        observed = {'environmentId': targets['environmentId'], 'applicationInfrastructure': []}
        _capture_application_infrastructure(configuration, observed, resource)
        recorded = {item['resourceGroupId'].casefold() for item in targets['applicationInfrastructure']}
        if any(item['resourceGroupId'].casefold() not in recorded for item in observed['applicationInfrastructure']):
            _error('application-infrastructure-changed',
                   'CAEの管理ネットワークRGが事前確認後に変わりました。記録を更新してから撤去を再実行してください。', resource_id)


def _portal_snapshot(configuration: dict, targets: dict, transport: Transport) -> dict:
    """CAとCAEを読み、存在する資源の所有情報・実接続先を照合する。"""
    current = {}
    for kind in ("application", "environment"):
        resource_id = targets[kind + "Id"]
        resource = _expect_read(_request(transport, "GET", resource_id, API["containerApps"]), resource_id)
        if resource is not None:
            _portal_resource_owner(configuration, targets, kind, resource)
        current[kind] = resource
    return current


def _application_infrastructure(configuration: dict, inventory: Any) -> list[dict]:
    """CAEの管理RGを読取対象として検証する。設定した5RGや別サブスクは認めない。"""
    code = 'application-infrastructure-state-mismatch'
    if not isinstance(inventory, list):
        _error(code, 'Container Appsの管理ネットワーク記録が配列ではありません。')
    environment_prefix = (_rg_id(configuration, 'svc')
                          + '/providers/Microsoft.App/managedEnvironments/cae-' + configuration['resourceStem'])
    environments = {(environment_prefix + suffix).casefold(): environment_prefix + suffix
                    for suffix in ('', '-certificate', '-broker', '-audit', '-audit-index', '-firewall-ca', '-mail')}
    own_groups = {_rg_id(configuration, kind).casefold() for kind in ('id', 'nw', 'monitor', 'svc', 'maint')}
    result, seen = [], {}
    for item in inventory:
        if not isinstance(item, Mapping) or set(item) != {'environmentId', 'resourceGroupId'}:
            _error(code, 'Container Appsの管理ネットワーク記録の項目を確認できません。')
        group_id = item['resourceGroupId']
        try:
            parts = _parts(group_id)
        except CleanupError:
            _error(code, 'Container Appsの管理RGのResource IDが不正です。')
        identity = item['environmentId']
        environment_id = environments.get(identity.casefold()) if isinstance(identity, str) else None
        if (not environment_id
                or len(parts) != 4 or parts[0].casefold() != 'subscriptions'
                or not _same(parts[1], configuration['subscriptionId']) or parts[2].casefold() != 'resourcegroups'
                or not re.fullmatch(r'[\w().-]{1,90}', parts[3]) or parts[3].endswith('.')
                or group_id.casefold() != f"/subscriptions/{configuration['subscriptionId']}/resourceGroups/{parts[3]}".casefold()
                or group_id.casefold() in own_groups):
            _error(code, 'Container Appsの管理RGが今回のCAE・サブスクの外部管理RGに一致しません。')
        canonical = {'environmentId': environments[item['environmentId'].casefold()],
                     'resourceGroupId': f"/subscriptions/{configuration['subscriptionId']}/resourceGroups/{parts[3]}"}
        group_key = canonical['resourceGroupId'].casefold()
        if group_key in seen and seen[group_key] != environment_id:
            _error(code, '異なるCAEで同じ管理ネットワークRGが記録されています。', group_id)
        if group_key not in seen:
            result.append(canonical)
            seen[group_key] = environment_id
    return result


def _capture_application_infrastructure(configuration: dict, targets: dict, environment: dict | None) -> None:
    """所有・接続先を照合したCAEから管理RG名だけを保存し、消滅後の再実行へ残す。"""
    if environment is None:
        return
    name = environment['properties'].get('infrastructureResourceGroup')
    if name in (None, ''):
        return
    if not isinstance(name, str) or '/' in name:
        _error('application-infrastructure-state-mismatch', 'Container Appsの管理RG名が不正です。')
    item = {'environmentId': targets['environmentId'],
            'resourceGroupId': f"/subscriptions/{configuration['subscriptionId']}/resourceGroups/{name}"}
    targets['applicationInfrastructure'] = _application_infrastructure(
        configuration, [*targets['applicationInfrastructure'], item])


def _portal_preflight(configuration: dict, state: Mapping, transport: Transport) -> dict:
    """他の資源を変更する前に、Portalの所有・CA→CAE→subnetの接続を確認する。

    保存出力を検証し、なければ同じsvc RGの正確なPortal module出力を参照する。
    部分構築で出力が無くても実資源の所有・接続先を確認する。不正な保存出力は拒否する。
    """
    group = _rg_id(configuration, "svc")
    stem = configuration["resourceStem"]
    targets = {
        "applicationId": group + "/providers/Microsoft.App/containerApps/ca-" + stem + "-portal",
        "environmentId": group + "/providers/Microsoft.App/managedEnvironments/cae-" + stem,
        "subnetId": subnet_resource_id(configuration, "portal"),
        "applicationInfrastructure": _application_infrastructure(configuration, state.get('applicationInfrastructure', [])),
    }
    outputs = state.get("outputs", {})
    record = outputs.get("portal", {}) if isinstance(outputs, Mapping) else None
    _validate_portal_record(record, targets, configuration)
    targets.update(record=record, recordSource="saved-output" if record else "not-created")
    if not record:
        current = {kind: _expect_read(_request(transport, "GET", targets[kind + "Id"], API["containerApps"]), targets[kind + "Id"])
                   for kind in ("application", "environment")}
        resources_absent = all(resource is None for resource in current.values())
        module_id = group + "/providers/Microsoft.Resources/deployments/" + stem + "-portal"
        module = _expect_read(_request(transport, "GET", module_id, API["deployments"]), module_id)
        properties = module.get("properties", {}) if isinstance(module, Mapping) else {}
        module_outputs = properties.get("outputs", {}) if isinstance(properties, Mapping) else {}
        output = module_outputs.get("platform", {}) if isinstance(module_outputs, Mapping) else {}
        verified_module = (isinstance(module, Mapping) and _same(module.get("id"), module_id)
            and module.get("name") == stem + "-portal"
            and str(module.get("type", "")).casefold() == "microsoft.resources/deployments"
            and isinstance(properties, Mapping) and properties.get("provisioningState") == "Succeeded"
            and isinstance(output, Mapping) and str(output.get("type", "")).casefold() == "object"
            and isinstance(output.get("value"), Mapping) and bool(output["value"]))
        if not verified_module:
            if resources_absent:
                return targets
            # 任意の資源探索へ広げない。今回の固定ID・所有タグ・実接続先で
            # 部分構築を照合し、成功出力がまだ無い環境も撤去できるようにする。
            for kind, resource in current.items():
                if resource is not None:
                    _portal_resource_owner(configuration, targets, kind, resource)
            _capture_application_infrastructure(configuration, targets, current['environment'])
            targets.update(recordSource="verified-current-resources")
            return targets
        # 前の撤去でCA・CAEが消え、subnet参照だけが解除待ちの場合も、成功した
        # module出力を回復して同じsubnetの確認から再開します。
        record = output["value"]
        _validate_portal_record(record, targets, configuration)
        targets.update(record=record, recordSource="portal-deployment-output", recordSourceId=module_id)
    current = _portal_snapshot(configuration, targets, transport)
    _capture_application_infrastructure(configuration, targets, current['environment'])
    return targets


def _broker_preflight(configuration: dict, state: Mapping, portal: dict, transport: Transport) -> dict:
    """専用CAEの固定ID・配備記録・実subnetを照合する。"""
    targets = {
        'environmentId': portal['environmentId'] + '-broker',
        'subnetId': subnet_resource_id(configuration, 'broker'),
        'applicationInfrastructure': portal['applicationInfrastructure'],
    }
    outputs = state.get('outputs', {})
    if not isinstance(outputs, Mapping):
        _error('credential-state-mismatch', 'Gatewayの配備出力形式を確認できません。')
    record = outputs.get('brokerPlatform')
    foundation = outputs.get('gatewayFoundation')
    expected_name = 'cae-' + configuration['resourceStem'] + '-broker'
    if record is not None and (not isinstance(record, Mapping) or record and (
            not _same(record.get('environmentId'), targets['environmentId'])
            or not _same(record.get('environmentName'), expected_name)
            or not _same(record.get('infrastructureSubnetId'), targets['subnetId']))):
        _error('credential-state-mismatch', 'Broker専用CAEの配備記録が今回の固定ID・subnetに一致しません。')
    if isinstance(foundation, Mapping) and any(key in foundation for key in ('brokerEnvironmentId', 'brokerEnvironmentName', 'brokerSubnetId')):
        if (not _same(foundation.get('brokerEnvironmentId'), targets['environmentId'])
                or not _same(foundation.get('brokerEnvironmentName'), expected_name)
                or not _same(foundation.get('brokerSubnetId'), targets['subnetId'])):
            _error('credential-state-mismatch', 'GatewayのBroker専用CAEとsubnetが今回の固定IDに一致しません。')
    environment = _read_dedicated_environment(configuration, targets, transport)
    _capture_application_infrastructure(configuration, targets, environment)
    portal['applicationInfrastructure'] = targets['applicationInfrastructure']
    portal['credentialEnvironmentId'] = targets['environmentId']
    return targets


def _read_dedicated_environment(configuration: dict, targets: dict, transport: Transport) -> dict | None:
    resource_id = targets['environmentId']
    resource = _expect_read(_request(transport, 'GET', resource_id, targets.get('environmentApi', API['containerApps'])), resource_id)
    if resource is not None:
        _portal_resource_owner(configuration, targets, 'environment', resource)
    return resource


def _wait_portal_absent(configuration: dict, targets: dict, kind: str, transport: Transport, *,
                        max_checks: int, wait_seconds: float, sleep: Callable[[float], None]) -> None:
    """非同期削除中も所有・接続先を照合し、同じCAまたはCAEの404を有限回待つ。"""
    resource_id = targets[kind + "Id"]
    api = targets.get('environmentApi', API['containerApps']) if kind == 'environment' else API['containerApps']
    for attempt in range(max_checks):
        resource = _expect_read(_request(transport, "GET", resource_id, api), resource_id)
        if resource is None:
            return
        _portal_resource_owner(configuration, targets, kind, resource)
        if attempt + 1 < max_checks:
            sleep(wait_seconds)
    _error("cleanup-pending", "Portalの非同期削除が完了していません。同じ環境の撤去処理を再実行して状態を確認してください。", resource_id)


def _wait_portal_subnet_released(targets: dict, transport: Transport, *, max_checks: int,
                                wait_seconds: float, sleep: Callable[[float], None]) -> dict:
    """CAE削除後の管理ネットワークの片付けを待ち、ACA subnetの参照解除を確認する。"""
    resource_id = targets["subnetId"]
    reference_names = ("ipConfigurations", "serviceAssociationLinks", "resourceNavigationLinks", "ipConfigurationProfiles")
    for attempt in range(max_checks):
        subnet = _expect_read(_request(transport, "GET", resource_id, API["network"]), resource_id)
        if subnet is None:
            return {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
                    **dict.fromkeys(reference_names, 0)}
        properties = subnet.get("properties")
        if not _same(subnet.get("id"), resource_id) or not isinstance(properties, Mapping):
            _error("portal-binding-mismatch", "ACA subnetのID・参照情報を確認できません。", resource_id)
        references = {key: properties.get(key, []) for key in reference_names}
        if any(not isinstance(values, list) or any(not isinstance(value, Mapping)
                   or not isinstance(value.get("id"), str) or not value["id"].startswith("/") for value in values)
               for values in references.values()):
            _error("portal-binding-mismatch", "ACA subnetのIP参照・サービス関連付けを確認できません。", resource_id)
        if not any(references.values()):
            return {"resourceId": resource_id, "status": "released", "httpStatus": 200,
                    **dict.fromkeys(reference_names, 0)}
        if attempt + 1 < max_checks:
            sleep(wait_seconds)
    _error("portal-subnet-release-pending", "CAEの削除後もACA subnetにIP参照またはサービス関連付けが残っています。解除完了を確認してから撤去処理を再実行してください。", resource_id)


def _delete_portal_before_network(configuration: dict, targets: dict, transport: Transport, *,
                                  max_checks: int, wait_seconds: float,
                                  sleep: Callable[[float], None], state: Mapping | None = None) -> dict:
    """ジョブと補助アプリ、Portal、CAE、subnetの順で解放してazdのNW削除へ渡す。"""
    children = _delete_app_children(configuration, targets, state or {}, transport,
        max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    current = _portal_snapshot(configuration, targets, transport)
    result = {"recordSource": targets["recordSource"],
              "children": children,
              "applicationInfrastructure": targets['applicationInfrastructure'],
              **({"recordSourceId": targets["recordSourceId"]} if "recordSourceId" in targets else {})}
    for kind in ("application", "environment"):
        # CAの不存在を確認してからCAEの削除へ進む。削除直前にも接続先を再検査する。
        if kind == "environment":
            current = _portal_snapshot(configuration, targets, transport)
            if current["application"] is not None:
                _error("cleanup-pending", "PortalのCAが残っているためCAEの削除へ進めません。", targets["applicationId"])
            if (_credential_apps_preflight(configuration, state or {}, transport, targets['credentialEnvironmentId'])
                    or _portal_children_preflight(configuration, targets, transport)):
                _error('cleanup-pending', '今回のCAEに属するアプリまたはジョブが再出現しています。', targets['environmentId'])
        resource = current[kind]
        provisioning_state = str(resource.get("properties", {}).get("provisioningState", "")).casefold() if resource is not None else ""
        already_deleting = (resource is not None and
            (provisioning_state == "deleting" or kind == "environment" and provisioning_state == "scheduledfordelete"))
        if resource is not None:
            if not already_deleting:
                _request(transport, "DELETE", targets[kind + "Id"], API["containerApps"])
            _wait_portal_absent(configuration, targets, kind, transport,
                max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
        result[kind] = {"resourceId": targets[kind + "Id"], "status": "absent", "httpStatus": 404,
                        "deleteRequested": resource is not None and not already_deleting, "alreadyDeleting": already_deleting}
    # 出力のない部分構築の再実行でも、既に消えたCAEが残した参照を見落とさない。
    result["subnet"] = _wait_portal_subnet_released(targets, transport,
        max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    broker = targets['broker']
    broker['infrastructureFrozen'] = True
    # 所有する子が再出現していないことと、CAEの実subnetを削除直前に照合します。
    if _credential_apps_preflight(configuration, state or {}, transport, targets['credentialEnvironmentId']):
        _error('cleanup-pending', 'Brokerのアプリまたはジョブが再出現しています。', broker['environmentId'])
    environment = _read_dedicated_environment(configuration, broker, transport)
    deleting = (environment is not None and str(environment['properties'].get('provisioningState', '')).casefold()
                in ('deleting', 'scheduledfordelete'))
    if environment is not None:
        if not deleting:
            _request(transport, 'DELETE', broker['environmentId'], API['containerApps'])
        _wait_portal_absent(configuration, broker, 'environment', transport,
            max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    result['brokerEnvironment'] = {
        'resourceId': broker['environmentId'], 'status': 'absent', 'httpStatus': 404,
        'deleteRequested': environment is not None and not deleting, 'alreadyDeleting': deleting,
        'subnet': _wait_portal_subnet_released(broker, transport,
            max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep),
    }
    result["crossResourceGroupSubnetReferenceRemoved"] = True
    return result


def _apim_deleting(configuration: dict, resource_id: str, service: Mapping) -> bool:
    """初回と再試行の両方でAPIMの所有を照合し、削除中かだけを返す。"""
    tags = service.get("tags") or {}
    location = str(service.get("location", "")).replace(" ", "").lower()
    if (not _same(service.get("id"), resource_id)
        or not _same(service.get("name"), resource_id.rsplit("/", 1)[-1])
        or str(service.get("type", "")).lower() != "microsoft.apimanagement/service"
        or location != configuration["location"].lower()
        or not isinstance(tags, Mapping)
        or tags.get("azd-product") != configuration["productName"]
        or tags.get("azd-env-name") != configuration["environmentName"]):
        _error("apim-owner-mismatch", "APIMのID・種類・region・所有タグを確認できないため削除しません。", resource_id)
    properties = service.get("properties")
    return (isinstance(properties, Mapping)
            and str(properties.get("provisioningState", "")).lower() == "deleting")


def _delete_apim_before_network(configuration: dict, current: dict, transport: Transport, *,
                                max_checks: int, wait_seconds: float,
                                sleep: Callable[[float], None]) -> dict:
    """今回のAPIMだけを先に削除し、NW側のsubnetを使い終えたことを確認する。

    azd 1.33の通常のSubscription配備では、RGを依存順に並べ替えず1個ずつ
    削除する。NWのRGが先になると、svcのAPIMが使うsubnetを削除できない。
    そのためモデルの先行削除後に、配備記録と実際の所有情報が一致する
    APIMだけを削除する。設定済みCM providerがあれば、その配下の接続・access policy
    を含めて先に回収する。VNetの設定変更や別APIMの探索・削除は行わない。
    202は受付であり完了ではない。正確な同一IDのGET404を待ってから戻る。
    前回の待機期限後に再実行して既にDeletingなら、削除要求を重ねず待つ。

    根拠: https://github.com/Azure/azure-dev/blob/azure-dev-cli_1.33.0/cli/azd/pkg/azapi/standard_deployments.go#L514
    https://learn.microsoft.com/en-us/azure/virtual-network/virtual-network-manage-subnet#delete-a-subnet
    """
    resource_id = current["serviceIds"].get("apim")
    if resource_id is None:
        return {"status": "not-deployed", "apimDeletionVerified": False,
                "deleteRequested": False, "alreadyDeleting": False}
    expected = (_rg_id(configuration, "svc")
                + "/providers/Microsoft.ApiManagement/service/")
    if (not isinstance(resource_id, str) or not resource_id.casefold().startswith(expected.casefold())
            or not apim_name_matches(configuration, resource_id[len(expected):])):
        _error("apim-owner-mismatch", "APIMの削除先が今回の命名・配置先と一致しません。", resource_id)
    provider_ids = _credential_provider_ids(configuration, resource_id)
    service = _expect_read(_request(transport, "GET", resource_id, API["apim"]), resource_id)
    if service is None:
        result = {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
                  "apimDeletionVerified": True, "deleteRequested": False, "alreadyDeleting": False}
        result["resourceInventory"] = _wait_resource_inventory_absent(configuration, resource_id, transport,
            max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
        if provider_ids:
            result["credentialProviders"] = [{"resourceId": provider_id, "status": "parent-absent",
                "deletionVerified": False, "parentDeletionVerified": True, "deleteRequested": False} for provider_id in provider_ids]
        return result
    already_deleting = _apim_deleting(configuration, resource_id, service)
    # 所有照合はDeletingでも省略しない。明確に削除中と読めた場合だけ再DELETEを
    # 避ける。Creating/Failedや状態未返却の部分構築は、通常どおり削除を要求する。
    provider_results = []
    if not already_deleting:
        provider_results = _delete_credential_providers(provider_ids, transport, max_checks=max_checks,
            wait_seconds=wait_seconds, sleep=sleep)
    pending_delete, delete_requested, locked = already_deleting, False, 0
    # ServiceLockedはDELETEが拒否された場合だけ再試行する。CM掃除は繰り返さず、
    # 既存のGET回数・待機間隔の枠内で所有を再確認する。受付後やDeleting後はGETのみ。
    for attempt in range(max_checks):
        was_locked = False
        if not pending_delete:
            response = _request(transport, "DELETE", resource_id, API["apim"],
                                allow_apim_service_locked=True)
            delete_requested = True
            was_locked = response["statusCode"] == 409
            if was_locked:
                locked += 1
                sleep(wait_seconds)
            else:
                pending_delete = True
        service = _expect_read(_request(transport, "GET", resource_id, API["apim"]), resource_id)
        if service is None:
            break
        pending_delete = _apim_deleting(configuration, resource_id, service) or pending_delete
        if not was_locked and attempt + 1 < max_checks:
            sleep(wait_seconds)
    else:
        if not pending_delete:
            _error("apim-service-locked", "APIMのServiceLockedが待機期限内に解消しません。現在状態を確認して再開してください。", resource_id)
        _error("cleanup-pending", "APIMの削除完了を待機期限内に確認できません。現在状態を確認して再開してください。", resource_id)
    result = {"resourceId": resource_id, "status": "absent", "httpStatus": 404,
              "apimDeletionVerified": True, "deleteRequested": delete_requested,
              "alreadyDeleting": already_deleting}
    if locked:
        result["serviceLockedResponses"] = locked
    result["resourceInventory"] = _wait_resource_inventory_absent(configuration, resource_id, transport,
        max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    for provider in provider_results:
        if provider.get("parentDeletionRequired"):
            # 親APIMの404とprovider自身の404は別の観測。後者を成功へ書き換えない。
            provider["parentDeletionVerified"] = True
    if provider_ids:
        # 前の down で親が削除中なら、利用不能な子へ変更を追加しない。子の個別回収を
        # 確認した記録にはせず、今回確認できた親 GET404 と分けて残す。
        result["credentialProviders"] = provider_results if not already_deleting else [
            {"resourceId": provider_id, "status": "not-verified-parent-deleting", "deletionVerified": False,
             "parentDeletionVerified": True, "deleteRequested": False} for provider_id in provider_ids]
    return result


def _incomplete_app_resource(properties):
    """失敗・中断・削除中だけ、まだ設定が返らない部分構築として認める。"""
    return str(properties.get("provisioningState", "")).casefold() in {
        "failed", "canceled", "cancelled", "deleting",
    }


def _app_resource_owner(configuration, resource_id, environment_id, resource, *, code, purpose=None):
    """同じ環境の固定CA/ジョブだけを認め、矛盾する環境参照を一つも許さない。"""
    kind = resource_id.split('/')[-2]
    tags, properties = resource.get('tags'), resource.get('properties')
    if (not _same(resource.get('id'), resource_id)
            or not _same(resource.get('name'), resource_id.rsplit('/', 1)[-1])
            or str(resource.get('type', '')).casefold() != ('Microsoft.App/' + kind).casefold()
            or str(resource.get('location', '')).replace(' ', '').casefold() != configuration['location'].casefold()
            or not isinstance(tags, Mapping) or tags.get('azd-product') != configuration['productName']
            or tags.get('azd-env-name') != configuration['environmentName']
            or (purpose is not None and tags.get('purpose') != purpose)
            or not isinstance(properties, Mapping)):
        _error(code, 'アプリまたはジョブのID・種類・region・所有タグを確認できません。', resource_id)
    references = [properties[key] for key in ('environmentId', 'managedEnvironmentId')
                  if properties.get(key) not in (None, '')]
    if (any(not _same(value, environment_id) for value in references)
            or not references and not _incomplete_app_resource(properties)):
        _error(code, 'アプリまたはジョブが今回の割り当て先CAEを参照していません。', resource_id)


def _credential_apps_preflight(configuration, state, transport, environment):
    """保存出力の有無にかかわらず、固定したGatewayのCA・ジョブを照合する。"""
    outputs = state.get("outputs", {})
    if not isinstance(outputs, Mapping):
        _error('credential-state-mismatch', 'Gatewayの配備出力形式を確認できません。')
    record = outputs.get("credentialBroker")
    foundation = outputs.get("gatewayFoundation")
    service_group = configuration["resourceGroupNames"]["svc"]
    prefix = f"/subscriptions/{configuration['subscriptionId']}/resourceGroups/{service_group}/providers/Microsoft.App/"
    names = resource_names(configuration)
    # Gatewayの配備成否や保存出力に依存せず、対象は同じ環境の固定名に限定します。
    if record is not None and (not isinstance(record, Mapping)
            or record and (record.get("applicationName") != names['application']
            or record.get("resourceGroup") != service_group)):
        _error("credential-state-mismatch", "認証窓口の配備記録が今回の環境と一致しません。")
    if foundation is not None and (not isinstance(foundation, Mapping)
            or foundation and (foundation.get("resourceGroup") != service_group
            or foundation.get("apimName") != apim_name(configuration)
            or foundation.get("brokerEnvironmentName") != environment.rsplit('/', 1)[-1])):
        _error("credential-state-mismatch", "Gatewayの共通基盤が今回の環境と一致しません。")
    targets = [("jobs", names['reconcileJob']), ("jobs", names['schemaJob']),
               ("containerApps", names['application'])]
    result = []
    for kind, name in targets:
        resource_id = prefix + kind + "/" + name
        resource = _expect_read(_request(transport, "GET", resource_id, API["containerApps"]), resource_id)
        if resource is None:
            continue
        _app_resource_owner(configuration, resource_id, environment, resource, code='credential-owner-mismatch')
        result.append(resource_id)
    return result


def _portal_children_preflight(configuration, targets, transport):
    """PortalのSQL初期化ジョブを、共用CAEより先に解放する。"""
    prefix = _rg_id(configuration, 'svc') + '/providers/Microsoft.App/'
    resource_id = prefix + 'jobs/' + portal_resource_names(configuration)['schemaJob']
    resource = _expect_read(_request(transport, 'GET', resource_id, API['containerApps']), resource_id)
    if resource is None:
        return []
    _app_resource_owner(configuration, resource_id, targets['environmentId'], resource, code='portal-owner-mismatch')
    return [resource_id]


def _delete_app_children(configuration, targets, state, transport, *, max_checks, wait_seconds, sleep):
    """削除直前と待機中も所有を照合し、全ての既知の子が404になるまで待つ。"""
    result = []
    credential_environment = targets['credentialEnvironmentId']
    credential = _credential_apps_preflight(configuration, state, transport, credential_environment)
    portal = _portal_children_preflight(configuration, targets, transport)
    for resource_id in [*credential, *portal]:
        code = 'credential-owner-mismatch' if resource_id in credential else 'portal-owner-mismatch'
        environment = credential_environment if resource_id in credential else targets['environmentId']
        resource = _expect_read(_request(transport, 'GET', resource_id, API['containerApps']), resource_id)
        if resource is None:
            continue
        _app_resource_owner(configuration, resource_id, environment, resource, code=code)
        deleting = str(resource['properties'].get('provisioningState', '')).casefold() == 'deleting'
        if not deleting:
            _request(transport, 'DELETE', resource_id, API['containerApps'])
        for attempt in range(max_checks):
            remaining = _expect_read(_request(transport, 'GET', resource_id, API['containerApps']), resource_id)
            if remaining is None:
                break
            _app_resource_owner(configuration, resource_id, environment, remaining, code=code)
            if attempt + 1 < max_checks:
                sleep(wait_seconds)
        else:
            _error('cleanup-pending', '対象CAEを使うアプリまたはジョブの削除が完了していません。', resource_id)
        result.append({'resourceId': resource_id, 'status': 'absent', 'httpStatus': 404,
                       'deleteRequested': not deleting, 'alreadyDeleting': deleting})
    # 先に404だったIDや、削除確認後に再出現したIDもCAE削除前に検出する。
    if (_credential_apps_preflight(configuration, state, transport, credential_environment)
            or _portal_children_preflight(configuration, targets, transport)):
        _error('cleanup-pending', '対象CAEに属するアプリまたはジョブが再出現しています。')
    return result


def _certificate_job_resources(configuration, targets, transport):
    result = []
    for resource_id in targets['jobIds']:
        resource = _expect_read(_request(transport, 'GET', resource_id, API['containerApps']), resource_id)
        if resource is not None:
            _app_resource_owner(configuration, resource_id, targets['environmentId'], resource,
                                code='certificate-job-owner-mismatch', purpose=targets.get('purpose'))
            if targets.get('notification'):
                _verify_notification_job(configuration, resource_id, resource)
            result.append((resource_id, resource))
    return result


def _certificate_environment_preflight(configuration, state, transport, *, firewall_ca=False):
    """部分構築時も固定IDと実ネットワークを確認してから専用CAEを扱う。"""
    stem, service_group = configuration['resourceStem'], _rg_id(configuration, 'svc')
    subnet_role = 'inspection' if firewall_ca else 'acme'
    recorded = None if firewall_ca else state.get('outputs', {}).get('certificateBootstrap')
    if subnet_role not in configuration['network']['subnetPrefixes'] and not recorded:
        return None
    component = 'firewall-ca' if firewall_ca else 'certificate'
    job_prefix = f'caj-{stem}'
    job_names = [f'{job_prefix}-tls', f'{job_prefix}-auth-cert']
    if firewall_ca:
        job_names = []
        for role in ('bootstrap', 'scheduler', 'issuer', 'applier'):
            full_name = f'{job_prefix}-ca-{role}'
            job_names.append(full_name if len(full_name) <= 31 else f'{job_prefix}-{role}')
    targets = {
        'environmentId': service_group + f'/providers/Microsoft.App/managedEnvironments/cae-{stem}-{component}',
        'subnetId': subnet_resource_id(configuration, subnet_role),
        'jobIds': [service_group + '/providers/Microsoft.App/jobs/' + name for name in job_names],
        'applicationInfrastructure': _application_infrastructure(configuration, state.get('applicationInfrastructure', [])),
    }
    if firewall_ca:
        targets.update(purpose=FIREWALL_CA_PURPOSE, environmentApi=API['firewallCaEnvironment'])
    if recorded and not _same(recorded.get('environmentId'), targets['environmentId']):
        _error('certificate-environment-mismatch', '証明書用CAEの配備記録が今回の環境と一致しません。')
    identifier = targets['environmentId']
    resource = _expect_read(_request(transport, 'GET', identifier, targets.get('environmentApi', API['containerApps'])), identifier)
    if resource is not None:
        _portal_resource_owner(configuration, targets, 'environment', resource)
    _capture_application_infrastructure(configuration, targets, resource)
    _certificate_job_resources(configuration, targets, transport)
    return targets


def _delete_environment_jobs(configuration, targets, transport, *, max_checks, wait_seconds, sleep):
    """共有CAE内のジョブは指定したものだけを削除して、再出現がないことを確認する。"""
    jobs = []
    for resource_id, resource in _certificate_job_resources(configuration, targets, transport):
        if str(resource['properties'].get('provisioningState', '')).casefold() != 'deleting':
            _request(transport, 'DELETE', resource_id, API['containerApps'])
        for attempt in range(max_checks):
            current = _expect_read(_request(transport, 'GET', resource_id, API['containerApps']), resource_id)
            if current is None:
                break
            _app_resource_owner(configuration, resource_id, targets['environmentId'], current,
                                code='certificate-job-owner-mismatch', purpose=targets.get('purpose'))
            if attempt + 1 < max_checks:
                sleep(wait_seconds)
        else:
            _error('cleanup-pending', 'ジョブの削除を確認できません。', resource_id)
        jobs.append(resource_id)
    if _certificate_job_resources(configuration, targets, transport):
        _error('cleanup-pending', '削除したジョブが再出現しています。')
    return jobs


def _delete_certificate_environment(configuration, targets, transport, *, max_checks, wait_seconds, sleep):
    """対象ジョブを回収し、専用CAEとサブネットの関連付けの解放を順に待つ。"""
    if targets is None:
        return None
    jobs = _delete_environment_jobs(configuration, targets, transport, max_checks=max_checks,
                                    wait_seconds=wait_seconds, sleep=sleep)
    identifier = targets['environmentId']
    api = targets.get('environmentApi', API['containerApps'])
    resource = _expect_read(_request(transport, 'GET', identifier, api), identifier)
    if resource is not None:
        _portal_resource_owner(configuration, targets, 'environment', resource)
        if str(resource['properties'].get('provisioningState', '')).casefold() not in ('deleting', 'scheduledfordelete'):
            _request(transport, 'DELETE', identifier, api)
        _wait_portal_absent(configuration, targets, 'environment', transport, max_checks=max_checks,
                           wait_seconds=wait_seconds, sleep=sleep)
    subnet = _wait_portal_subnet_released(targets, transport, max_checks=max_checks,
                                         wait_seconds=wait_seconds, sleep=sleep)
    if targets.get('purpose') == FIREWALL_CA_PURPOSE:
        for item in targets['applicationInfrastructure']:
            if _same(item['environmentId'], identifier):
                _wait_absent(transport, item['resourceGroupId'], API['groups'], max_checks=max_checks,
                             wait_seconds=wait_seconds, sleep=sleep)
    return {'environmentId': identifier, 'status': 'absent', 'jobs': jobs, 'subnet': subnet}


def _audit_environment_preflight(configuration, state, transport, *, index=False):
    if 'relay' not in configuration['network']['subnetPrefixes']:
        return None
    stem, svc = configuration['resourceStem'], _rg_id(configuration, 'svc')
    suffix = '-audit-index' if index else '-audit'
    workload = 'jobs/caj-' if index else 'containerApps/ca-'
    targets = {
        'environmentId': svc + '/providers/Microsoft.App/managedEnvironments/cae-' + stem + suffix,
        'childId': svc + '/providers/Microsoft.App/' + workload + stem + suffix,
        'subnetId': subnet_resource_id(configuration, 'index' if index else 'relay'),
        'applicationInfrastructure': _application_infrastructure(configuration, state.get('applicationInfrastructure', [])),
    }
    identifier = targets['environmentId']
    environment = _expect_read(_request(transport, 'GET', identifier, API['containerApps']), identifier)
    if environment is not None:
        _portal_resource_owner(configuration, targets, 'environment', environment)
    _capture_application_infrastructure(configuration, targets, environment)
    child = targets['childId']
    resource = _expect_read(_request(transport, 'GET', child, API['containerApps']), child)
    if resource is not None:
        _app_resource_owner(configuration, child, identifier, resource, code='audit-environment-mismatch')
    return targets


def _delete_audit_environment(configuration, targets, transport, *, max_checks, wait_seconds, sleep):
    if targets is None:
        return None
    identifier = targets['environmentId']
    child = targets['childId']
    resource = _expect_read(_request(transport, 'GET', child, API['containerApps']), child)
    if resource is not None:
        _app_resource_owner(configuration, child, identifier, resource, code='audit-environment-mismatch')
        if str(resource['properties'].get('provisioningState', '')).casefold() != 'deleting':
            _request(transport, 'DELETE', child, API['containerApps'])
        _wait_absent(transport, child, API['containerApps'], max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    environment = _expect_read(_request(transport, 'GET', identifier, API['containerApps']), identifier)
    if environment is not None:
        _portal_resource_owner(configuration, targets, 'environment', environment)
        if str(environment['properties'].get('provisioningState', '')).casefold() != 'deleting':
            _request(transport, 'DELETE', identifier, API['containerApps'])
        _wait_portal_absent(configuration, targets, 'environment', transport, max_checks=max_checks,
                           wait_seconds=wait_seconds, sleep=sleep)
    subnet = _wait_portal_subnet_released(targets, transport, max_checks=max_checks,
                                         wait_seconds=wait_seconds, sleep=sleep)
    return {'environmentId': identifier, 'status': 'absent', 'subnet': subnet}


def _notification_read(transport, identifier, api):
    return _expect_read(_request(transport, 'GET', identifier, API[api]), identifier)


def _notification_check(valid, identifier):
    if not valid:
        _error('notification-resource-mismatch', '通知専用の配備先・所有範囲・権限を確認できないため撤去しません。', identifier)


def _verify_notification_job(configuration, identifier, resource):
    """共用CAEで同名の別ジョブに入れ替わっていないか、実行・pull用の両IDを照合する。"""
    suffix = identifier.rsplit('-', 1)[-1]
    base = '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-' + configuration['resourceStem']
    runtime = {'notify': '-notify', 'probe': '-notify-probe', 'mail': '-notify-send'}[suffix]
    pull = '-notify-pull' if suffix == 'notify' else '-mail-pull'
    expected = [_rg_id(configuration, 'svc') + base + pull, _rg_id(configuration, 'monitor') + base + runtime]
    identity = resource.get('identity')
    assigned = identity.get('userAssignedIdentities') if isinstance(identity, Mapping) else None
    _notification_check(isinstance(assigned, Mapping) and identity.get('type') == 'UserAssigned'
                        and len(assigned) == 2 and all(any(_same(key, target) for key in assigned) for target in expected),
                        identifier)


def _notification_collection(transport, identifier, api):
    """ドメインと権限は全件を照合し、一覧取得失敗を空と扱わない。"""
    version = API[api]
    path = identifier + '?api-version=' + version
    visited = set()
    while path:
        path = _credential_collection_page(path, identifier, version, unfiltered=True)
        _notification_check(path not in visited and len(visited) < 1000, identifier)
        visited.add(path)
        page = _expect_read(_request(transport, 'GET', identifier, version, path=path), identifier)
        _notification_check(page is not None and isinstance(page.get('value'), list), identifier)
        for item in page['value']:
            if (identifier.endswith('/executions') and isinstance(item, Mapping) and 'id' not in item
                    and isinstance(item.get('name'), str) and re.fullmatch('[a-z0-9-]+', item['name'])):
                item = {**item, 'id': identifier + '/' + item['name']}
            _notification_check(isinstance(item, Mapping) and isinstance(item.get('id'), str), identifier)
            yield item
        path = page.get('nextLink')
        _notification_check(path is None or isinstance(path, str), identifier)


def _notification_properties(configuration, identifier, kind, location, resource, *, module='monitor'):
    tags = resource.get('tags') if resource else None
    _notification_check(isinstance(tags, Mapping)
                        and tags.get('azd-product') == configuration['productName']
                        and tags.get('azd-env-name') == configuration['environmentName']
                        and tags.get('module') == module
                        and _same(resource.get('id'), identifier)
                        and _same(resource.get('type'), kind)
                        and _same(resource.get('name'), identifier.rsplit('/', 1)[-1])
                        and same_azure_location(resource.get('location'), location)
                        and isinstance(resource.get('properties'), Mapping), identifier)
    return resource['properties']


def _notification_deployment(configuration, transport, suffix, identifiers):
    """固定モジュールの実配備記録に含まれるIDのみ許可する。"""
    deployment = (_rg_id(configuration, 'monitor') + '/providers/Microsoft.Resources/deployments/'
                  + configuration['resourceStem'] + '-notification-' + suffix)
    record = _notification_read(transport, deployment, 'deployments')
    properties = record.get('properties') if record else None
    outputs = properties.get('outputResources') if isinstance(properties, Mapping) else None
    _notification_check(isinstance(outputs, list) and _same(record.get('id'), deployment)
                        and all(any(isinstance(item, Mapping) and _same(item.get('id'), target)
                                    for item in outputs) for target in identifiers), deployment)


def _notification_mail(configuration, transport):
    """専用のACS→登録ドメイン→Email Serviceの順に限定する。外部DNSは対象外。"""
    group = _rg_id(configuration, 'monitor')
    prefix = group + '/providers/Microsoft.Communication/'
    inventory = {item for item in _resource_group_inventory(group, transport) or ()
                 if item.startswith(prefix.casefold()) and '/providers/' not in item[len(prefix):]}
    if not inventory:
        return []
    stem = configuration['resourceStem']
    settings = configuration['monitoring'].get('notificationSettings')
    email_prefix = prefix + 'emailServices/email-' + stem + '-'
    suffixes = [item[len(email_prefix):] for item in inventory
                if item.startswith(email_prefix.casefold()) and '/' not in item[len(email_prefix):]]
    _notification_check(settings and len(suffixes) == 1 and re.fullmatch('[a-z2-7]{13}', suffixes[0]), group)
    email = email_prefix + suffixes[0]
    domain = email + '/domains/' + settings['domainName']
    acs = prefix + 'communicationServices/acs-' + stem + '-' + suffixes[0]
    sender = domain + '/senderUsernames/' + settings.get('senderUsername', 'DoNotReply')
    default_sender = domain + '/senderUsernames/DoNotReply'
    _notification_check(inventory <= {item.casefold() for item in (email, domain, acs, sender, default_sender)}, group)
    _notification_deployment(configuration, transport, 'domain', [email, domain])
    resource = _notification_read(transport, email, 'communication')
    props = _notification_properties(configuration, email, 'Microsoft.Communication/emailServices', 'global', resource)
    _notification_check(_same(props.get('dataLocation'), settings['dataLocation']), email)
    domains = list(_notification_collection(transport, email + '/domains', 'communication'))
    _notification_check(len(domains) <= 1 and all(_same(item['id'], domain) for item in domains), email)
    registration = _notification_read(transport, domain, 'communication')
    _notification_check(bool(domains) == (registration is not None), domain)
    targets = [email]
    if registration is not None:
        props = _notification_properties(configuration, domain, 'Microsoft.Communication/emailServices/domains',
                                         'global', registration)
        _notification_check(props.get('domainManagement') == 'CustomerManaged', domain)
        targets.insert(0, domain)
        for address in _notification_collection(transport, domain + '/senderUsernames', 'communication'):
            if not _same(address['id'], default_sender):
                _notification_check(_same(address['id'], sender) and sender not in targets, domain)
                _notification_deployment(configuration, transport, 'link', [sender])
                custom = _notification_read(transport, sender, 'communication')
                _notification_check(custom and _same(custom.get('id'), sender)
                                    and isinstance(custom.get('properties'), Mapping)
                                    and _same(custom['properties'].get('username'), settings.get('senderUsername')), sender)
                targets.insert(0, sender)
    service = _notification_read(transport, acs, 'communication')
    if service is not None:
        _notification_deployment(configuration, transport, 'link', [acs])
        props = _notification_properties(configuration, acs, 'Microsoft.Communication/communicationServices',
                                         'global', service)
        links = props.get('linkedDomains')
        _notification_check(registration is not None and props.get('disableLocalAuth') is True
                            and _same(props.get('dataLocation'), settings['dataLocation'])
                            and isinstance(links, list) and len(links) == 1 and _same(links[0], domain), acs)
        targets.insert(0, acs)
    return targets


def _arm_guid(*parts):
    # ARM の guid() は公開の名前空間とハイフン区切りの引数を用いる UUID v5。
    return str(uuid5(UUID('11fb06fb-712d-4ddd-98c7-e71bbd588830'), '-'.join(parts)))


def _notification_roles(configuration, acs):
    monitor, service, network = (_rg_id(configuration, role) for role in ('monitor', 'svc', 'nw'))
    blob = 'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/'
    roles = {
        'billing-reader': ('daily cap reader', [monitor], ['Microsoft.Insights/Components/CurrentBillingFeatures/Read'], []),
        'metric-reader': ('metric reader', [monitor, service, network], ['Microsoft.Insights/Metrics/Read'], []),
        'outbox': ('outbox', [service], [], [blob + 'read', blob + 'write']),
    }
    if acs:
        provider = 'Microsoft.Communication/CommunicationServices/'
        roles['email-delivery'] = ('email delivery', [monitor], [provider + 'read', provider + 'write'], [])
    return roles


def _notification_grant_targets(configuration, kind, acs):
    """Bicep の割当スコープ、IDの末尾、guid()の第2引数がprincipalIdかを列挙する。"""
    monitor, service, network = (_rg_id(configuration, role) for role in ('monitor', 'svc', 'nw'))
    stem = configuration['resourceStem']
    if kind == 'email-delivery':
        yield acs, '-send', False
    elif kind == 'billing-reader':
        yield monitor + '/providers/Microsoft.Insights/components/appi-' + stem, '', False
    elif kind == 'metric-reader':
        yield monitor + '/providers/Microsoft.OperationalInsights/workspaces/law-' + stem, '', False
        yield network + '/providers/Microsoft.Network/applicationGateways/agw-' + stem, '', True
        yield network + '/providers/Microsoft.Network/azureFirewalls/afw-' + stem, '', True
        yield service + '/providers/Microsoft.ApiManagement/service/' + apim_name(configuration), '', True
        for key in ('collectPlatform', 'collectDocumentIntelligence', 'collectFoundry',
                    *(entry['key'] for entry in foundry_audit_collectors(configuration))):
            name = audit_storage_account_name(stem, key, document_region=configuration['documentIntelligenceLocation'])
            yield monitor + '/providers/Microsoft.Storage/storageAccounts/' + name + '/blobServices/default', '', False
    else:
        storage = service + '/providers/Microsoft.Storage/storageAccounts/st' + stem.replace('-', '') + 'cert'
        containers = storage + '/blobServices/default/containers/'
        yield containers + 'notifications', '', True
        for key, producer in (('notification-probe', '-probe'), ('notification-outbox', '')):
            yield containers + key, producer, True
            yield containers + key, '-send', True


def _notification_iam(configuration, transport, communication, *, probe_scope=None, probe_principal=None):
    """手動割当を巻き込まない。通知専用の全割当を照合し、組み込みロールには触れない。"""
    definitions, grants, allowed, identities = {}, {}, {}, {}
    scopes = set()
    acs = next((item for item in communication if '/communicationServices/' in item), None)
    for kind, (title, groups, actions, data) in _notification_roles(configuration, acs).items():
        name = _arm_guid(acs if kind == 'email-delivery' else groups[0], 'notification-' + kind)
        suffix = '/providers/Microsoft.Authorization/roleDefinitions/' + name
        identifier = groups[0] + suffix
        role = _notification_read(transport, identifier, 'authorization')
        if role is None:
            continue
        aliases = [identifier, '/subscriptions/' + configuration['subscriptionId'] + suffix]
        props = role.get('properties')
        _notification_check(isinstance(props, Mapping) and any(_same(role.get('id'), alias) for alias in aliases)
                            and (props.get('type') or props.get('roleType')) == 'CustomRole'
                            and props.get('roleName') == 'Notification ' + title + ' ' + groups[0].rsplit('/', 1)[1],
                            identifier)
        resources, permissions = props.get('assignableScopes'), props.get('permissions')
        _notification_check(isinstance(resources, list) and len(resources) == len(groups)
                            and all(any(_same(value, group) for value in resources) for group in groups)
                            and isinstance(permissions, list) and len(permissions) == 1
                            and isinstance(permissions[0], Mapping), identifier)
        expected = {'actions': actions, 'dataActions': data, 'notActions': [], 'notDataActions': []}
        for key, operations in expected.items():
            values = permissions[0].get(key, [])
            _notification_check(isinstance(values, list) and len(values) == len(operations)
                                and all(value in values for value in operations), identifier)
        definitions[identifier] = aliases
        scopes.update(groups)
        for scope, ending, by_principal in _notification_grant_targets(configuration, kind, acs):
            identity = (_rg_id(configuration, 'monitor') + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-'
                        + configuration['resourceStem'] + '-notify' + ending)
            if identity not in identities:
                target = _notification_read(transport, identity, 'identity')
                identities[identity] = None
                if target is not None:
                    properties = _notification_properties(configuration, identity,
                        'Microsoft.ManagedIdentity/userAssignedIdentities', configuration['location'], target)
                    principal = properties.get('principalId')
                    _notification_check(isinstance(principal, str) and re.fullmatch(
                        '[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', principal), identity)
                    identities[identity] = principal
            principal = identities[identity]
            if principal:
                grant = scope + '/providers/Microsoft.Authorization/roleAssignments/' + _arm_guid(
                    scope, principal if by_principal else identity, identifier)
                allowed[grant.casefold()] = (grant, scope, principal, identifier)

    if probe_principal is not None:
        # 試験用IDを削除すると他の割当も使用不能になる。専用ロールの割当先に
        # 限定せず、管理対象の全RGで試験用IDに別の権限がないことを確認する。
        scopes.update(_rg_id(configuration, kind) for kind in RG_KINDS)
    for group in sorted(scopes):
        collection = group + '/providers/Microsoft.Authorization/roleAssignments'
        for item in _notification_collection(transport, collection, 'authorization'):
            props = item.get('properties')
            _notification_check(isinstance(props, Mapping) and isinstance(props.get('roleDefinitionId'), str), group)
            if probe_principal is not None:
                _notification_check(isinstance(props.get('principalId'), str) and props['principalId'], group)
            for identifier, aliases in definitions.items():
                if not any(_same(props['roleDefinitionId'], alias) for alias in aliases):
                    continue
                match = allowed.get(item['id'].casefold())
                _notification_check(match and match[3] == identifier and _same(props.get('scope'), match[1])
                                    and _same(props.get('principalId'), match[2]) and not props.get('condition')
                                    and props.get('principalType') == 'ServicePrincipal', identifier)
                grants[match[0]] = props
            if _same(props.get('scope'), probe_scope) or _same(props.get('principalId'), probe_principal):
                # 試験コンテナーや試験専用IDに別の権限が追加されていたら、親ごとの削除も止める。
                _notification_check(any(_same(item['id'], grant) for grant in grants)
                                    and _same(props.get('scope'), probe_scope), group)
    return grants, list(definitions)


def _notification_preflight(configuration, state, transport):
    """旧構成でも固定IDの残存は確認する。宛先を含むジョブ設定は結果へ出さない。"""
    stem = configuration['resourceStem']
    base = _rg_id(configuration, 'svc') + '/providers/Microsoft.App/'
    shared = {
        'notification': True,
        'environmentId': base + 'managedEnvironments/cae-' + stem + '-certificate',
        'jobIds': [base + 'jobs/job-' + stem + suffix for suffix in ('-notify', '-probe')],
    }
    jobs = _certificate_job_resources(configuration, shared, transport)
    mail = {
        'notification': True,
        'environmentId': base + 'managedEnvironments/cae-' + stem + '-mail',
        'jobIds': [base + 'jobs/job-' + stem + '-mail'],
        'subnetId': subnet_resource_id(configuration, 'mail'),
        'applicationInfrastructure': _application_infrastructure(configuration, state.get('applicationInfrastructure', [])),
    }
    sender = _certificate_job_resources(configuration, mail, transport)
    resource = _read_dedicated_environment(configuration, mail, transport)
    if sender or resource is not None or 'mail' in configuration['network']['subnetPrefixes'] or any(
            _same(item['environmentId'], mail['environmentId']) for item in mail['applicationInfrastructure']):
        _capture_application_infrastructure(configuration, mail, resource)
    else:
        mail = None
    communication = _notification_mail(configuration, transport)
    iam = _notification_iam(configuration, transport, communication)
    if not (jobs or mail or communication or any(iam)):
        return None
    return {'shared': shared, 'mail': mail, 'communication': communication, 'iam': iam}


def _delete_notification_grants(transport, grants, **wait):
    for grant, props in grants.items():
        item = _notification_read(transport, grant, 'authorization')
        if item is not None:
            _notification_check(_same(item.get('id'), grant) and item.get('properties') == props, grant)
            _request(transport, 'DELETE', grant, API['authorization'])
            _wait_absent(transport, grant, API['authorization'], **wait)


def _delete_notifications(configuration, targets, transport, **wait):
    if targets is None:
        return None
    # ジョブを停止してから、割当→定義、サービス→ドメイン→親サービスの順で回収する。
    jobs = _delete_environment_jobs(configuration, targets['shared'], transport, **wait)
    mail = _delete_certificate_environment(configuration, targets['mail'], transport, **wait)
    communication = targets['communication']
    grants, definitions = targets['iam']
    if grants or definitions:
        _notification_check(_notification_iam(configuration, transport, communication) == targets['iam'], definitions[0])
        _delete_notification_grants(transport, grants, **wait)
        # 一覧と個別GETの両方で割当の消滅を確認し、定義が変更された場合も止める。
        _notification_check(_notification_iam(configuration, transport, communication) == ({}, definitions), definitions[0])
        for identifier in definitions:
            _request(transport, 'DELETE', identifier, API['authorization'])
            _wait_absent(transport, identifier, API['authorization'], **wait)
    for index, identifier in enumerate(communication):
        _notification_check(_notification_mail(configuration, transport) == communication[index:], identifier)
        _request(transport, 'DELETE', identifier, API['communication'])
        _wait_absent(transport, identifier, API['communication'], **wait)
    return {'jobs': jobs, 'mailEnvironment': mail, 'roleAssignments': list(grants), 'roleDefinitions': definitions,
            'communication': communication, 'status': 'absent'}


def _latest_probe_execution(transport, job, *, probe, storage):
    """試験の開始・終了順を検査する。結果不明や実行中の履歴は回収しない。"""
    collection = job + '/executions'
    latest = None
    latest_template = None
    for execution in _notification_collection(transport, collection, 'containerApps'):
        props = execution.get('properties')
        _notification_check(_same(execution['id'].rsplit('/', 1)[0], collection)
                            and isinstance(props, Mapping)
                            and props.get('status') in ('Succeeded', 'Failed', 'Stopped'), job)
        try:
            start = datetime.fromisoformat(props['startTime'])
            end = datetime.fromisoformat(props['endTime'])
        except (TypeError, ValueError, KeyError):
            _error('notification-probe-unconfirmed', '試験の実行時刻が不明なため回収しません。', job)
        _notification_check(start.tzinfo and end.tzinfo and start <= end, job)
        if latest is None or start > latest[0]:
            latest = (start, end, execution['id'], props['status'])
            latest_template = props.get('template')
        else:
            _notification_check(start != latest[0], job)
    if not latest or latest[3] != 'Succeeded':
        _error('notification-probe-unconfirmed', '最後の試験が正常終了したことを確認できません。', job)
    # 現在の送信ジョブは通常キューへ切替済み。実行当時の試験キューとモードを別に照合する。
    _verify_probe_template(job, latest_template, probe=probe, storage=storage, trial=True)
    return latest


def _verify_probe_template(job, template, *, probe, storage, trial):
    """実行当時・現行の両方で、対象ジョブとキューが一意に分かる場合だけ許可する。"""
    containers = template.get('containers') if isinstance(template, Mapping) else None
    _notification_check(isinstance(containers, list) and len(containers) == 1
                        and isinstance(containers[0], Mapping), job)
    container = containers[0]
    env = container.get('env')
    _notification_check(isinstance(env, list) and all(isinstance(entry, Mapping)
                        and isinstance(entry.get('name'), str) for entry in env), job)
    values = {entry['name']: entry.get('value') for entry in env}
    queue = 'notification-probe' if trial else 'notification-outbox'
    _notification_check(len(values) == len(env)
                        and container.get('name') == ('notification-probe' if probe else 'notification-sender')
                        and values.get('NOTIFICATION_MODE') == ('probe' if probe else 'send')
                        and values.get('NOTIFICATION_ENABLED') == 'true'
                        and (probe or values.get('NOTIFICATION_PROBE_ONLY') == ('true' if trial else 'false'))
                        and values.get('NOTIFICATION_OUTBOX_URL') ==
                        f'https://{storage}.blob.core.windows.net/{queue}/queue.json', job)


def _probe_job(configuration, transport, *, probe):
    """送信側は通常キューで手動待機、試験登録側は試験キューだけを参照する。"""
    base = _rg_id(configuration, 'svc') + '/providers/Microsoft.App/'
    stem = configuration['resourceStem']
    job = base + 'jobs/job-' + stem + ('-probe' if probe else '-mail')
    targets = {'notification': True, 'jobIds': [job],
               'environmentId': base + 'managedEnvironments/cae-' + stem + ('-certificate' if probe else '-mail')}
    jobs = _certificate_job_resources(configuration, targets, transport)
    if probe and not jobs:
        return targets, None
    _notification_check(jobs, job)
    props = jobs[0][1]['properties']
    trigger = props.get('configuration')
    _notification_check(props.get('provisioningState') == 'Succeeded' and isinstance(trigger, Mapping)
                        and trigger.get('triggerType') == 'Manual', job)
    storage = 'st' + stem.replace('-', '') + 'cert'
    _verify_probe_template(job, props.get('template'), probe=probe, storage=storage, trial=probe)
    return targets, _latest_probe_execution(transport, job, probe=probe, storage=storage)


def _probe_snapshot(configuration, transport):
    stem = configuration['resourceStem']
    storage = _rg_id(configuration, 'svc') + '/providers/Microsoft.Storage/storageAccounts/st' + stem.replace('-', '') + 'cert'
    container = storage + '/blobServices/default/containers/notification-probe'
    identity = _rg_id(configuration, 'monitor') + '/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-' + stem + '-notify-probe'
    _, delivery = _probe_job(configuration, transport, probe=False)
    jobs, queued = _probe_job(configuration, transport, probe=True)
    if queued and queued[1] > delivery[0]:
        _error('notification-probe-unconfirmed', '送信処理後に別の試験が登録されたため回収しません。')
    caller = _notification_read(transport, identity, 'identity')
    principal = None
    if caller is not None:
        props = _notification_properties(configuration, identity, 'Microsoft.ManagedIdentity/userAssignedIdentities',
                                         configuration['location'], caller)
        principal = props.get('principalId')
        _notification_check(isinstance(principal, str) and principal, identity)
    queue = _notification_read(transport, container, 'storage')
    etag = None
    if queue is not None:
        account = _notification_read(transport, storage, 'storage')
        _notification_properties(configuration, storage, 'Microsoft.Storage/storageAccounts',
                                 configuration['location'], account, module='svc')
        props = queue.get('properties')
        etag = queue.get('etag')
        _notification_check(_same(queue.get('id'), container)
                            and _same(queue.get('type'), 'Microsoft.Storage/storageAccounts/blobServices/containers')
                            and isinstance(props, Mapping) and props.get('publicAccess') == 'None'
                            and props.get('metadata') == {'purpose': 'notification-probe'}
                            and not props.get('hasImmutabilityPolicy') and not props.get('hasLegalHold')
                            and props.get('leaseStatus', 'Unlocked') == 'Unlocked'
                            and isinstance(etag, str) and re.fullmatch(r'"[^"\r\n*]+"', etag), container)
    communication = _notification_mail(configuration, transport)
    acs = next((item for item in communication if '/communicationServices/' in item), None)
    _notification_check(acs, storage)
    grants, _ = _notification_iam(configuration, transport, communication,
                                  probe_scope=container, probe_principal=principal)
    regular = storage + '/blobServices/default/containers/notification-outbox'
    retained = [props for props in grants.values() if _same(props['scope'], regular)]
    delivery_iam = [props for props in grants.values() if _same(props['scope'], acs)]
    _notification_check(len(retained) == len(delivery_iam) == 1
                        and _same(retained[0]['principalId'], delivery_iam[0]['principalId']), regular)
    selected = {key: props for key, props in grants.items() if _same(props['scope'], container)}
    if queued:
        _notification_check(etag and principal and len(selected) == 2, container)
    return {'jobs': jobs, 'queued': queued, 'delivery': delivery, 'grants': selected, 'container': container,
            'etag': etag, 'identity': identity, 'principal': principal}


def cleanup_notification_probe(configuration, transport, *, delivery_confirmed=False, queue_empty=False,
                               max_checks=30, wait_seconds=2, sleep=time.sleep):
    """同じ試験の受信と未処理ゼロを外部確認した後、standbyの試験資源だけを回収する。

    Azure の管理 API から Blob 内の未処理件数や受信箱は確認できない。双方を明示しない
    限り何も変更せず、通常送信 ID、通常キュー、ACS、共有ロール定義と環境は常に残す。
    """
    _options(max_checks, wait_seconds)
    settings = configuration.get('monitoring', {}).get('notificationSettings')
    if (delivery_confirmed is not True or queue_empty is not True
            or not isinstance(settings, Mapping) or settings.get('phase') != 'standby'):
        _error('notification-probe-unconfirmed', '試験の受信、未処理ゼロ、通常キューへの切り替えを確認してください。')
    wait = {'max_checks': max_checks, 'wait_seconds': wait_seconds, 'sleep': sleep}
    snapshot = _probe_snapshot(configuration, transport)
    if snapshot['queued']:
        # 取りこぼした追加実行を成功扱いしない。
        _notification_check(_probe_snapshot(configuration, transport) == snapshot, snapshot['container'])
        _delete_environment_jobs(configuration, snapshot['jobs'], transport, **wait)
    after_job = {**snapshot, 'queued': None}
    if snapshot['grants']:
        _notification_check(_probe_snapshot(configuration, transport) == after_job, snapshot['container'])
        _delete_notification_grants(transport, snapshot['grants'], **wait)
    if snapshot['etag']:
        _notification_check(_probe_snapshot(configuration, transport) == {**after_job, 'grants': {}}, snapshot['container'])
        _request(transport, 'DELETE', snapshot['container'], API['storage'], headers={'If-Match': snapshot['etag']})
        _wait_absent(transport, snapshot['container'], API['storage'], **wait)
    if snapshot['principal']:
        _notification_check(_probe_snapshot(configuration, transport) == {**after_job, 'grants': {}, 'etag': None},
                            snapshot['identity'])
        _request(transport, 'DELETE', snapshot['identity'], API['identity'])
        _wait_absent(transport, snapshot['identity'], API['identity'], **wait)
    return {'status': 'absent', 'phase': 'standby', 'jobsRemoved': int(bool(snapshot['queued'])),
            'assignmentsRemoved': len(snapshot['grants']), 'containersRemoved': int(bool(snapshot['etag'])),
            'identitiesRemoved': int(bool(snapshot['principal']))}


def pre_down(config_path: str | Path, state: Mapping[str, Any], transport: Transport, *,
             max_checks: int = 30, wait_seconds: float = 2,
             apim_max_checks: int = 180, apim_wait_seconds: float = 10,
             sleep: Callable[[float], None] = time.sleep,
             checkpoint: Callable[[list[dict]], None] | None = None,
             recover_build_workers: Callable[[], None] | None = None) -> dict:
    """保持義務を確認し、モデル→APIM→Portal→管理VMの順で先に削除する。

    Locked保持があれば変更前に止める。stg・devのUnlocked保持は実状態を照合して解除する。
    環境名がtestという理由だけで本番と違う削除権限を与えることはしない。
    APIMの非同期削除は他の短い確認と分け、既定で約30分の有限待機にする。
    期限を超えても成功とはせず、同じ対象の残存確認を担当者へ引き渡す。
    """
    _options(max_checks, wait_seconds)
    _options(apim_max_checks, apim_wait_seconds)
    configuration = load_configuration(config_path, teardown=True)
    current = _validate_state(configuration, state)
    management_targets = _management_preflight(configuration, state, transport)
    portal_targets = _portal_preflight(configuration, state, transport)
    certificate_targets = _certificate_environment_preflight(configuration, state, transport)
    notification_targets = _notification_preflight(configuration, state, transport)
    mail_targets = notification_targets and notification_targets['mail']
    firewall_ca_targets = _certificate_environment_preflight(configuration, state, transport, firewall_ca=True)
    audit_targets = _audit_environment_preflight(configuration, state, transport)
    audit_index_targets = _audit_environment_preflight(configuration, state, transport, index=True)
    portal_targets['broker'] = _broker_preflight(configuration, state, portal_targets, transport)
    portal_children = _portal_children_preflight(configuration, portal_targets, transport)
    credential_apps = _credential_apps_preflight(configuration, state, transport, portal_targets['credentialEnvironmentId'])
    policies: list[tuple[str, dict]] = []
    policy_results: list[dict] = []
    monitoring = configuration["monitoring"]
    requested_mode = monitoring["auditImmutabilityMode"]
    removable_profile_policy = configuration.get("capacityProfile") in ("stg", "dev") and requested_mode == "Unlocked"
    policy_ids = list(current["policyIds"])
    known_policies = {item.casefold() for item in policy_ids}
    for account_id, (region, containers) in current["regionalArchives"].items():
        account = _expect_read(_request(transport, "GET", account_id, API["storage"]), account_id)
        if account is None:
            continue
        tags = account.get("tags")
        if (not _same(account.get("id"), account_id) or not _same(account.get("type"), "Microsoft.Storage/storageAccounts")
                or not same_azure_location(account.get("location"), region) or not isinstance(tags, Mapping)
                or tags.get("azd-product") != configuration["productName"] or tags.get("azd-env-name") != configuration["environmentName"]):
            _error("resource-mismatch", "地域別監査Storageの所有範囲や配置を確認できないため撤去しません。", account_id)
        # 部分構築でも、配備出力にまだ記録されていない保持ポリシーを先に確認する。
        for container in sorted(containers):
            policy_id = f"{account_id}/blobServices/default/containers/{container}/immutabilityPolicies/default"
            if policy_id.casefold() not in known_policies:
                policy_ids.append(policy_id)
    # 変更を1件も行う前に全保持ポリシーを調べる。後の方にLockedが見つかっても、
    # 先のポリシーだけ既に削除した状態にしない。
    for policy_id in policy_ids:
        response = _request(transport, "GET", policy_id, API["storage"])
        policy = _expect_read(response, policy_id)
        if policy is None:
            policy_results.append({"resourceId": policy_id, "status": "absent", "httpStatus": 404})
            continue
        if not _same(policy.get("id"), policy_id):
            _error("resource-mismatch", "監査保持ポリシーの読戻しIDが一致しません。", policy_id)
        properties = policy.get("properties", {})
        mode = properties.get("state")
        period = properties.get("immutabilityPeriodSinceCreationInDays")
        if retention_is_released(properties):
            # 未作成・削除済みポリシーが空ETagのメタデータとして返る場合がある。
            # 保持の削除対象はないが、HTTP 404を確認したとは記録しない。
            policy_results.append({"resourceId": policy_id, "status": "retention-removed", "httpStatus": 200, "azureState": mode})
            continue
        if mode == "Locked":
            _error("locked-retention", "監査StorageにLocked WORMがあります。保持を回避せずazd downを停止します。保持期限と本番の保全手順を確認してください。", policy_id)
        if mode != "Unlocked":
            _error("unknown-retention", "監査保持ポリシーの状態を判定できません。", policy_id)
        if removable_profile_policy:
            if (type(period) is not int or period != monitoring["auditRetentionDays"]
                    or properties.get("allowProtectedAppendWrites") is not True):
                _error("retention-mismatch", "Unlockedポリシーの保持期間または追記設定が対象構成と一致しないため解除しません。", policy_id)
        elif requested_mode != "Disabled":
            _error("configured-retention", "この構成ではUnlockedポリシーの解除が許可されていません。保持方針を確認してください。", policy_id)
        etag = policy.get("etag") or next((value for key, value in response["headers"].items() if key.lower() == "etag"), None)
        if not isinstance(etag, str) or len(etag) < 3 or not etag.startswith('"') or not etag.endswith('"') or etag == '"*"':
            _error("missing-etag", "監査保持ポリシーの正確なETagを取得できないため解除しません。", policy_id)
        policies.append((policy_id, {"etag": etag}))

    if checkpoint is not None:
        inventory = portal_targets['applicationInfrastructure']
        for environment in (certificate_targets, firewall_ca_targets, audit_targets, audit_index_targets, mail_targets):
            if environment is not None:
                inventory = _application_infrastructure(
                    configuration, [*inventory, *environment['applicationInfrastructure']])
        checkpoint([dict(item) for item in inventory])
    if recover_build_workers is not None:
        recover_build_workers()
    for environment in (portal_targets, certificate_targets, firewall_ca_targets, audit_targets, audit_index_targets, mail_targets):
        if environment is not None:
            environment['infrastructureFrozen'] = True
    notifications = _delete_notifications(configuration, notification_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep)
    firewall_ca = _delete_certificate_environment(configuration, firewall_ca_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep)
    models = _delete_models_first(configuration, current, transport,
                                 max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    apim = _delete_apim_before_network(configuration, current, transport,
                                      max_checks=apim_max_checks,
                                      wait_seconds=apim_wait_seconds, sleep=sleep)
    portal = _delete_portal_before_network(configuration, portal_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep, state=state)
    certificate = _delete_certificate_environment(configuration, certificate_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep)
    audit = _delete_audit_environment(configuration, audit_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep)
    audit_index = _delete_audit_environment(configuration, audit_index_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep)
    management = _delete_management_before_network(configuration, management_targets, transport,
        max_checks=apim_max_checks, wait_seconds=apim_wait_seconds, sleep=sleep)
    for policy_id, policy in policies:
        _request(transport, "DELETE", policy_id, API["storage"], headers={"If-Match": policy["etag"]})
        observed = _request(transport, "GET", policy_id, API["storage"])
        readback = _expect_read(observed, policy_id)
        if readback is None:
            policy_results.append({"resourceId": policy_id, "status": "absent", "httpStatus": 404})
        elif _same(readback.get("id"), policy_id) and retention_is_released(readback.get("properties", {})):
            # DELETE後も、保持期間0のUnlocked/Deletedメタデータが残ることがある。
            # 200で確認した状態として記録し、404や完全消滅とは区別する。
            policy_results.append({"resourceId": policy_id, "status": "retention-removed", "httpStatus": 200,
                                   "azureState": readback["properties"]["state"]})
        else:
            _error("retention-removal-unverified", "監査保持ポリシーの解除を確認できません。", policy_id)

    diagnostic_id = f"/subscriptions/{configuration['subscriptionId']}/providers/Microsoft.Insights/diagnosticSettings/diag-{configuration['resourceStem']}-activity"
    diagnostic = _expect_read(_request(transport, "GET", diagnostic_id, API["diagnostics"]), diagnostic_id)
    if diagnostic is not None:
        properties = diagnostic.get("properties", {})
        monitoring = state.get("monitoring") or {}
        own_storage_id = current["storage"].get("collectPlatform", {}).get("id")
        if not _same(diagnostic.get("id"), diagnostic_id) or not _same(properties.get("workspaceId"), monitoring.get("workspaceId")):
            _error("diagnostic-owner-mismatch", "同名のActivity診断設定が現在のLAWを参照していないため削除しません。", diagnostic_id)
        if properties.get("storageAccountId") and not _same(properties["storageAccountId"], own_storage_id):
            _error("diagnostic-owner-mismatch", "Activity診断設定が別の監査Storageを参照しているため削除しません。", diagnostic_id)
        _request(transport, "DELETE", diagnostic_id, API["diagnostics"])
        _wait_absent(transport, diagnostic_id, API["diagnostics"], max_checks=max_checks, wait_seconds=wait_seconds, sleep=sleep)
    result = {"phase": "predown", "status": "ready-for-azd-down", "policies": policy_results,
              "modelDeployments": models,
              "apiManagement": apim,
              "credentialApplications": credential_apps,
              "portalJobs": portal_children,
              "portal": portal,
              "management": management,
              "activityDiagnostic": {"resourceId": diagnostic_id, "status": "absent", "httpStatus": 404}}
    if certificate is not None:
        result["certificateEnvironment"] = certificate
    if notifications is not None:
        result["notifications"] = notifications
    if firewall_ca is not None:
        result["firewallCaEnvironment"] = firewall_ca
    if audit is not None:
        result["auditEnvironment"] = audit
        result["auditIndexEnvironment"] = audit_index
    credential_manager = _credential_manager_release(configuration)
    if credential_manager is not None:
        credential_manager["apimServiceDeletionVerified"] = apim.get("apimDeletionVerified") is True
        result["credentialManager"] = credential_manager
    return result


def _tombstone(configuration: dict, current: dict, key: str) -> str:
    """元のサービスIDとリージョンから、論理削除データの正確なIDを求める。"""
    name = _parts(current["serviceIds"][key])[-1]
    prefix = f"/subscriptions/{configuration['subscriptionId']}/providers/"
    location = current["locations"][key]
    if SERVICE_TYPES[key][0] == "Microsoft.KeyVault":
        return prefix + f"Microsoft.KeyVault/locations/{location}/deletedVaults/{name}"
    if key in AI_ACCOUNT_KEYS:
        group = configuration["resourceGroupNames"]["svc"]
        return prefix + f"Microsoft.CognitiveServices/locations/{location}/resourceGroups/{group}/deletedAccounts/{name}"
    return prefix + f"Microsoft.ApiManagement/locations/{location}/deletedservices/{name}"


def _credential_manager_release(configuration: dict) -> dict | None:
    """公開資源の消失から、観測できない内部storeの解放を推定しない。

    provider削除・親APIM削除・墓標purgeは正式な公開操作だが、内部accountの
    解放確認APIではない。設定件数も実在件数や解放済み件数として扱わない。
    """
    from .credential_pools import physical_providers
    count = len(physical_providers(configuration))
    if not count:
        return None
    return {"status": "unverified", "configuredProviderCount": count,
            "internalAccountReleaseVerified": False,
            "sameNameCredentialRecreationVerified": False,
            "reasonCode": "no-public-internal-account-release-contract",
            "nextAction": "microsoft-support-if-same-name-account-conflict"}


def post_down(config_path: str | Path, state: Mapping[str, Any], transport: Transport, *,
              max_checks: int = 30, wait_seconds: float = 2,
              sleep: Callable[[float], None] = time.sleep,
              purge_timeout_seconds: float = 900,
              monotonic: Callable[[], float] = time.monotonic) -> dict:
    """所有5RGの消滅確認後、今回の論理削除データだけを照合して完全削除する。

    Key Vaultのpurge保護が有効なら解除せず残す。削除済み一覧を一括消去せず、
    元の配備記録と一致するサービスだけを対象にする。Key Vaultの非同期purgeは
    既定15分を新規照会の期限とし、進行中のHTTPはTransportの期限に従う。
    APIM・Foundryの削除確認は既存の回数・間隔を維持する。
    """
    _options(max_checks, wait_seconds)
    if (isinstance(purge_timeout_seconds, bool) or not isinstance(purge_timeout_seconds, (int, float))
        or not math.isfinite(purge_timeout_seconds) or not 0 < purge_timeout_seconds <= 1800):
        _error("invalid-options", "完全削除の待機上限が不正です。")
    configuration = load_configuration(config_path, teardown=True)
    current = _validate_state(configuration, state)
    application_infrastructure = _application_infrastructure(configuration, state.get('applicationInfrastructure', []))
    group_results = []
    for kind in ("id", "nw", "monitor", "svc", "maint"):
        group_id = _rg_id(configuration, kind)
        response = _request(transport, "GET", group_id, API["groups"])
        if response["statusCode"] != 404:
            _error("resource-groups-remain", "対象の5RGが削除済みではありません。完全削除は実行していません。", group_id)
        group_results.append({"resourceId": group_id, "status": "absent", "httpStatus": 404})

    infrastructure_results = []
    for item in application_infrastructure:
        group_id = item['resourceGroupId']
        # 管理RGの削除はContainer Apps RPに任せる。記録したIDの読取だけで待機し、
        # 自分でME-*を探索・DELETEしたり、RGが残ったまま完全撤去と報告したりしない。
        for attempt in range(max_checks):
            resource = _expect_read(_request(transport, 'GET', group_id, API['groups']), group_id)
            if resource is None:
                break
            if attempt + 1 < max_checks:
                sleep(wait_seconds)
        else:
            _error('application-infrastructure-remains',
                   'Container Appsの管理ネットワークRGが残っています。Azureによる削除完了を確認して再実行してください。', group_id)
        infrastructure_results.append({**item, 'status': 'absent', 'httpStatus': 404})

    # 論理削除データを消す前に、通常のRG撤去が完了していることを確認する。
    # 一覧から名前が似た資源を探して一括削除する方法は使わない。
    recorded_services = current['serviceIds']
    if 'inspection' in configuration['network']['subnetPrefixes']:
        # CAの先行構築で中断しても、専用Vaultのみを固定IDで確認する。
        vault_prefix = _rg_id(configuration, 'svc') + '/providers/Microsoft.KeyVault/vaults/'
        ca_vaults = {key: vault_prefix + name(configuration['resourceStem']) for key, name in FIREWALL_CA_VAULTS.items()}
        current = {**current, 'serviceIds': {**ca_vaults, **recorded_services},
                   'locations': {**dict.fromkeys(ca_vaults, configuration['location']), **current['locations']}}
    service_results = []
    for key, original_id in current["serviceIds"].items():
        tombstone_id = _tombstone(configuration, current, key)
        deleted = _expect_read(_request(transport, "GET", tombstone_id, API[key]), tombstone_id)
        if deleted is None:
            if key not in FIREWALL_CA_VAULTS or key in recorded_services:
                service_results.append({"kind": key, "resourceId": tombstone_id, "status": "absent", "httpStatus": 404})
            continue
        if not _same(deleted.get("id"), tombstone_id):
            _error("tombstone-mismatch", "削除済み資源のIDが今回の配備記録と一致しません。", tombstone_id)
        properties = deleted.get("properties", {})
        vault = SERVICE_TYPES[key][0] == "Microsoft.KeyVault"
        source_key = "vaultId" if vault else "serviceId" if key == "apim" else None
        if source_key and not _same(properties.get(source_key), original_id):
            _error("tombstone-mismatch", "同名の削除済み資源の元Resource IDが異なるため完全削除しません。", tombstone_id)
        if key in FIREWALL_CA_VAULTS:
            tags = properties.get('tags')
            if (not isinstance(tags, Mapping) or tags.get('azd-product') != configuration['productName']
                    or tags.get('azd-env-name') != configuration['environmentName'] or tags.get('purpose') != FIREWALL_CA_PURPOSE):
                _error('tombstone-mismatch', 'Firewall CA用Vaultの削除済み記録の所有タグが一致しません。', tombstone_id)
            if properties.get('purgeProtectionEnabled') is not True:
                _error('ca-vault-protection-unverified', 'Firewall CA用Vaultの完全削除保護を確認できません。', tombstone_id)
            service_results.append({"kind": key, "resourceId": tombstone_id, "status": "retained-protection",
                                    "scheduledPurgeDate": properties.get("scheduledPurgeDate")})
            continue
        if (vault and configuration["services"]["vaultPurgeProtection"]
            or properties.get("purgeProtectionEnabled") is True or properties.get("enablePurgeProtection") is True):
            service_results.append({"kind": key, "resourceId": tombstone_id, "status": "retained-protection", "scheduledPurgeDate": properties.get("scheduledPurgeDate")})
            continue
        purge_id = tombstone_id + "/purge" if vault else tombstone_id
        response = _request(transport, "POST" if vault else "DELETE", purge_id, API[key])
        if vault:
            _wait_purge(transport, tombstone_id, response, timeout_seconds=purge_timeout_seconds,
                        sleep=sleep, monotonic=monotonic)
        else:
            _wait_absent(transport, tombstone_id, API[key], max_checks=max_checks,
                         wait_seconds=wait_seconds, sleep=sleep)
        service_results.append({"kind": key, "resourceId": tombstone_id, "status": "absent", "httpStatus": 404})

    retained = any(item["status"].startswith("retained") for item in service_results)
    status = "complete-with-protected-retention" if retained else "complete"
    result = {"phase": "postdown", "status": status, "resourceGroups": group_results,
              "applicationInfrastructure": infrastructure_results,
              "softDeletedServices": service_results}
    credential_manager = _credential_manager_release(configuration)
    if credential_manager is not None:
        apim = next((item for item in service_results if item["kind"] == "apim"), {})
        credential_manager["apimSoftDeleteAbsenceVerified"] = apim.get("status") == "absent"
        # RGと墓標の確認結果を保持し、内部accountの未確認をcompleteへ吸収しない。
        result.update(status="resources-absent-with-unverified-credential-manager-release",
                      resourceCleanupStatus=status, credentialManager=credential_manager)
    return result
