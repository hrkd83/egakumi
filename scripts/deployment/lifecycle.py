#!/usr/bin/env python3
"""azd up/downの前後をつなぎ、構築と撤去を同じ設定から実行する。

①Entra・公開DNSの事前準備、②params設定、③azd up/downによる基盤構築、
④企業ごとのハブ＆スポーク対応資料、という作業分担の③を担当する。
azdのhookから呼ばれ、設定・秘密ファイル・ログイン先・利用枠を確認し、
監査ログの保存先を先に作ってから、通常のazdによるコア構築へ引き渡す。
構築後は実Resource IDを記録し、証明書参照などを確認する。この記録を
撤去時にも使い、別環境や保存義務のある監査ログを誤って削除しない。
validateはローカル検査、capacityはAzure読取、register-providersはProviderの登録だけを行う。
構築hookはAzure変更を伴う。作成後の資源には料金が発生し得る。Graph操作や試験専用の
自動撤去タイマーは実装せず、撤去は明示的なazd downで行う。

preprovision引数（python3 scripts/deployment/lifecycle.py preprovision）の目的と実行内容:
azd upとazd provisionは同じ構築フローを使う。本体構築の前提条件を確認し、
監視・監査の保存先を先に構築してから、
.local/<environment>/generated/main.parameters.jsonを生成する。
  1. 設定を読み込み、必要なツール・環境設定・秘密情報・管理VM用SSH鍵を
     確認・準備する。準備済みの入力や鍵は再利用する。
  2. Azureのログイン先を照合し、必要なリソースプロバイダーと、構成で利用する
     EncryptionAtHost機能を登録する。
  3. APIM名の利用可否と、VM・モデルの利用枠などを確認する。
  4. 既存の監査ログ保存先・保持設定・ログ収集状態を確認し、再実行によって
     保護済みの保持設定や有効なログ収集を弱めないようにする。
  5. infra/main.bicepをmonitoringフェーズで実行し、5つのリソースグループ、
     証明書参照用マネージドID、監視・監査の保存先を先行構築する。
     完了後、実際のリソースIDなどを.local/<environment>/state/latest.jsonへ記録する。
  6. 監査ログの保持ロックを設定に応じて適用・確認し、Application Insightsの
     日次上限を設定する。
  7. 既存のNSG・ルート・APIM設定・PortalのCAの実在を再確認する。API公開時に
     追加されたFirewallの宛先も読み、今回の構築入力へ引き継ぐ。秘密情報を含む
     一時ファイルとして、アクセスを制限した.local/<environment>/generated/main.parameters.jsonを再生成する。
     更新前に、対象NSGの所有権と現在の規則を照合する。
正常終了すると、azd provisionが続いてVM・VNetなどの本体構築を行う。
この処理の途中で失敗した場合は、生成済みのmain.parameters.jsonを削除して停止する。

postprovision引数（python3 scripts/deployment/lifecycle.py postprovision）の目的と実行内容:
main.bicepによる基盤配備が成功した後、実際の構築結果を記録し、
必要な入口設定を仕上げる。このhookの完了までがazd provisionの処理に含まれる。
  1. azdの環境設定から、今回の本体配備名CORE_DEPLOYMENT_NAMEを取得する。
  2. その配備のoutputsをAzureから読み、リソースグループが設定した5つのRGと
     一致することを確認する。他の配備を名前から推測して利用しない。
  3. 実際のリソースIDなどを.local/<environment>/state/latest.jsonへ保存する。入口の仕上げが
     失敗しても、後の更新・撤去に必要な構築記録を残すため、先に保存する。
  4. 所有するAPIMの既定HTTPSエンドポイントと受信HTTP/2の設定を確認する。
     Named Valueの配置・Key Vault参照の確認は後続のGateway配備が担当する。
  5. 仕上げの確認結果を.local/<environment>/state/ingress-bootstrap.jsonへ保存する。
  6. Azure Public DNSを選んだ場合は、DNS用Subscriptionの公開ゾーンを照合し、
     GatewayとPortalのAエイリアスを今回のApp Gateway Public IPへ接続する。
     保存した参照先を読み直し、結果を.local/<environment>/state/public-dns.jsonへ記録する。
  7. 入口設定の処理はfinallyで.local/<environment>/generated/main.parameters.jsonを削除する。仕上げが
     失敗しても生成した秘密入り入力は回収し、元の保護ファイルは保持する。
正常終了すると、公開URLと基盤工程の完了を表示する。
PortalのCAは基盤の配備で初期イメージを使って作成する。
azd upとazd provisionは基盤工程で終了する。認証用の公開証明書をEntraへ登録してから
GatewayとPortalを順に個別配備する。
入口設定の反映確認と、通常API・Realtimeなどの実際の疎通試験も別の確認として扱う。
"""
from __future__ import annotations

import os
import sys

# CLI自身と子のPythonが公開ソースの横へbytecodeを書かないようにします。
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import copy
from datetime import datetime, timezone
from http.client import IncompleteRead
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

# azd hookからファイルを直接実行する場合も、呼出元の作業ディレクトリーに依存させない。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "deployment"

from .helpers.paths import (
    AZD_PROJECT_NAME, REPOSITORY, STANDARD_CONFIG_PROFILES, configuration_path,
    local_paths, private_output, private_parent,
)
from .helpers.azd_parameters import ARM_PARAMETERS_ENV, arm_parameters_reference, complete_arm_parameters
from .helpers.registry_naming import registry_name
from .helpers.configuration import (
    NOTIFICATION_PHASES,
    ConfigurationError, build_bicep_configuration, load_configuration, load_secret_inputs, require_bastion_client_sources,
)
from .firewall_ca import FirewallCa, selected_image as selected_firewall_ca_image
from .helpers.foundry_accounts import (
    AI_ACCOUNT_KEYS, ai_account_ids, ai_account_location, foundry_account_locations,
    published_foundry_models,
)
from .helpers.diagnostics import DiagnosticPreservationError, canonical_settings, ensure_management_patch_logs, prepare_settings
from .helpers.public_dns import configure_public_dns, verify_acme_delegation
from .helpers.log_privacy import (
    ARCHIVE, EXPORT_TABLES, LogPrivacyError, audit_storage_account_name, ensure_workspace_link, foundry_audit_collectors,
    existing_workspace_link as read_workspace_privacy_link, resource_ids as log_privacy_resource_ids,
)
from .helpers.apim_preflight import verify_apim_name, ApimPreflightError
from .helpers.apim_naming import apim_instance_id
from .helpers.management_inventory import _guid as _management_guid
from .helpers.apim_generations import assert_current_instance, verify_state as verify_apim_state
from .helpers.capacity import verify_capacity
from .helpers.powershell_runtime import locate_powershell, powershell_environment
from .arm_response import DeploymentError, require_success, same_azure_location
from .existing_resources import (
    discover_existing_apim_egress_fqdns,
    discover_existing_apim_hostnames,
    discover_existing_network_security_groups,
    discover_existing_portal_app,
    discover_existing_route_table_routes,
)
from .helpers.ingress import (
    plan_secret_registration,
    prepare_secret as prepare_ingress_secrets,
    remove_secret as remove_ingress_secrets,
    verify_endpoint as verify_apim_endpoint,
)
from .helpers.fixed_nsg import FixedNsgError, verify_fixed_nsg_before_deployment, verify_fixed_nsg_after_deployment
from .helpers.pii_foundation import verify_receipt_store
from .helpers.subnet_names import SUBNET_NAMES
from .helpers.portal_gateway import gateway_id, require_appgw_backend_tls_ready, require_audit_backend_healthy
from .helpers.private_permissions import (
    check_private_permissions,
    protect_new_path,
)

ROOT = REPOSITORY
PROJECT_NAME = AZD_PROJECT_NAME
PROVIDERS = (
    "Microsoft.Network", "Microsoft.ManagedIdentity", "Microsoft.KeyVault",
    "Microsoft.CognitiveServices", "Microsoft.ApiManagement",
    "Microsoft.OperationalInsights", "Microsoft.Insights", "Microsoft.Storage",
    "Microsoft.Compute", "Microsoft.AlertsManagement",
    "Microsoft.App", "Microsoft.ContainerRegistry", "Microsoft.Sql", "Microsoft.EventHub", "Microsoft.DocumentDB",
    "Microsoft.Authorization", "Microsoft.Resources",
)
PROVIDER_STATES = {"Registered", "Registering", "NotRegistered", "Unregistered", "Unregistering"}


def require_core_appgw_ready(config, transport):
    """通常のHTTPS検査を行い、初回B2の所有済み未完了要求だけ再開できるようにする。"""
    try:
        return require_appgw_backend_tls_ready(config, transport, allow_new=True)
    except ValueError as tls_error:
        workspace = local_paths(config, ROOT)
        path = workspace.checked(workspace.state / "public-ingress-pending.json")
        try:
            check_private_permissions(path)
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise tls_error from None
        if not isinstance(state, dict):
            raise
        plan = state.get("gatewayPlan")
        monitoring = state.get("ingressMonitoringPlan")
        if (any(state.get(key) != config[key] for key in ("subscriptionId", "tenantId", "resourceStem"))
                or state.get("resourceGroupNames") != config["resourceGroupNames"]
                or state.get("apimInstanceId") != apim_instance_id(config)
                or not isinstance(plan, dict) or not isinstance(monitoring, dict)):
            raise
        resource = public_ingress_deployment_id(config)
        request = transport.request("GET", resource + "?api-version=2022-09-01")
        observed = request.get("body") or {}
        properties = observed.get("properties", {})
        saved = properties.get("parameters") or {}
        if (request.get("statusCode") != 200
                or str(observed.get("id", "")).casefold() != resource.casefold()
                or observed.get("tags", {}).get("azd-env-name") != config["environmentName"]
                or properties.get("provisioningState") not in ("Accepted", "Running", "Creating", "Updating", "Failed")
                or saved.get("gatewayPlan", {}).get("value") != plan
                or saved.get("ingressMonitoringPlan", {}).get("value") != monitoring):
            raise
        identity = gateway_id(config)
        current = transport.request("GET", identity + "?api-version=2024-05-01")
        gateway = current.get("body") or {}
        if (current.get("statusCode") != 200 or str(gateway.get("id", "")).casefold() != identity.casefold()
                or (gateway.get("tags") or {}).get("azd-env-name") != config["environmentName"]
                or (gateway.get("tags") or {}).get("azd-product") != config["productName"]
                or gateway.get("properties", {}).get("provisioningState") not in ("Creating", "Updating", "Failed")):
            raise
        return {"newGateway": True, "certificateReleasePending": True,
                "initialRoleRetry": _initial_gateway_retry(config, observed, plan, monitoring)}


def require_certificate_registry_ready(config, transport):
    """既存の非公開ACRの設定を変える前にB2の対応条件を照合する。"""
    from .helpers.certificate_image import REGISTRY_API, ensure_private_registry

    resource = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"
                f"/providers/Microsoft.ContainerRegistry/registries/{registry_name(config['resourceStem'])}")
    response = transport.request("GET", resource + "?api-version=" + REGISTRY_API)
    observed = require_success(response, "Inspect existing private certificate registry", allowed=(200, 404))
    if response["statusCode"] == 404:
        return
    if not isinstance(observed, dict) or str(observed.get("id", "")).casefold() != resource.casefold():
        raise DeploymentError("The existing private registry response identifies another resource")
    tags = observed.get("tags")
    if (not isinstance(tags, dict) or tags.get("azd-product") != config["productName"]
            or tags.get("azd-env-name") != config["environmentName"]):
        raise DeploymentError("The existing private registry does not match the selected environment")
    try:
        ensure_private_registry(observed)
    except ValueError as error:
        raise DeploymentError(str(error)) from None


def verify_core_network_before_deployment(config: dict, transport) -> dict | None:
    """App GatewayのHTTPS構成と既存の固定NSGを確認する。"""
    gateway = require_core_appgw_ready(config, transport)
    try:
        verify_fixed_nsg_before_deployment(config, transport)
    except FixedNsgError as error:
        raise DeploymentError(str(error)) from None
    return gateway.get("initialRoleRetry")


def verify_core_network_after_deployment(config: dict, transport) -> None:
    """NSGカタログの対象規則とサブネットの関連付けを読み戻す。"""
    try:
        verify_fixed_nsg_after_deployment(config, transport)
    except FixedNsgError as error:
        raise DeploymentError(str(error)) from None


class NoRedirect(HTTPRedirectHandler):
    """ARMトークンを別の接続先へ転送しないHTTPハンドラー。"""
    def redirect_request(self, request, fp, code, message, headers, new_url):
        # ARMトークンを別のURLへ送る必要はないため、転送を許可しない。
        """リダイレクトを拒否し、最初に検査したARM接続先だけへ要求する。"""
        return None


def _application_insights_failure(arguments: list[str], stdout: str) -> dict | None:
    """既知の日次上限helperの固定失敗形式だけを受け取り、外部値を返さない。"""
    expected = ["-NoLogo", "-NoProfile", "-File",
                str(ROOT / "scripts/deployment/helpers/set-app-insights-cap.ps1")]
    if (arguments[1:] != expected or Path(arguments[0]).name.lower() not in {"pwsh", "pwsh.exe"}
            or not isinstance(stdout, str)):
        return None
    try:
        if len(stdout.encode("utf-8")) > 4096:
            return None
        def unique_fields(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate failure field")
                result[key] = value
            return result
        failure = json.loads(stdout, object_pairs_hook=unique_fields)
    except (ValueError, UnicodeError):
        return None
    allowed = {"status", "stage", "code", "requiredDependency"}
    if (not isinstance(failure, dict) or not {"status", "stage", "code"}.issubset(failure)
            or set(failure) - allowed or failure["status"] != "failed"
            or failure["code"] != "ApplicationInsightsDailyCapFailed"
            or not isinstance(failure["stage"], str)
            or failure["stage"] not in {"dependencies", "input", "authentication", "configure", "readback"}):
        return None
    if "requiredDependency" in failure:
        dependencies = {"Az.Accounts", "Az.ApplicationInsights", "Connect-AzAccount",
                        "Disable-AzContextAutosave", "Get-AzContext", "Disconnect-AzAccount",
                        "Invoke-AzRestMethod", "Set-AzApplicationInsightsDailyCap",
                        "Connect-AzAccount.AccessToken", "Connect-AzAccount.Scope",
                        "Set-AzApplicationInsightsDailyCap.ResourceGroupName",
                        "Set-AzApplicationInsightsDailyCap.Name",
                        "Set-AzApplicationInsightsDailyCap.SubscriptionId",
                        "Set-AzApplicationInsightsDailyCap.DailyCapGB"}
        if (failure["stage"] != "dependencies" or not isinstance(failure["requiredDependency"], str)
                or failure["requiredDependency"] not in dependencies):
            return None
    return {"code": "ApplicationInsightsDailyCapFailed", "stage": failure["stage"]}


def run(arguments: list[str], *, payload: dict | None = None, environment: dict | None = None,
        timeout: float | None = None) -> dict:
    """子プロセスのJSON出力を受け取る。失敗時に資格情報を含み得る生出力を表示しない。"""
    tool_name = Path(arguments[0]).name
    if os.name == "nt" and arguments[0] == "az":
        compiler = None
        if arguments[1:3] == ["bicep", "build"]:
            # Azure CLIのWindows console変換を通すと日本語JSONがCP932になる版がある。
            # 同じ公式compilerを直接使い、Azure操作のCLI・Entra認証はWindows側に保つ。
            candidate = (environment or {}).get("BICEP_CLI") or os.environ.get("BICEP_CLI") or shutil.which("bicep")
            candidate = Path(candidate) if candidate else Path.home() / ".azure/bin/bicep.exe"
            if candidate.is_file():
                compiler = str(candidate)
        if compiler:
            build_arguments = list(arguments[3:])
            # standalone Bicepは--fileを持たず、同じファイルを位置引数で受け取る。
            if "--file" in build_arguments:
                build_arguments.remove("--file")
            arguments = [compiler, "build", *build_arguments]
        else:
            executable = shutil.which("az")
            if not executable:
                raise DeploymentError("Install Azure CLI on Windows before deployment")
            launcher = Path(executable)
            msi_python = launcher.parent.parent / "python.exe"
            if (launcher.name.casefold() == "az.cmd" and launcher.parent.name.casefold() == "wbin"
                    and msi_python.is_file()):
                # MSI の az.cmd は Python を隔離モードで起動するため、環境変数で
                # 指定した UTF-8 を無視します。公式 CLI を同じ Python から UTF-8 で起動します。
                arguments = [str(msi_python), "-IB", "-X", "utf8", "-m", "azure.cli", *arguments[1:]]
                environment = {**(environment or {}), "AZ_INSTALLER": "MSI"}
            else:
                arguments = [executable, *arguments[1:]]
    if os.name == "nt":
        environment = {**os.environ, **(environment or {}),
                       "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(arguments, cwd=ROOT, text=True, capture_output=True, env=environment,
                            encoding="utf-8" if os.name == "nt" else None,
                            input=None if payload is None else json.dumps(payload), timeout=timeout)
    if result.stdout is None:
        raise DeploymentError(f"{tool_name} output could not be read")
    if result.returncode:
        if "-CheckDependencies" in arguments:
            try:
                dependency = json.loads(result.stdout).get("requiredDependency")
            except (ValueError, AttributeError):
                dependency = None
            if dependency in ("Az.Accounts", "Az.ApplicationInsights"):
                raise DeploymentError(f"Install the required PowerShell module: {dependency}")
        failure = _application_insights_failure(arguments, result.stdout)
        if failure is not None:
            raise DeploymentError(
                f"Application Insights daily-cap helper failed: {failure['code']} "
                f"(stage={failure['stage']}); external command output suppressed"
            )
        raise DeploymentError(f"{tool_name} operation failed; review the corresponding deployment in Azure (secret output suppressed)")
    try:
        return json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError as error:
        raise DeploymentError("Command returned an unexpected non-JSON response") from error


def protected_json(path: Path, value: dict) -> None:
    """所有者だけが読める一時ファイルへ書き、置換によって途中までのJSONを残さない。"""
    path = private_parent(path)
    if os.name == "nt":
        check_private_permissions(path.parent, directory=True)
    handle, temporary = tempfile.mkstemp(prefix=".core-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            # Establish the owning context before ACL/chmod checks, so an ACL
            # failure closes the descriptor before the empty node is removed.
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            else:
                protect_new_path(Path(temporary))
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_arm_parameters(config: dict, document: dict) -> None:
    """秘密を保護生成物へ保存し、azdへは環境別の相対パスだけを渡す。"""
    protected_json(local_paths(config, ROOT).parameters, complete_arm_parameters(document))
    run(["azd", "env", "set", ARM_PARAMETERS_ENV, arm_parameters_reference(config["environmentName"]),
         "--environment", config["environmentName"]])


def check_parameter_bridge(config: dict) -> None:
    """Azure変更前に、秘密なしの合成入力でBicep bridgeの実読取を確かめる。"""
    override = os.environ.get("BICEP_CLI")
    executable = override or shutil.which("bicep") or str(Path.home() / ".azure/bin" / ("bicep.exe" if os.name == "nt" else "bicep"))
    if not Path(executable).is_file() or not os.access(executable, os.X_OK):
        raise DeploymentError("Install Bicep CLI and set BICEP_CLI before deployment")
    target = local_paths(config, ROOT).parameters
    expected = complete_arm_parameters(parameters(config, "core"))
    protected_json(target, expected)
    try:
        environment = {**os.environ, ARM_PARAMETERS_ENV: arm_parameters_reference(config["environmentName"])}
        result = run([executable, "build-params", str(ROOT / "infra/main.bicepparam"),
                      "--stdout", "--no-restore"], environment=environment)
        if json.loads(result.get("parametersJson", "{}")) != expected:
            raise DeploymentError("Bicep parameter bridge did not reproduce the selected inputs; use a compatible Bicep CLI")
    finally:
        target.unlink(missing_ok=True)


def arm_access_token(subscription: str, tenant: str) -> dict:
    # Azure CLIでは--subscriptionと--tenantを同時指定できない。サブスクを指定して
    # 取得した後に両方のIDを照合し、認証先を曖昧にしない。
    """指定サブスクのARMトークンを取得し、返されたテナントとサブスクを再照合する。"""
    auth = run(["az", "account", "get-access-token", "--subscription", subscription,
                "--resource", "https://management.azure.com/", "-o", "json"])
    if (str(auth.get("subscription", "")).lower() != subscription.lower()
        or str(auth.get("tenant", "")).lower() != tenant.lower()
        or not isinstance(auth.get("accessToken"), str) or not auth["accessToken"]):
        raise DeploymentError("Azure token does not match the configured tenant/subscription")
    return auth


def parameters(config: dict, phase: str, *, secrets: dict | None = None,
               manage_policies: bool = True, preserve_collection: bool = False,
               preserve_agent_content_export: bool = False,
               retained_policy_ids: list[str] | None = None,
               existing_nsg_names: list[str] | None = None,
               existing_route_table_routes: dict | None = None,
               existing_apim_hostname_configurations: dict | None = None,
               existing_apim_custom_properties: dict | None = None,
               existing_management_vm: dict | None = None,
               existing_portal_app: bool = False,
               existing_alert_routes: list[str] | None = None,
               existing_apim_egress_fqdns: list[str] | None = None,
               existing_workspace_privacy_dcr_id: str = "",
               app_insights_local_auth_disabled: bool = False,
               diagnostic_setting_properties: dict | None = None) -> dict:
    """公開設定と必要時だけ秘密入力をまとめ、Bicep用パラメーター形式へ変換する。"""
    configuration = build_bicep_configuration(config)
    # 管理VMの割当は公開設定から受け取らず、当該VMの読取結果だけから生成する。
    if (any(key.casefold() == "existinguserassignedidentities" for key in configuration["management"])
            or any(key.casefold() == "configuration" for key in secrets or {})):
        raise DeploymentError("Management identity assignments must come from the existing VM")
    if existing_management_vm:
        if phase != "core" or (secrets or {}).get("managementAdminPassword"):
            raise DeploymentError("Cannot use an existing VM binding for a new deployment")
        configuration["management"]["existingUserAssignedIdentities"] = _management_identity_ids(
            config, existing_management_vm)
    configuration["services"].pop("modelDeployments", None)
    configuration["monitoring"].pop("operatorEmailAddresses")
    # 検証済みの既存宛先は内部の生成集合だけへ引き継ぐ。元のparamsやAPI定義を
    # 書き換えず、基盤再up時も公開済みAPI・構築後の手動追加先を維持する。
    if phase == "core":
        if existing_alert_routes:
            configuration["monitoring"]["existingAlertRoutes"] = list(existing_alert_routes)
        allowed = configuration["generatedApimServiceFqdns"]
        known = {host.casefold() for host in allowed}
        for host in existing_apim_egress_fqdns or []:
            if host.casefold() not in known:
                allowed.append(host)
                known.add(host.casefold())
    canonical_diagnostics = canonical_settings(configuration, phase, preserve_collection)
    diagnostics = ({key: item["properties"] for key, item in canonical_diagnostics.items()}
                   if diagnostic_setting_properties is None else copy.deepcopy(diagnostic_setting_properties))
    if not isinstance(diagnostics, dict) or set(diagnostics) != set(canonical_diagnostics):
        raise DeploymentError("Generated infrastructure diagnostic properties are incomplete")
    secure_inputs = {key: value for key, value in (secrets or {}).items() if key != "dnsPluginArgumentsJson"}
    values = {"configuration": configuration, "phase": phase,
              "manageAuditImmutabilityPolicies": manage_policies,
              "retainedAuditImmutabilityPolicyIds": list(retained_policy_ids or []),
              "preserveAuditCollection": preserve_collection, "preserveAgentContentExport": preserve_agent_content_export,
              "appInsightsLocalAuthDisabled": app_insights_local_auth_disabled,
              "diagnosticSettingProperties": diagnostics, **secure_inputs,
              "existingNetworkSecurityGroupNames": list(existing_nsg_names or []),
              "existingRouteTableRoutes": copy.deepcopy(existing_route_table_routes or {}),
              "existingApimHostnameConfigurations": copy.deepcopy(existing_apim_hostname_configurations or {}),
              "existingApimCustomProperties": copy.deepcopy(existing_apim_custom_properties or {}),
              "existingPortalApp": existing_portal_app,
              "existingWorkspaceDataCollectionRuleResourceId": existing_workspace_privacy_dcr_id}
    settings = config["monitoring"].get("notificationSettings")
    if settings:
        values["notificationSettings"] = copy.deepcopy(settings)
    return arm_parameter_document(values)


def arm_parameter_document(values: dict) -> dict:
    """Serialize parameter values for an ARM deployment."""
    return {"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
            "contentVersion": "1.0.0.0", "parameters": {key: {"value": value} for key, value in values.items()}}


def _management_vm_id(config: dict) -> str:
    group = config["resourceGroupNames"]["maint"]
    return (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{group}"
            f"/providers/Microsoft.Compute/virtualMachines/vm-{config['resourceStem']}-management")


def _management_identity_ids(config: dict, binding: dict) -> dict:
    """同一VMの実割当を検証し、読取専用のprincipalIdやclientIdはPUTに含めない。"""
    if (not isinstance(binding, dict)
            or str(binding.get("id", "")).casefold() != _management_vm_id(config).casefold()
            or str(binding.get("tenantId", "")).casefold() != config["tenantId"].casefold()
            or not all(_management_guid(binding.get(k)) for k in ("vmId", "tenantId", "principalId"))):
        raise DeploymentError("Management VM identity belongs to another VM or tenant")
    assigned = binding.get("userAssignedIdentities")
    expected = ["systemassigned", "userassigned"] if assigned else ["systemassigned"]
    actual = sorted(part.strip().casefold() for part in str(binding.get("type")).split(","))
    if actual != expected or not isinstance(assigned, dict):
        raise DeploymentError("Unexpected management VM identity type or assignments")
    scope = re.escape(f"/subscriptions/{config['subscriptionId']}/resourceGroups/")
    pattern = (scope + r"[\w().-]{1,90}(?<!\.)/providers/Microsoft\.ManagedIdentity/"
               r"userAssignedIdentities/[a-z0-9][a-z0-9_-]{2,127}")
    seen = set()
    for path, entry in assigned.items():
        if (not isinstance(path, str) or not re.fullmatch(pattern, path, re.IGNORECASE | re.ASCII)
                or path.casefold() in seen or not isinstance(entry, dict)
                or str(entry.get("tenantId", config["tenantId"])).casefold() != config["tenantId"].casefold()
                or not all(_management_guid(entry.get(k)) for k in ("principalId", "clientId"))):
            raise DeploymentError("Unexpected management VM user-assigned identity")
        seen.add(path.casefold())
    return {path: {} for path in assigned}


def _prepare_windows_bootstrap(config: dict, transport: ArmTransport, *, existing_vm_out: dict | None = None,
                               recorded_vm: dict | None = None) -> str:
    """固定名の新規Windows VMにだけ、初期化で失効するランダムパスワードを渡す。"""
    if existing_vm_out is not None and existing_vm_out:
        raise DeploymentError("Management VM discovery requires an empty result")
    if recorded_vm is not None and not isinstance(recorded_vm, dict):
        raise DeploymentError("Invalid management VM deployment record")
    vm_id = _management_vm_id(config)
    group_id = vm_id.rsplit("/providers/", 1)[0]
    response = transport.request("GET", group_id + "?api-version=2024-03-01")
    group = require_success(response, "Read management VM parent ownership", allowed=(200, 404))
    owned_tags = {"azd-product": config["productName"], "azd-env-name": config["environmentName"]}
    if response["statusCode"] == 200:
        tags = group.get("tags", {})
        if (str(group.get("id", "")).casefold() != group_id.casefold()
                or not same_azure_location(group.get("location"), config["location"])
                or tags.get("module") != "maint"
                or any(tags.get(key) != value for key, value in owned_tags.items())):
            raise DeploymentError("The management group does not belong to the selected environment")
    vm_response = transport.request("GET", vm_id + "?api-version=2024-11-01")
    vm = require_success(vm_response, "Read existing management VM", allowed=(200, 404))
    if vm_response["statusCode"] == 404:
        if recorded_vm:
            raise DeploymentError("The recorded management VM is missing")
        return "aA7!" + token_urlsafe(32)
    properties = vm.get("properties", {})
    if (response["statusCode"] != 200 or str(vm.get("id", "")).casefold() != vm_id.casefold()
            or str(vm.get("name", "")).casefold() != vm_id.rsplit("/", 1)[1].casefold()
            or str(vm.get("type", "")).casefold() != "microsoft.compute/virtualmachines"
            or vm.get("tags", {}).get("module") != "maint"
            or not same_azure_location(vm.get("location"), config["location"])
            or any(vm.get("tags", {}).get(key) != value for key, value in owned_tags.items())
            or properties.get("storageProfile", {}).get("osDisk", {}).get("osType") != "Windows"
            or properties.get("osProfile", {}).get("adminUsername", "").casefold() != config["management"]["adminUsername"].casefold()):
        raise DeploymentError("The existing fixed management VM is not the selected Windows management VM")
    identity = vm.get("identity")
    if not isinstance(identity, dict):
        raise DeploymentError("Cannot confirm the existing management VM identity")
    assigned = identity.get("userAssignedIdentities")
    binding = {"id": vm["id"], "vmId": properties.get("vmId"), "type": identity.get("type"),
               "tenantId": identity.get("tenantId"), "principalId": identity.get("principalId"),
               "userAssignedIdentities": {} if assigned is None else assigned}
    _management_identity_ids(config, binding)
    if recorded_vm and any(str(recorded_vm.get(key, "")).casefold() != binding[key].casefold()
                           for key in ("id", "vmId", "principalId", "tenantId")):
        raise DeploymentError("The existing management VM does not match the recorded VM")
    if existing_vm_out is not None:
        existing_vm_out.update(copy.deepcopy(binding))
    return ""


def _require_windows_management_ready(config: dict, outputs: dict, transport: ArmTransport) -> None:
    vm_id = _management_vm_id(config)
    if str(outputs.get("managementVm", {}).get("id", "")).casefold() != vm_id.casefold():
        raise DeploymentError("Deployment outputs do not identify the selected Windows management VM")
    command = vm_id + "/runCommands/configure-windows-management"
    response = transport.request("GET", command + "?api-version=2024-11-01&$expand=instanceView")
    body = require_success(response, "Read Windows management guest configuration")
    view = body.get("properties", {}).get("instanceView", {})
    if (str(body.get("id", "")).casefold() != command.casefold()
            or view.get("executionState") != "Succeeded" or view.get("exitCode") != 0
            or "Windows management configuration verified." not in str(view.get("output", "")).splitlines()):
        raise DeploymentError("Windows event audit, host time synchronization, and recovery account initialization are not verified")


def _arm_success_body(method, parsed, request_body, response_headers, content):
    """明示したAPIM rawxml読取だけを、既存検証が使うproperties形式へそろえる。"""
    content_types = [value.split(";", 1)[0].strip().lower() for name, value in response_headers.items()
                     if name.lower() == "content-type" and isinstance(value, str)]
    raw_path = re.fullmatch(
        r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.ApiManagement/service/[^/]+/"
        r"(?:(?:apis/[^/]+/(?:operations/[^/]+/)?|products/[^/]+/)?policies/policy|policyFragments/[^/]+)",
        parsed.path, re.IGNORECASE)
    raw_requested = (method == "GET" and request_body is None and raw_path is not None
                     and parse_qs(parsed.query).get("format") == ["rawxml"])
    if raw_requested and content_types == ["application/vnd.ms-azure-apim.policy.raw+xml"]:
        try:
            value = content.decode("utf-8")
            if "<!DOCTYPE" in value.upper() or "<!ENTITY" in value.upper():
                raise ValueError("Unsafe policy XML")
            root = ET.fromstring(value)
            expected_root = "fragment" if "/policyfragments/" in parsed.path.lower() else "policies"
            if root.tag != expected_root:
                raise ValueError("Unexpected policy XML root")
        except (UnicodeError, ValueError, ET.ParseError):
            raise DeploymentError("ARM returned invalid APIM raw policy XML") from None
        return {"properties": {"format": "rawxml", "value": value}}
    # 別providerのXMLや不正なJSONを、APIM policyとして受け入れない。
    return json.loads(content) if content else None


class ArmTransport:
    """指定サブスクリプションのARMだけへ接続する。トークンはメモリー内に保持する。"""
    # 標準handlerは要求・接続・応答を呼出しごとに作り、token更新だけをlockします。
    # 独立GETの照合を並行化しても、変更要求は呼出し側で順に実行します。
    supports_concurrent_reads = True

    def __init__(self, config: dict):
        """接続先のサブスク・テナントを固定し、リダイレクトしないクライアントを用意する。"""
        self.subscription = config["subscriptionId"]
        self.tenant = config["tenantId"]
        self.token = None
        self.expires = 0
        self._token_lock = threading.Lock()
        self.opener = build_opener(NoRedirect())

    def request(self, method: str, path: str, body=None, headers=None, *, timeout=120) -> dict:
        """対象ホストとサブスクを検査し、必要時だけトークンを更新してARM要求を送る。

        HTTPエラーは状態と構造化した応答として返す。本文のないGETだけは、通信断と
        一時的なHTTPエラーを合わせて最大3回試す。変更要求の応答が消えた場合は、
        資源状態を確認できるよう停止する。
        """
        uri = path if path.startswith("https://") else "https://management.azure.com" + path
        parsed = urlparse(uri)
        if parsed.scheme != "https" or parsed.hostname != "management.azure.com" or parsed.username is not None or parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment:
            raise DeploymentError("An ARM operation targeted an unsupported host")
        if not parsed.path.lower().startswith(f"/subscriptions/{self.subscription}/".lower()):
            raise DeploymentError("An ARM operation targeted a different subscription")
        if time.time() + 120 >= self.expires:
            # 並行する独立GETでもtoken取得は1回。HTTP要求そのものはこのlockで囲みません。
            with self._token_lock:
                if time.time() + 120 >= self.expires:
                    auth = arm_access_token(self.subscription, self.tenant)
                    self.token = auth["accessToken"]
                    self.expires = float(auth.get("expires_on", time.time() + 600))
        request_headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json", **(headers or {})}
        request = Request(uri, method=method, headers=request_headers,
                          data=None if body is None else json.dumps(body).encode())
        # 配備開始後の状態確認もGETなので、通信断から復帰して同じ配備を確認できます。
        # PUT/POST/PATCH/DELETEは受付済みの可能性があるため、この層では再送しません。
        attempts = 3 if method == "GET" and body is None else 1
        for attempt in range(attempts):
            try:
                with self.opener.open(request, timeout=timeout) as response:
                    content = response.read()
                    response_headers = dict(response.headers)
                    return {"statusCode": response.status, "headers": response_headers,
                            "body": _arm_success_body(method, parsed, body, response_headers, content)}
            except HTTPError as error:
                response_headers = dict(error.headers or {})
                if error.code in (408, 429, 500, 502, 503, 504) and attempt + 1 < attempts:
                    delay = attempt + 1
                    retry_after = [value for name, value in response_headers.items()
                                   if name.lower() == "retry-after"]
                    if retry_after:
                        hint = retry_after[0]
                        digits = hint.strip(" \t") if isinstance(hint, str) else ""
                        if not re.fullmatch(r"[0-9]+", digits):
                            delay = None
                        else:
                            digits = digits.lstrip("0")
                            seconds = int(digits or "0") if len(digits) <= 2 else 11
                            # 長い待機指示を短縮しない。未対応の指示も元応答を返す。
                            delay = max(delay, seconds) if seconds <= 10 else None
                    if delay is not None:
                        # 読取だけの共通attempt予算を使い、指定された秒数以上待つ。
                        # 再試行するエラー本文は読まない。
                        error.close()
                        print(f"Azure管理APIの読み取りを再試行します（{attempt + 2}/{attempts}、"
                              f"HTTP {error.code}、{delay}秒後）。", file=sys.stderr, flush=True)
                        time.sleep(delay)
                        continue
                # 応答メッセージには入力が含まれ得るため、生のエラー本文を表示しない。
                try:
                    content = json.loads(error.read())
                except (ValueError, OSError):
                    content = None
                finally:
                    error.close()
                return {"statusCode": error.code, "headers": response_headers, "body": content}
            except (URLError, TimeoutError, ConnectionError, IncompleteRead, ssl.SSLError) as error:
                reason = error.reason if isinstance(error, URLError) else error
                certificate_failure = isinstance(reason, ssl.SSLCertVerificationError)
                cause = ("certificate-verification" if certificate_failure else
                         "timeout" if isinstance(reason, TimeoutError) else
                         "tls" if isinstance(reason, ssl.SSLError) else
                         "connection" if isinstance(reason, ConnectionError) else
                         "incomplete-response" if isinstance(reason, IncompleteRead) else "transport")
                if not certificate_failure and attempt + 1 < attempts:
                    print(f"Azure管理APIの読み取りを再試行します（{attempt + 2}/{attempts}、{cause}）。",
                          file=sys.stderr, flush=True)
                    time.sleep(attempt + 1)
                    continue
                # URLクエリー・HTTPヘッダー・要求本文・外部例外本文には秘密があり得ます。
                # 表示するのはARM資源のパスと固定の原因区分だけです。
                action = ("read request could not be completed" if method == "GET" else
                          "resource state must be checked before retry")
                raise DeploymentError(f"ARM {method} {parsed.path} connection failed ({cause}); {action}") from error


def local_preflight(config: dict, *, check_power_shell: bool = True) -> None:
    """選択環境・依存関係を検査し、パラメーター橋渡しをAzure操作前に確認する。"""
    # Bicep consumes the reviewed static rendering. Stop before any Azure write
    # if input types/API routes changed without regenerating that source asset.
    from validation.waf_contracts import render as check_waf_contract_manifest
    try:
        check_waf_contract_manifest(check=True)
    except (ValueError, OSError, KeyError, TypeError) as error:
        raise DeploymentError("Regenerate and review the WAF input-contract manifest before deployment") from error
    # 選択先の食い違いはプロセス起動より先に検出する。誤った環境での
    # Azure要求だけでなく、不要なpackage buildも開始させない。
    environment_name = os.environ.get("AZURE_ENV_NAME")
    if environment_name and environment_name != config["environmentName"]:
        raise DeploymentError("The selected azd environment name differs from configuration.environmentName")
    for variable, key in (("AZURE_SUBSCRIPTION_ID", "subscriptionId"), ("AZURE_TENANT_ID", "tenantId")):
        if os.environ.get(variable) and os.environ[variable].lower() != config[key].lower():
            raise DeploymentError(f"{variable} differs from the selected configuration")
    for command in ("az", "azd", "ssh-keygen"):
        if shutil.which(command) is None:
            raise DeploymentError(f"Install {command} before deployment")
    if check_power_shell:
        try:
            executable = locate_powershell()
        except RuntimeError as error:
            raise DeploymentError(str(error)) from error
        run([executable, "-NoLogo", "-NoProfile", "-File", str(ROOT / "scripts/deployment/helpers/set-app-insights-cap.ps1"), "-CheckDependencies"], environment=powershell_environment(executable))

    # パラメーター読取の互換性を、RP登録や監視資源作成より前に実測する。
    check_parameter_bridge(config)


def azure_preflight(config: dict) -> None:
    """Azure CLIのログイン先が設定のテナント・サブスクと一致することを読む。"""
    account = run(["az", "account", "show", "--subscription", config["subscriptionId"], "-o", "json"])
    if account["id"].lower() != config["subscriptionId"].lower() or account["tenantId"].lower() != config["tenantId"].lower():
        raise DeploymentError("Azure login does not match the configured tenant/subscription")


def provider_registration_scope(source: Path) -> dict:
    """単独のRP登録では、保護されたparamsから配備先3項目と通知の構築段階だけを取り出す。"""
    protected = private_output(source, ROOT)
    if not protected.is_relative_to(ROOT / ".local"):
        raise DeploymentError("Provider registration requires a configuration under .local/<environment>")
    check_private_permissions(protected.parent, directory=True)
    try:
        raw = json.loads(protected.read_text(encoding="utf-8-sig"))
        scope = {key: raw[key] for key in ("environmentName", "subscriptionId", "tenantId")}
    except (OSError, KeyError, TypeError, ValueError):
        raise DeploymentError("Could not read the provider registration scope from the protected configuration") from None
    guid = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
    if any(not isinstance(scope[key], str) or not re.fullmatch(guid, scope[key])
           for key in ("subscriptionId", "tenantId")):
        raise DeploymentError("Provider registration requires explicit tenant and subscription IDs")
    monitoring = raw.get("monitoring", {})
    if not isinstance(monitoring, dict):
        raise DeploymentError("monitoring must be an object")
    if "notificationSettings" in monitoring:
        settings = monitoring["notificationSettings"]
        phase = settings.get("phase") if isinstance(settings, dict) else None
        if phase not in NOTIFICATION_PHASES:
            raise DeploymentError("monitoring.notificationSettings.phase must be one of " + ", ".join(NOTIFICATION_PHASES))
        scope["monitoring"] = {"notificationSettings": {"phase": phase}}
    return scope


def _existing_broker_sql_zone_mode(config: dict, transport: ArmTransport) -> bool | None:
    """Retain the confirmed live zone mode of an owned Broker DB on an automatic reapply."""
    stem = config["resourceStem"]
    name = f"sqldb-{stem}-credentials"
    resource_id = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}/"
                   f"providers/Microsoft.Sql/servers/sql-{stem}/databases/{name}")
    response = transport.request("GET", resource_id + "?api-version=2023-08-01")
    database = require_success(response, "Read current Broker SQL zone redundancy", allowed=(200, 404))
    if response["statusCode"] == 404:
        return None
    if not isinstance(database, dict):
        raise DeploymentError("The existing Broker SQL database or its zone redundancy could not be verified")
    tags = database.get("tags")
    expected_tags = {"azd-product": config["productName"], "azd-env-name": config["environmentName"]}
    properties = database.get("properties")
    if (str(database.get("id", "")).casefold() != resource_id.casefold()
            or database.get("name") != name
            or str(database.get("type", "")).casefold() != "microsoft.sql/servers/databases"
            or not same_azure_location(database.get("location"), config["location"])
            or not isinstance(tags, dict) or any(tags.get(key) != value for key, value in expected_tags.items())
            or not isinstance(properties, dict) or properties.get("status") != "Online"
            or type(properties.get("zoneRedundant")) is not bool):
        raise DeploymentError("The existing Broker SQL database or its zone redundancy could not be verified")
    return properties["zoneRedundant"]


def capacity_preflight(config: dict, transport: ArmTransport) -> dict:
    """有料資源を作る前に、同一環境の現在割当と追加必要量を調べて保存する。

    Foundry の配備容量とクォータはモデル個別配備で検査する。
    """
    scope = f"/subscriptions/{config['subscriptionId']}/resourceGroups/"
    vm_id = scope + config['resourceGroupNames']['maint'] + f"/providers/Microsoft.Compute/virtualMachines/vm-{config['resourceStem']}-management"
    vm_response = transport.request("GET", vm_id + "?api-version=2024-07-01")
    vm_body = require_success(vm_response, "Read current management VM allocation", allowed=(200, 404))
    vm = vm_body if vm_response["statusCode"] == 200 else None
    existing_receipts = verify_receipt_store(config, transport, require_ready=False)
    broker_zone_mode = (_existing_broker_sql_zone_mode(config, transport)
                        if config.get("credentialBroker", {}).get("zoneRedundant") == "auto" else None)
    report = verify_capacity(config, run, existing_resources={"vm": vm}, check_models=False,
                             existing_broker_sql_zone_redundant=broker_zone_mode,
                             check_build_worker=True)
    report["existingReceiptAccount"] = existing_receipts
    protected_json((local_paths(config, ROOT).state / "capacity.json"), report)
    if report["status"] != "verified":
        codes = sorted({issue["code"] for issue in report["issues"]})
        if "SQL_ZONE_REDUNDANCY_UNAVAILABLE" in codes:
            raise DeploymentError("Azure SQL zone-redundant provisioning is disabled for the selected subscription and region. "
                                  "Request Zone Redundant Access (Availability Zones) for SQL Database; "
                                  "see .local/<environment>/state/capacity.json")
        if "SQL_BROKER_ZONE_REDUNDANCY_UNVERIFIED" in codes:
            raise DeploymentError("Azure did not confirm the Broker SQL objective and zone-redundancy capability for the selected "
                                  "subscription and region; see .local/<environment>/state/capacity.json")
        raise DeploymentError("Foundation capacity is not ready: " + ", ".join(codes) + "; see .local/<environment>/state/capacity.json")
    return report


def _registration_run(arguments: list[str], *, namespace: str, stage: str) -> dict:
    """登録準備の失敗へ固定の操作文脈だけを加え、外部出力は持ち出さない。"""
    try:
        return run(arguments)
    except (DeploymentError, OSError):
        # この段階では課金資源の配備を開始していない。任意のstderrや応答から
        # 原因を推測せず、確認すべきサインイン・登録権限・状態を案内する。
        raise DeploymentError(
            f"Registration preparation failed: {namespace} ({stage}). "
            "Check Azure CLI sign-in, subscription registration permissions, and provider/feature registration state. "
            "Infrastructure deployment was not started by this operation (external command output suppressed)."
        ) from None


def ensure_host_encryption(config: dict) -> None:
    """一時Linuxワーカーに必要なホスト暗号化の登録を確認し、Computeへ反映する。

    RP登録と個別機能の登録は別です。機能登録済みなら再登録はせず、
    他の実行が登録中なら重ねて登録せず待ちます。失敗時はVM配備へ進みません。
    """
    subscription = config["subscriptionId"]
    arguments = ["--namespace", "Microsoft.Compute", "--name", "EncryptionAtHost",
                 "--subscription", subscription, "-o", "json"]

    def feature_state(stage: str) -> str:
        response = _registration_run(["az", "feature", "show", *arguments],
                                     namespace="Microsoft.Compute/EncryptionAtHost", stage=stage)
        properties = response.get("properties") if isinstance(response, dict) else None
        state = properties.get("state") if isinstance(properties, dict) else None
        if not isinstance(state, str) or state not in {"Registered", "Registering", "NotRegistered", "Unregistered", "Unregistering"}:
            raise DeploymentError("EncryptionAtHost registration state is not supported or could not be verified. Infrastructure deployment has not started")
        return state

    deadline = time.monotonic() + 1800
    state = feature_state("feature-show")
    if state != "Registered":
        print("Waiting for Microsoft.Compute/EncryptionAtHost registration before creating infrastructure resources.")
    requested = False
    while state != "Registered":
        if time.monotonic() >= deadline:
            raise DeploymentError("EncryptionAtHost registration is still pending. Retry infrastructure deployment after registration completes")
        if state in {"NotRegistered", "Unregistered"} and not requested:
            _registration_run(["az", "feature", "register", *arguments],
                              namespace="Microsoft.Compute/EncryptionAtHost", stage="feature-register")
            requested = True
        time.sleep(10)
        state = feature_state("feature-poll")

    # Refresh even if the feature was already registered: a previous execution
    # may have stopped between feature registration and provider propagation.
    # Do not use CLI --wait: bound both feature and RP polling by the same deadline.
    provider_arguments = ["--namespace", "Microsoft.Compute", "--subscription", subscription, "-o", "json"]
    if time.monotonic() >= deadline:
        raise DeploymentError("EncryptionAtHost provider refresh timed out. Infrastructure deployment has not started")
    _registration_run(["az", "provider", "register", *provider_arguments],
                      namespace="Microsoft.Compute", stage="provider-refresh-register")
    while True:
        response = _registration_run(["az", "provider", "show", *provider_arguments],
                                     namespace="Microsoft.Compute", stage="provider-refresh-poll")
        state = response.get("registrationState") if isinstance(response, dict) else None
        if state == "Registered":
            return
        if not isinstance(state, str) or state not in {"NotRegistered", "Registering", "Unregistering"}:
            raise DeploymentError("EncryptionAtHost provider refresh could not be verified. Infrastructure deployment has not started")
        if time.monotonic() >= deadline:
            raise DeploymentError("EncryptionAtHost provider refresh is still pending. Infrastructure deployment has not started")
        time.sleep(10)


def register_providers(config: dict) -> dict:
    """必要なResource Providerとホスト暗号化機能を登録し、登録完了を待つ。

    企業の別サブスクでも前提を取りこぼさないよう、手作業だけに依存しない。
    待機期限はこの操作の上限であり、環境の自動撤去期限ではない。
    """
    def provider_command(namespace: str, operation: str, stage: str):
        return _registration_run(
            ["az", "provider", operation, "--namespace", namespace,
             "--subscription", config["subscriptionId"], "-o", "json"],
            namespace=namespace, stage=stage,
        )

    def provider_state(namespace: str, stage: str) -> str:
        response = provider_command(namespace, "show", stage)
        state = response.get("registrationState") if isinstance(response, dict) else None
        if not isinstance(state, str) or state not in PROVIDER_STATES:
            raise DeploymentError(f"Resource provider registration state could not be verified: {namespace} ({stage}). "
                                  "Infrastructure deployment has not started")
        return state

    # Provider登録の待機上限であり、環境の寿命や自動撤去を制御する時間ではない。
    deadline = time.monotonic() + 1800
    required = PROVIDERS
    settings = config.get("monitoring", {}).get("notificationSettings", {})
    if settings.get("phase") in ("prepare", "link", "live"):
        required += ("Microsoft.Communication",)
    initial = {namespace: provider_state(namespace, "provider-show") for namespace in required}
    pending = {namespace: state for namespace, state in initial.items() if state != "Registered"}
    requested = []
    while pending:
        for namespace, state in pending.items():
            if state in {"NotRegistered", "Unregistered"} and namespace not in requested:
                provider_command(namespace, "register", "provider-register")
                requested.append(namespace)
        pending = {namespace: state for namespace in pending
                   if (state := provider_state(namespace, "provider-poll")) != "Registered"}
        if pending:
            if time.monotonic() >= deadline:
                raise DeploymentError("Resource provider registration is still pending: "
                                      + ", ".join(pending) + ". Infrastructure deployment has not started")
            time.sleep(10)
    ensure_host_encryption(config)
    return {"initialStates": initial, "registrationRequested": requested,
            "verifiedRegistered": list(required),
            "hostEncryptionPrepared": True}


def prepare_diagnostic_settings(config: dict, transport: ArmTransport, phase: str, preserve_collection=False) -> dict:
    """最初の監視PUTの前に、資材が管理する診断設定と転送の追加範囲を確認する。"""
    try:
        return prepare_settings(build_bicep_configuration(config), transport, phase, preserve_collection)
    except DiagnosticPreservationError as error:
        raise DeploymentError(str(error)) from None


def _monitoring_export_reapply_ready(config: dict, template: dict, deployment: dict, transport,
                                    phase_deadline: float, *, preserve_agent_content_export: bool = False) -> dict | None:
    """既知のExport単独失敗と、現在の所有・設定一致を確認した場合だけ再適用を認める。"""
    try:
        same = lambda a, b: isinstance(a, str) and isinstance(b, str) and a.casefold() == b.casefold()
        ids = log_privacy_resource_ids(config)
        scope = f"/subscriptions/{config['subscriptionId']}"
        root_id = scope + f"/providers/Microsoft.Resources/deployments/{config['resourceStem']}-monitoring"
        child = scope + f"/resourceGroups/{config['resourceGroupNames']['monitor']}/providers/Microsoft.Resources/deployments/{config['resourceStem']}-monitoring"
        properties = deployment.get('properties', {})
        error = properties.get('error', {})
        details = error.get('details', []) if isinstance(error, dict) else []
        if (not same(deployment.get('id'), root_id) or properties.get('provisioningState') != 'Failed'
                or not isinstance(error, dict) or error.get('code') != 'DeploymentFailed'
                or not isinstance(details, list) or len(details) != 1
                or details[0].get('code') != 'ResourceDeploymentFailure'
                or not same(details[0].get('target'), child) or details[0].get('details') not in (None, [])):
            return None
        nested = [item.get('properties', {}).get('template') for item in template.get('resources', [])
                  if item.get('type', '').casefold() == 'microsoft.resources/deployments'
                  and 'exportTables' in item.get('properties', {}).get('template', {}).get('variables', {})]
        if len(nested) != 1:
            return None
        resources = nested[0].get('resources', [])
        if isinstance(resources, dict):
            resources = resources.values()
        exports = [item for item in resources
                   if item.get('type', '').casefold() == 'microsoft.operationalinsights/workspaces/dataexports']
        export_expression = ("[if(parameters('preserveAgentContentExport'), concat(variables('exportTables'), "
                             "createArray(variables('archive').agentContentTable)), variables('exportTables'))]")
        if len(exports) != 1 or exports[0].get('properties', {}).get('tableNames') != export_expression:
            return None
        tables = (*EXPORT_TABLES, ARCHIVE['agentContentTable']) if preserve_agent_content_export else EXPORT_TABLES
        response = transport.request('GET', child + '/operations?api-version=2022-09-01')
        if response.get('statusCode') != 200 or not isinstance(response.get('body'), dict):
            return None
        page = response['body']; operations = page.get('value')
        if (page.get('nextLink') is not None or not isinstance(operations, list) or not 1 <= len(operations) <= 100
                or any(not isinstance(item, dict) or not isinstance(item.get('properties'), dict)
                       or item['properties'].get('provisioningState') not in ('Succeeded', 'Failed') for item in operations)):
            return None
        failed = [item['properties'] for item in operations if item['properties']['provisioningState'] == 'Failed']
        if len(failed) != 1:
            return None
        operation = failed[0]; target = operation.get('targetResource', {})
        message = operation.get('statusMessage', {})
        if isinstance(message, str):
            if len(message) > 4096:
                return None
            message = json.loads(message)
        failure = message.get('error', message) if isinstance(message, dict) else {}
        text = failure.get('message', '')
        if (not isinstance(target, dict) or not same(target.get('id'), ids['export'])
                or not same(target.get('resourceType'), 'Microsoft.OperationalInsights/workspaces/dataExports')
                or failure.get('code') != 'InvalidParameter' or failure.get('details') not in (None, [])
                or not isinstance(text, str) or len(text) > 4096
                or '404 (Not Found)' not in text or 'The workspace could not be found' not in text):
            return None
        workspace = transport.request('GET', ids['workspace'] + '?api-version=2023-09-01')
        body = workspace.get('body'); props = body.get('properties', {}) if isinstance(body, dict) else {}
        tags = body.get('tags', {}) if isinstance(body, dict) else {}
        if (workspace.get('statusCode') != 200 or not isinstance(body, dict)
                or not same(body.get('id'), ids['workspace']) or body.get('name') != 'log-' + config['resourceStem']
                or not same(body.get('type'), 'Microsoft.OperationalInsights/workspaces')
                or not same_azure_location(body.get('location'), config['location'])
                or tags.get('azd-product') != config['productName'] or tags.get('azd-env-name') != config['environmentName']
                or props.get('provisioningState') != 'Succeeded'
                or not isinstance(props.get('customerId'), str) or re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', props['customerId']) is None):
            return None
        previous = local_paths(config, ROOT).state / 'latest.json'
        if previous.exists():
            prior = json.loads(previous.read_text())
            if any(prior.get(key) != config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem')):
                return None
            known = prior.get('monitoring', {})
            if known.get('workspaceCustomerId') and (not same(known.get('workspaceId'), ids['workspace'])
                    or not same(known['workspaceCustomerId'], props['customerId'])):
                return None
        # 404だけをGETで待つ。300秒はsoft deadlineで、既存transportの処理中要求は
        # これを超え得る。元フェーズ期限は再PUT直前にも呼出元で再確認する。
        readiness_deadline = min(phase_deadline, time.monotonic() + 300)
        for probe in range(20):
            if time.monotonic() >= readiness_deadline:
                return None
            export = transport.request('GET', ids['export'] + '?api-version=2023-09-01')
            if export.get('statusCode') != 404:
                break
            remaining = readiness_deadline - time.monotonic()
            if probe == 19 or remaining <= 0:
                return None
            time.sleep(min(15, remaining))
        body = export.get('body'); props = body.get('properties', {}) if isinstance(body, dict) else {}
        names = props.get('tableNames', [])
        if (export.get('statusCode') != 200 or not isinstance(body, dict) or not same(body.get('id'), ids['export'])
                or props.get('enable') is not True or not same(props.get('destination', {}).get('resourceId'), ids['storage'])
                or not isinstance(names, list) or any(not isinstance(name, str) for name in names)
                or len(names) != len(set(names)) or set(names) != set(tables)):
            return None
        return {'failureKind': 'owned-export-workspace-404', 'operationCount': len(operations),
                'workspaceOwnedSucceeded': True, 'currentExportExactDesired': True,
                'exportReadinessProbes': probe + 1}
    except (DeploymentError, ValueError, OSError, KeyError, TypeError, AttributeError):
        return None


def _record_monitoring_reapply(config: dict, proof: dict) -> tuple[Path, dict]:
    """再PUTの前に、最初の失敗と一回限りの意図を所有者限定ファイルへ同期保存する。"""
    directory = private_parent(local_paths(config, ROOT).state / 'monitoring-reapply.json').parent
    handle, name = tempfile.mkstemp(prefix='monitoring-reapply-', suffix='.json', dir=directory)
    record = {**proof, 'status': 'reapply-intent', 'initialDeploymentState': 'Failed',
              'maximumAdditionalPuts': 1, 'additionalPutAttempts': 1,
              'observedAtUtc': datetime.now(timezone.utc).isoformat()}
    with os.fdopen(handle, 'w') as stream:
        if os.name != 'nt':
            os.fchmod(stream.fileno(), 0o600)
        else:
            protect_new_path(Path(name))
        json.dump(record, stream, indent=2); stream.write('\n')
        stream.flush(); os.fsync(stream.fileno())
    if os.name != 'nt':
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return Path(name), record


def deploy_monitoring(config: dict, *, preserve_collection: bool,
                      preserve_agent_content_export: bool = False,
                      app_insights_local_auth_disabled: bool = False,
                      retained_policy_ids: list[str] | None = None,
                      diagnostic_setting_properties: dict | None = None) -> dict:
    """監視の先行配備を実行し、Azureが成功を返してから出力を渡す。"""
    template = run(["az", "bicep", "build", "--file", str(ROOT / "infra/main.bicep"), "--stdout"])
    path = (f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Resources/"
            f"deployments/{config['resourceStem']}-monitoring?api-version=2022-09-01")
    transport = ArmTransport(config)
    if diagnostic_setting_properties is None:
        diagnostic_setting_properties = prepare_diagnostic_settings(config, transport, "monitoring", preserve_collection)
    inputs = parameters(
        config, "monitoring",
        retained_policy_ids=retained_policy_ids,
        preserve_collection=preserve_collection,
        preserve_agent_content_export=preserve_agent_content_export,
        app_insights_local_auth_disabled=app_insights_local_auth_disabled,
        existing_workspace_privacy_dcr_id=read_workspace_privacy_link(config, transport),
        diagnostic_setting_properties=diagnostic_setting_properties,
    )
    # azdと同じ所有タグを付け、前処理で中断しても通常のdownで撤去できるようにする。
    request_body = {
        "location": config["location"],
        "tags": {"azd-env-name": config["environmentName"], "azd-project-name": PROJECT_NAME, "azd-layer-name": ""},
        "properties": {"mode": "Incremental", "template": template, "parameters": inputs["parameters"]},
    }
    response = transport.request("PUT", path, body=request_body)
    require_success(response, "Start monitoring deployment", allowed=(200, 201, 202))
    deadline = time.monotonic() + 7200
    reapply = None
    while True:
        deployment = require_success(transport.request("GET", path), "Read monitoring deployment")
        status = deployment.get("properties", {}).get("provisioningState")
        if status == "Succeeded":
            if reapply is not None:
                protected_json(reapply[0], {**reapply[1], 'status': 'reapply-succeeded'})
            return {key: item["value"] for key, item in deployment["properties"]["outputs"].items()}
        if status == "Failed" and reapply is None and time.monotonic() < deadline:
            proof = _monitoring_export_reapply_ready(config, template, deployment, transport, deadline,
                                                       preserve_agent_content_export=preserve_agent_content_export)
            if proof is not None and time.monotonic() < deadline:
                reapply = _record_monitoring_reapply(config, proof)
                if time.monotonic() >= deadline:
                    protected_json(reapply[0], {**reapply[1], 'status': 'deadline-expired-no-reapply', 'additionalPutAttempts': 0})
                    raise DeploymentError('Monitoring recovery exceeded the original deadline; inspect its status before retrying')
                print('Monitoring: confirmed Export configuration matches; reapplying the same deployment once. The first failure is retained.', flush=True)
                try:
                    require_success(transport.request('PUT', path, body=request_body), 'Reapply monitoring deployment', allowed=(200, 201, 202))
                except DeploymentError:
                    protected_json(reapply[0], {**reapply[1], 'status': 'reapply-request-failed-or-unconfirmed'})
                    raise
                continue
        if status in ("Failed", "Canceled", "Deleted"):
            if reapply is not None:
                protected_json(reapply[0], {**reapply[1], 'status': 'reapply-' + status.lower()})
            raise DeploymentError(f"The monitoring deployment {status}; inspect that deployment before continuing")
        if time.monotonic() >= deadline:
            raise DeploymentError("The monitoring deployment is still pending; inspect its status before retrying")
        time.sleep(10)


def _assert_current_apim_instance(config: dict) -> None:
    try:
        assert_current_instance(config, local_paths(config, ROOT))
    except ValueError as error:
        raise DeploymentError(str(error)) from None


def _automatic_foundry(config: dict) -> bool:
    return any("skuName" not in model for model in config.get("services", {}).get("modelDeployments", []))


def _foundry_inventory(config: dict, plan: dict) -> dict:
    if (not isinstance(plan, dict) or set(plan) != {"location", "models", "skipped"}
            or any(not same_azure_location(plan["location"], region)
                   for region in foundry_account_locations(config).values())):
        raise DeploymentError("The Foundry deployment record does not match the configured region")
    inventory = {"foundryModels": plan["models"], "skippedFoundryModels": plan["skipped"]}
    try:
        published_foundry_models(config, inventory)
    except ValueError as error:
        raise DeploymentError(str(error)) from None
    return inventory


def state_from_outputs(config: dict, outputs: dict) -> dict:
    """実際のBicep出力から、再実行と撤去に使う所有RG・サービスIDの記録を作る。"""
    profile = outputs.get("capacityProfile") or None
    if profile != config.get("capacityProfile"):
        raise DeploymentError("Infrastructure output capacity profile differs from the selected configuration")
    cleanup = outputs.get("cleanup", {})
    service_ids = cleanup.get("serviceResourceIds", {})
    service_locations = {"keyVault": config["location"], "apim": config["location"]}
    expected_locations = {key: ai_account_location(config, key) if key in AI_ACCOUNT_KEYS else config["location"]
                          for key in service_ids}
    if "serviceLocations" in cleanup:
        locations = cleanup["serviceLocations"]
        if (not isinstance(locations, dict) or set(locations) != set(expected_locations)
                or any(not same_azure_location(locations[key], region) for key, region in expected_locations.items())):
            raise DeploymentError("Infrastructure output service regions differ from the selected configuration")
    elif any(not same_azure_location(region, config["documentIntelligenceLocation"])
             for key, region in expected_locations.items() if key in AI_ACCOUNT_KEYS):
        raise DeploymentError("Infrastructure output must report the region of each Foundry account")
    service_locations.update(expected_locations)
    state = {
        "subscriptionId": config["subscriptionId"], "tenantId": config["tenantId"],
        "resourceStem": config["resourceStem"], "resourceGroupNames": config["resourceGroupNames"],
        "apimInstanceId": apim_instance_id(config),
        "capacityProfile": profile,
        "storage": outputs.get("auditStorage", {}), "monitoring": outputs.get("monitoring", {}),
        "serviceResourceIds": service_ids,
        "serviceLocations": service_locations,
        "outputs": outputs,
    }
    if outputs.get("foundryDeploymentPlan"):
        state.update(_foundry_inventory(config, outputs.get("foundryDeploymentPlan")))
    try:
        verify_apim_state(config, state)
    except ValueError as error:
        raise DeploymentError(str(error)) from None
    return state


def _read_core_checkpoint(config: dict) -> dict | None:
    """選択した基盤配備に対応する状態を読み、Azure環境とAPIM識別子を照合する。"""
    try:
        previous = json.loads((local_paths(config, ROOT).state / "latest.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise DeploymentError("Preserve and review the existing deployment state before rebuilding because its ownership could not be verified") from None
    if not isinstance(previous, dict):
        raise DeploymentError("Preserve and review the existing deployment state before rebuilding because its ownership could not be verified")
    if (any(not isinstance(previous.get(key), str) or previous[key].casefold() != config[key].casefold()
            for key in ("subscriptionId", "tenantId", "resourceStem"))
            or previous.get("resourceGroupNames") != config["resourceGroupNames"]
            or previous.get("capacityProfile") != config.get("capacityProfile")):
        raise DeploymentError("Existing application infrastructure checkpoint belongs to a different infrastructure environment")
    try:
        verify_apim_state(config, previous)
    except ValueError as error:
        raise DeploymentError(str(error)) from None
    return previous


def _read_application_infrastructure_checkpoint(config: dict) -> list[dict] | None:
    """同じ環境の撤去記録だけを引き継ぎ、再構築で旧CAEの管理RGを見失わない。"""
    previous = _read_core_checkpoint(config)
    if previous is None or "applicationInfrastructure" not in previous:
        return None
    from .helpers.cleanup import CleanupError, _application_infrastructure
    try:
        return _application_infrastructure(config, previous["applicationInfrastructure"])
    except CleanupError:
        raise DeploymentError("Existing application infrastructure checkpoint is invalid; preserve it and review it before rebuilding") from None


def _notification_scope(state):
    """監視だけの配備記録から再開する間に限り、直前の監視対象を照合に使う。"""
    outputs = state.get("outputs", {})
    current = outputs.get("ingressMonitoringPlan")
    if current == {} and not outputs.get("gateway"):
        return state.get("previousIngressMonitoringPlan")
    return current


def _save_deployment_state(config: dict, outputs: dict) -> dict:
    """基盤出力を保存し、未回収の管理RGの検証済みcheckpointを維持する。"""
    inventory = _read_application_infrastructure_checkpoint(config)
    state = state_from_outputs(config, outputs)
    if inventory is not None:
        state["applicationInfrastructure"] = inventory
    # 監視段階の出力はそのまま記録する。中断後の再開に備えて、第08章で
    # 直接更新したルールの対象範囲を次回の現物照合用に別枠で残す。
    if (config.get("monitoring", {}).get("notificationSettings", {}).get("phase") == "live"
            and outputs.get("ingressMonitoringPlan") == {} and not outputs.get("gateway")):
        scope = _notification_scope(_read_core_checkpoint(config) or {})
        if isinstance(scope, dict) and scope:
            state["previousIngressMonitoringPlan"] = scope
    if _automatic_foundry(config) and "foundryModels" not in state:
        previous = _read_core_checkpoint(config)
        if previous and "foundryModels" in previous:
            state["foundryModels"] = previous["foundryModels"]
            state["skippedFoundryModels"] = previous["skippedFoundryModels"]
    protected_json((local_paths(config, ROOT).state / "latest.json"), state)
    return state


def _validate_parameter_registrations(config: dict, source: Path) -> None:
    """配備前に入力ファイルの配置先と選択環境を確認する。"""
    workspace = local_paths(config, ROOT)
    workspace.checked(source)
    workspace.check_selection(config)


def prepare_immutability(storage: dict, transport: ArmTransport, *, verify_existing=False) -> list[str]:
    """既存 Locked を個別に保持し、追加・未ロックの保存先だけを管理できるようにする。

    全体を更新しないフラグでは、運用中の保存先へ新しいカテゴリを追加できない。
    実際の Locked ID を返し、既存ポリシーへの PUT を避ける。途中でロックが
    中断した場合も、確定済みの保護を維持したまま残りを再実行できる。
    """
    policies = storage["immutabilityPolicyIds"]
    states = [transport.request("GET", path + "?api-version=2023-05-01") for path in policies]
    for response in states:
        if response["statusCode"] != 404:
            require_success(response, "Read audit immutability policy")
    retained = []
    for path, response in zip(policies, states):
        if response["statusCode"] == 404:
            if verify_existing and storage["immutabilityMode"] != "Disabled":
                raise DeploymentError("Current audit retention policy is missing")
            continue
        policy = (response.get("body") or {})
        properties = policy.get("properties", {})
        period = properties.get("immutabilityPeriodSinceCreationInDays")
        if verify_existing:
            if str(policy.get("id", "")).casefold() != path.casefold():
                raise DeploymentError("Current audit retention policy identity differs")
            if storage["immutabilityMode"] == "Disabled":
                if properties.get("state") != "Deleted" or period != 0:
                    raise DeploymentError("Current audit retention must not be disabled")
            elif (properties.get("state") != storage["immutabilityMode"]
                  or not _audit_policy_matches(storage, properties)
                  or (properties["state"] == "Unlocked" and period != storage["retentionInDays"])):
                raise DeploymentError("Current audit retention does not match the selected protection")
        # 削除済みポリシーでもHTTP 200のメタデータが返る。
        # 実在するUnlockedはここで保持せず、必要な期間を次の配備で適用する。
        if properties.get("state") == "Deleted" and type(period) is int and period == 0:
            continue
        if properties.get("state") not in ("Locked", "Unlocked"):
            raise DeploymentError("Audit policy state could not be confirmed")
        if properties["state"] == "Locked":
            if not _audit_policy_matches(storage, properties):
                raise DeploymentError("Locked audit policy retention/append configuration does not match the requested settings")
            retained.append(path)
    return retained


def _audit_policy_matches(storage: dict, properties: dict) -> bool:
    period = properties.get("immutabilityPeriodSinceCreationInDays")
    return (type(period) is int and period >= storage["retentionInDays"]
            and properties.get("allowProtectedAppendWrites") is True)


def lock_and_verify_policies(storage: dict, transport: ArmTransport) -> None:
    """指定した保持期間と追記設定を確認し、必要なときだけ不可逆の保持ロックを行う。

    更新前にETagを取り、同時変更を踏み越えない。設定後も読み直して確定を確認する。
    """
    if storage["immutabilityMode"] == "Disabled":
        return
    for path in storage["immutabilityPolicyIds"]:
        response = transport.request("GET", path + "?api-version=2023-05-01")
        policy = require_success(response, "Read audit immutability policy")
        props = policy.get("properties", {})
        if props.get("state") not in ("Locked", "Unlocked") or not _audit_policy_matches(storage, props):
            raise DeploymentError("Audit policy retention/append configuration does not match the requested settings")
        if storage["immutabilityMode"] == "Unlocked" and (
                props["state"] != "Unlocked" or props["immutabilityPeriodSinceCreationInDays"] != storage["retentionInDays"]):
            raise DeploymentError("Audit policy must match the requested Unlocked retention")
        if storage["immutabilityMode"] == "Locked" and props.get("state") != "Locked":
            etag = next((value for key, value in response["headers"].items() if key.lower() == "etag"), None) or policy.get("etag")
            if not isinstance(etag, str) or not etag.strip() or etag.strip('" ') == '*':
                raise DeploymentError("Audit policy ETag is missing; lock was not attempted")
            require_success(transport.request("POST", path + "/lock?api-version=2023-05-01", headers={"If-Match": etag}), "Lock audit policy")
            policy = require_success(transport.request("GET", path + "?api-version=2023-05-01"), "Read back locked audit policy")
            props = policy.get("properties", {})
            if props.get("state") != "Locked" or not _audit_policy_matches(storage, props):
                raise DeploymentError("Audit policy lock could not be confirmed")


def read_app_insights_local_auth(config: dict, transport) -> bool:
    """Preserve an explicitly hardened, owned Application Insights component on reapply."""
    expected = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['monitor']}"
                f"/providers/Microsoft.Insights/components/appi-{config['resourceStem']}")
    response = transport.request("GET", expected + "?api-version=2020-02-02")
    if response["statusCode"] == 404:
        return False
    component = require_success(response, "Read Application Insights local authentication settings")
    tags = component.get("tags", {})
    disabled = component.get("properties", {}).get("DisableLocalAuth")
    if (str(component.get("id", "")).casefold() != expected.casefold()
            or tags.get("azd-product") != config["productName"] or tags.get("azd-env-name") != config["environmentName"]
            or type(disabled) is not bool):
        raise DeploymentError("Application Insights ownership or local authentication setting could not be verified")
    return disabled


def configure_app_insights_cap(config: dict, outputs: dict) -> None:
    """ARM資格情報を標準入力でPowerShellへ渡し、Application Insightsの日次上限を設定・再読取する。"""
    auth = arm_access_token(config["subscriptionId"], config["tenantId"])
    account = run(["az", "account", "show", "--subscription", config["subscriptionId"], "-o", "json"])
    executable = locate_powershell()
    run([executable, "-NoLogo", "-NoProfile", "-File", str(ROOT / "scripts/deployment/helpers/set-app-insights-cap.ps1")], environment=powershell_environment(executable), payload={
        "tenantId": config["tenantId"], "subscriptionId": config["subscriptionId"],
        "accountId": account["user"]["name"], "accessToken": auth["accessToken"],
        "resourceGroupName": config["resourceGroupNames"]["monitor"],
        "appInsightsName": outputs["monitoring"]["appInsightsName"],
        "dailyCapGb": config["monitoring"]["appInsightsDailyCapGb"],
    })


def _verify_acme_dns(config: dict) -> None:
    dns_transport = ArmTransport({**config, "subscriptionId": config["certificate"]["azureDnsSubscriptionId"]})
    verify_acme_delegation(config, dns_transport)


def _firewall_ca(config: dict, transport) -> FirewallCa:
    workspace = local_paths(config, ROOT)
    dedicated_parameters = workspace.checked(workspace.parameters.with_name("firewall-ca.parameters.json"))
    return FirewallCa(config, transport, run, ROOT / "infra", dedicated_parameters, protected_json)


def _verify_existing_foundry_locations(config: dict, transport: ArmTransport) -> None:
    """Decline to send an in-place region change for an existing account or its archive."""
    def check_region(resource_id, api, region, label):
        response = transport.request("GET", resource_id + "?api-version=" + api)
        resource = require_success(response, "Read existing resource region", allowed=(200, 404))
        if response["statusCode"] == 200 and (
                str(resource.get("id", "")).casefold() != resource_id.casefold()
                or not same_azure_location(resource.get("location"), region)):
            raise DeploymentError(f"The existing {label} is in a different region. Use a separate account for a region migration.")

    for key, resource_id in ai_account_ids(config).items():
        check_region(resource_id, "2025-06-01", ai_account_location(config, key), key)
    monitor = config["resourceGroupNames"]["monitor"]
    storage = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{monitor}/providers/Microsoft.Storage/storageAccounts/"
    document_region = config["documentIntelligenceLocation"]
    for key, region in (("collectPlatform", config["location"]), ("collectDocumentIntelligence", document_region)):
        name = audit_storage_account_name(config["resourceStem"], key, document_region=document_region)
        check_region(storage + name, "2023-05-01", region, key)
    for collector in foundry_audit_collectors(config):
        check_region(storage + collector["name"], "2023-05-01", collector["location"], collector["key"])


def _observed_notification_live(config, state, workspace, transport) -> bool:
    """第08章の切替は基盤出力を変えない。環境ロック中に現物で全件の一致を確認する。"""
    if config.get("monitoring", {}).get("notificationSettings", {}).get("phase") != "live":
        return False
    from .helpers import notification_alerts
    from operations.common import OperationContext, OperationError

    scope = _notification_scope(state)
    if not isinstance(scope, dict) or not scope:
        raise DeploymentError("Confirm the monitoring scope before checking notification routing")
    if scope is not state["outputs"]["ingressMonitoringPlan"]:
        state = {**state, "outputs": {**state["outputs"], "ingressMonitoringPlan": scope}}
    current = OperationContext(workspace.params, config, state, workspace, transport)
    try:
        counts = notification_alerts.summary(notification_alerts.plan(current))
        if counts["targeted"] > 0 and counts["changes"] == 0:
            # 標準経路の解除後、送信開始の直前に中断した状態を完了とみなさない。
            from .deploy_notification import _delivery_gate
            return _delivery_gate(current) == "live"
    except OperationError:
        raise DeploymentError("Check current notification routing before redeployment") from None
    # 所有を照合した規則のうち、標準経路の解除などが残る場合は第08章で完了する。
    if counts["targeted"] > 0 and counts["changes"] == counts["targeted"]:
        return False
    raise DeploymentError("Complete the partial notification switch before redeployment")


def _existing_alert_routes(config, transport, *, ca_only=False):
    """第08章より前に上書きできない規則を、過去の配備記録に依存せず再確認する。"""
    from .helpers import cleanup

    if config.get("monitoring", {}).get("notificationSettings", {}).get("phase") == "live":
        return []
    stem = config["resourceStem"]
    monitor = cleanup._rg_id(config, "monitor") + "/providers/Microsoft.Insights/"
    kinds = {"scheduledQueryRules": "la"}
    if not ca_only:
        kinds.update(metricAlerts="ma", activityLogAlerts="ala")
    keep = set()
    try:
        for kind, prefix in kinds.items():
            path = monitor + kind
            for item in cleanup._notification_collection(transport, path, kind):
                parent, name = item["id"].rsplit("/", 1)
                if not cleanup._same(parent, path):
                    raise ValueError()
                name = name.casefold()
                if not name.startswith(f"{prefix}-{stem}-"):
                    continue
                if ca_only and name not in (f"la-{stem}-firewall-ca-normal", f"la-{stem}-firewall-ca-execution"):
                    continue
                actions = item["properties"]["actions"]
                groups = actions if kind == "metricAlerts" else actions["actionGroups"]
                if not isinstance(groups, list):
                    raise ValueError()
                if groups:
                    keep.add(name)
    except (cleanup.CleanupError, AttributeError, KeyError, TypeError, ValueError):
        raise DeploymentError("Check existing alert routes before rebuilding monitoring rules") from None
    return sorted(keep)


def _deploy_firewall_renewal(config, state, workspace, transport):
    """CA の判定規則の再配備で、途中の通知切替を上書きしない。"""
    if (config.get("monitoring", {}).get("notificationSettings", {}).get("phase") == "live"
            and not _observed_notification_live(config, state, workspace, transport)):
        raise DeploymentError("Complete the notification switch before redeploying Firewall CA renewal")
    # finish-firewall-ca は旧版の出力からも再開できる。古い保護情報を流用しない。
    routes = _existing_alert_routes(config, transport, ca_only=True)
    _firewall_ca(config, transport).deploy_renewal(selected_firewall_ca_image(config), state["outputs"],
                                                   existing_alert_routes=routes)


def _monitoring_preservation(config, transport, deployment, state):
    """再配備で保持する監査設定を、選択環境の台帳とARMの読取結果から決める。"""
    previous_outputs = deployment.get("properties", {}).get("outputs", {})
    previous_monitoring = previous_outputs.get("monitoring", {}).get("value", {})
    storage = previous_outputs.get("auditStorage", {}).get("value", {})
    workspace_id = previous_monitoring.get("workspaceId")
    export_resources = log_privacy_resource_ids(config)
    different_workspace = bool(workspace_id) and (
        not isinstance(workspace_id, str) or workspace_id.casefold() != export_resources["workspace"].casefold())
    if different_workspace:
        # 履歴と現行の保存先が異なる場合は、過去の出力から保持設定の照合先を選ばない。
        from .helpers.monitoring_checkpoint import verify_current_monitoring
        verify_current_monitoring(config, transport, deployment, state)
        storage = state["storage"]
        previous_monitoring = state["monitoring"]
    retained_policy_ids = []
    if storage:
        requested_storage = {**storage, "retentionInDays": config["monitoring"]["auditRetentionDays"]}
        retained_policy_ids = prepare_immutability(requested_storage, transport, verify_existing=different_workspace)
        if retained_policy_ids and config["monitoring"]["auditImmutabilityMode"] != "Locked":
            raise DeploymentError("Existing audit retention is Locked; configuration cannot weaken it")
    preserve_collection = previous_monitoring.get("auditCollectionEnabled", False)
    # 前段の監視配備だけでは直近の収集状態を表せない場合がある。前回コアの成功出力も
    # 調べ、再upによって有効なログ収集を弱めない。
    preserve_collection = preserve_collection or state.get("monitoring", {}).get("auditCollectionEnabled", False)
    preserve_agent_content_export = False
    if workspace_id:
        export_id = export_resources["export"]
        actual_export = transport.request("GET", export_id + "?api-version=2023-09-01")
        export = require_success(actual_export, "Read current workspace audit export",
                                 allowed=(200,) if different_workspace else (200, 404))
        if actual_export["statusCode"] == 200:
            props = export.get("properties", {})
            destination = props.get("destination")
            target = destination.get("resourceId") if isinstance(destination, dict) else None
            tables = props.get("tableNames")
            if (str(export.get("id", "")).casefold() != export_id.casefold()
                    or not isinstance(target, str) or target.casefold() != export_resources["storage"].casefold()
                    or not isinstance(tables, list) or not all(isinstance(table, str) for table in tables)
                    or type(props.get("enable")) is not bool):
                raise DeploymentError("Current workspace audit export or destination could not be verified")
            preserve_collection = preserve_collection or props["enable"]
            preserve_agent_content_export = props["enable"] and ARCHIVE["agentContentTable"].casefold() in {
                table.casefold() for table in tables}
            if different_workspace:
                expected = [*EXPORT_TABLES, ARCHIVE["agentContentTable"]] if preserve_agent_content_export else EXPORT_TABLES
                if not props["enable"] or sorted(tables) != sorted(expected):
                    raise DeploymentError("Current workspace audit export is inactive or has different tables")
    return retained_policy_ids, preserve_collection, preserve_agent_content_export


def _preprovision(config: dict) -> None:
    """検査→Provider登録→固定名・利用枠確認→監査基盤→コア入力の順に準備する。

    有料構築前に設定や資格情報の不備を検出し、コアより先にログ保存先を揃える。
    再upでは既存の収集やLocked保持を弱めない。
    """
    # 第1段階: ローカルで失敗を検出する。ファイルや依存関係の不足で
    # 有料リソースを作ってから停止することを避ける。
    _assert_current_apim_instance(config)
    _read_application_infrastructure_checkpoint(config)
    state_path = local_paths(config, ROOT).state / "latest.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    same_environment = all(state.get(key) == config[key] for key in ("subscriptionId", "tenantId", "resourceStem"))
    if same_environment and state.get("outputs", {}).get("auditEvidence"):
        raise DeploymentError("Use a new environment for the standard audit deployment. Preserve the previous deployment and its retained evidence.")
    local_preflight(config)
    firewall_ca_image = selected_firewall_ca_image(config)
    # 第2段階: ログイン先・固定名・残り利用枠を読取で確認する。
    # 誤ったテナントや不足した利用枠へ構築を開始しない。
    azure_preflight(config)
    from .helpers.capture_access import recover_capture_access, recover_stale_assignments

    transport = ArmTransport(config)
    recorded_locations = state.get("serviceLocations", {}) if same_environment else {}
    if not isinstance(recorded_locations, dict):
        raise DeploymentError("Existing infrastructure checkpoint has malformed service regions")
    _verify_existing_foundry_locations(config, transport)
    _verify_acme_dns(config)
    # 初めて使うサブスクでも名前照会APIを利用できるよう、無課金のRP登録を
    # 先に済ませる。RG・監視・VM等の課金資源は、以下の確認が終わるまで作らない。
    register_providers(config)
    if same_environment or config.get("monitoring", {}).get("notificationSettings", {}).get("phase") not in (None, "prepare"):
        from .helpers.notification_preflight import NotificationConflict, deployed, verify
        from operations.common import OperationError
        try:
            selected = config.get("monitoring", {}).get("notificationSettings", {}).get("phase")
            snapshot = verify(config, transport)
            if selected == "live":
                # 第05章で第08章のジョブを作成しない。
                deployed(selected, snapshot[0], stem=config["resourceStem"])
                if not _observed_notification_live(config, state, local_paths(config, ROOT), transport):
                    raise DeploymentError("Complete the notification switch in chapter 08 before reapplying the foundation")
            elif (selected in ("prepare", "link") and same_environment
                  and state.get("outputs", {}).get("notificationPlan") and state["outputs"].get("gateway")):
                # 準備済みの環境では第08章の一括切替より先に既存の標準経路を外さない。
                from .helpers import notification_alerts
                from operations.common import OperationContext
                workspace = local_paths(config, ROOT)
                current = OperationContext(workspace.params, config, state, workspace, transport)
                counts = notification_alerts.inspect_foundation_routes(current)
                if not counts["targeted"] or counts["changes"]:
                    raise DeploymentError("Complete the notification switch in chapter 08 before reapplying the foundation")
        except (NotificationConflict, OperationError) as error:
            raise DeploymentError(str(error)) from None
    recover_capture_access(config, transport, workspace=local_paths(config, ROOT), save_json=protected_json)
    if "relay" in config["network"]["subnetPrefixes"]:
        recover_stale_assignments(config, transport)
    require_core_appgw_ready(config, transport)
    require_certificate_registry_ready(config, transport)
    from .helpers.build_worker import recover_workers

    recover_workers(config, transport)
    existing_management_vm = {}
    recorded_vm = state.get("outputs", {}).get("managementVm") if same_environment else None
    _prepare_windows_bootstrap(config, transport, existing_vm_out=existing_management_vm, recorded_vm=recorded_vm)
    secrets = {**load_secret_inputs(config), **prepare_ingress_secrets(config, ROOT, protected_json)}
    secrets["ingressSecretRegistration"] = plan_secret_registration(config, ROOT, transport, secrets)
    # 固定名の競合は有料の監視・ネットワーク作成より前に検出する。
    # 回避名のAPIMを増やさず、同名で再実行できる状態かだけを読み取る。
    apim_name_receipt = local_paths(config, ROOT).state / "apim-name-preparation.json"
    apim_name_receipt.unlink(missing_ok=True)
    try:
        apim_name_check = verify_apim_name(config, transport)
    except ApimPreflightError as error:
        raise DeploymentError(str(error)) from None
    protected_json(apim_name_receipt, {
        **apim_name_check, "observedAtUtc": datetime.now(timezone.utc).isoformat(),
    })
    previous_response = transport.request("GET", f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Resources/deployments/{config['resourceStem']}-monitoring?api-version=2022-09-01")
    previous_deployment = require_success(previous_response, "Read prior monitoring deployment", allowed=(200, 404))
    capacity_report = capacity_preflight(config, transport)
    core_config = {**config, "existingReceiptAccount": capacity_report.get("existingReceiptAccount") is True}
    image = config["management"]["imageReference"]
    if image["version"] == "latest":
        version = capacity_report.get("vm", {}).get("image", {}).get("version", "")
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise DeploymentError("Capacity preflight did not resolve the Windows Marketplace image version")
        core_config = {**core_config, "management": {**config["management"],
                                                "imageReference": {**image, "version": version}}}
    if config.get("credentialBroker", {}).get("zoneRedundant") == "auto":
        broker_zone_mode = capacity_report.get("sqlZoneRedundancy", {}).get("brokerZoneRedundant")
        if type(broker_zone_mode) is not bool:
            raise DeploymentError("The verified automatic zone redundancy decision for Broker SQL is missing")
        core_config = {**core_config, "credentialBroker": {
            **config["credentialBroker"], "zoneRedundant": broker_zone_mode,
        }}
    # 第3段階: 既存の監査保存先を照合する。保持設定や証跡を初期化しない。
    retained_policy_ids, preserve_collection, preserve_agent_content_export = _monitoring_preservation(
        config, transport, previous_deployment, state if same_environment else {})
    # 第4段階: コアの操作ログを受け取れるよう、監視・監査の保存先を先に作る。
    # 実際のResource IDを直ちに記録し、途中失敗でも撤去時に同じ対象を辿れるようにする。
    monitoring_diagnostics = prepare_diagnostic_settings(config, transport, "monitoring", preserve_collection)
    app_insights_local_auth_disabled = read_app_insights_local_auth(config, transport)
    outputs = deploy_monitoring(
        config, retained_policy_ids=retained_policy_ids, preserve_collection=preserve_collection,
        preserve_agent_content_export=preserve_agent_content_export,
        app_insights_local_auth_disabled=app_insights_local_auth_disabled,
        diagnostic_setting_properties=monitoring_diagnostics,
    )
    _save_deployment_state(config, outputs)
    # Workspace作成とDCR作成を終えてから関連付け、次の基盤配備のPUTでもその実参照を保持します。
    workspace_privacy_dcr_id = ensure_workspace_link(config, transport)
    audit_storage = outputs["auditStorage"]
    capture_policy = audit_storage.get("captureImmutabilityPolicyId")
    if capture_policy:
        audit_storage = {**audit_storage, "immutabilityPolicyIds": [
            path for path in audit_storage["immutabilityPolicyIds"] if path.casefold() != capture_policy.casefold()
        ]}
    lock_and_verify_policies(audit_storage, transport)
    configure_app_insights_cap(config, outputs)
    # 第5段階: 最後にコア構築用のsecure入力を生成する。通常のazd provisionへ
    # 引き渡し、成功後またはhook失敗時にこの生成ファイルを回収する。
    initial_role_retry = verify_core_network_before_deployment(config, transport)
    core_diagnostics = prepare_diagnostic_settings(config, transport, "core")
    secrets["firewallTlsInspection"] = _firewall_ca(config, transport).prepare(
        firewall_ca_image, core_diagnostics, initial_role_retry=initial_role_retry)
    existing_nsg_names = discover_existing_network_security_groups(config, transport)
    existing_routes = discover_existing_route_table_routes(config, transport)
    existing_apim_custom_properties = {}
    existing_apim_hostnames = discover_existing_apim_hostnames(config, transport, custom_properties_out=existing_apim_custom_properties)
    existing_portal_app = discover_existing_portal_app(config, transport)
    existing_apim_egress_fqdns = discover_existing_apim_egress_fqdns(config, transport)
    # 監視RGの作成後、TLS正常通知を含む最初の規則を配備する前に読み取る。
    existing_alert_routes = _existing_alert_routes(config, transport)

    # 監視配備中に管理VMや割当が変わっていれば、古い割当を再適用しない。
    current_vm = {}
    bootstrap_password = _prepare_windows_bootstrap(config, transport, existing_vm_out=current_vm,
                                                    recorded_vm=existing_management_vm)
    if current_vm != existing_management_vm:
        raise DeploymentError("Management VM identity assignments changed during preparation")
    secrets["managementAdminPassword"] = bootstrap_password
    write_arm_parameters(config, parameters(core_config, "core", secrets=secrets,
        manage_policies=config["monitoring"]["auditImmutabilityMode"] != "Locked",
        preserve_agent_content_export=preserve_agent_content_export,
        existing_nsg_names=existing_nsg_names,
        existing_route_table_routes=existing_routes,
        existing_apim_hostname_configurations=existing_apim_hostnames,
        existing_apim_custom_properties=existing_apim_custom_properties,
        existing_management_vm=existing_management_vm,
        existing_portal_app=existing_portal_app,
        existing_alert_routes=existing_alert_routes,
        existing_apim_egress_fqdns=existing_apim_egress_fqdns,
        existing_workspace_privacy_dcr_id=workspace_privacy_dcr_id,
        app_insights_local_auth_disabled=app_insights_local_auth_disabled,
        diagnostic_setting_properties=core_diagnostics))
    print("Monitoring destinations are prepared. Native azd provision will create the infrastructure resources.")


def preprovision(config: dict) -> None:
    """構築前処理を呼び、途中失敗時には生成した秘密入りARM入力ファイルを回収する。"""
    from operations.common import lock_environment

    workspace = local_paths(config, ROOT)
    with lock_environment(workspace):
        try:
            _preprovision(config)
        except BaseException:
            workspace.parameters.unlink(missing_ok=True)
            raise


def waiting_for_appgw_certificate_role(error):
    """新しい対象secretのロール伝搬だけを公開入口の再配備へ渡す。"""
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    if code == "UserAssignedIdentityDoesNotHaveGetPermissionOnKeyVault":
        return True
    if code not in ("DeploymentFailed", "ResourceDeploymentFailure", "ApplicationGatewayKeyVaultSecretException"):
        return False
    details = error.get("details")
    return isinstance(details, list) and bool(details) and all(waiting_for_appgw_certificate_role(item) for item in details)


def public_ingress_deployment_id(config):
    return (f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Resources/deployments/"
            f"{config['resourceStem']}-public-ingress")


def _initial_gateway_retry(config, deployment, plan, monitoring):
    """Only the original, owned request may retry a failed initial certificate role assignment."""
    props = deployment.get("properties", {})
    saved = props.get("parameters") or {}
    if (str(deployment.get("id")).casefold() == public_ingress_deployment_id(config).casefold()
            and (deployment.get("tags") or {}).get("azd-env-name") == config["environmentName"]
            and props.get("provisioningState") == "Failed" and props.get("mode") == "Incremental"
            and waiting_for_appgw_certificate_role(props.get("error"))
            and saved.get("gatewayPlan", {}).get("value") == plan
            and saved.get("ingressMonitoringPlan", {}).get("value") == monitoring):
        return plan
    return None


def deploy_public_ingress(config, outputs, transport, l7_secret, firewall_root_ca, *, sleep=time.sleep, clock=time.monotonic):
    """証明書ゲート後に、AppGWと公開入口に従属する監視だけを配備する。"""
    if not isinstance(l7_secret, str) or not re.fullmatch(r"[a-f0-9]{128}", l7_secret):
        raise DeploymentError("The protected L7 ingress credential is required")
    gateway_plan, monitoring_plan = outputs["gatewayPlan"], outputs["ingressMonitoringPlan"]
    bootstrap = outputs["certificateBootstrap"]
    if gateway_plan.get("keyVaultCertificateSecretId") != bootstrap["certificateSecretUri"]:
        raise DeploymentError("The gateway plan has a different certificate reference")
    template = run(["az", "bicep", "build", "--file", str(ROOT / "infra/modules/ingress/public-ingress.bicep"), "--stdout"])
    resource = public_ingress_deployment_id(config)
    path = resource + "?api-version=2022-09-01"
    body = {"location": config["location"],
            "tags": {"azd-env-name": config["environmentName"], "azd-project-name": PROJECT_NAME, "azd-layer-name": ""},
            "properties": {"mode": "Incremental", "template": template, "parameters": {
                "gatewayPlan": {"value": gateway_plan}, "ingressMonitoringPlan": {"value": monitoring_plan},
                "firewallRootCaData": {"value": firewall_root_ca},
                "l7IngressSecret": {"value": l7_secret}}}}
    initial = transport.request("GET", path)
    existing = require_success(initial, "Inspect public ingress deployment", allowed=(200, 404))
    current = existing.get("properties", {})
    if initial["statusCode"] == 200 and str(existing.get("id", "")).casefold() != resource.casefold():
        raise DeploymentError("Public ingress deployment returned another resource")

    def submit(operation, deployment, *, retry=False):
        # Initial certificate issuance and DNS work may have outlived a CA rotation.
        plan = _initial_gateway_retry(config, deployment, gateway_plan, monitoring_plan)
        if retry and not plan:
            raise DeploymentError("Cannot confirm the original Gateway certificate role request")
        current_root = _firewall_ca(config, transport).ingress_root(firewall_root_ca, initial_role_retry=plan)
        body["properties"]["parameters"]["firewallRootCaData"]["value"] = current_root
        require_success(transport.request("PUT", path, body=body), operation, allowed=(200, 201, 202))

    if initial["statusCode"] == 404 or current.get("provisioningState") in ("Succeeded", "Failed", "Canceled"):
        submit("Deploy public ingress", existing)
    else:
        recorded = current.get("parameters") or {}
        if (recorded.get("gatewayPlan", {}).get("value") != gateway_plan
                or recorded.get("ingressMonitoringPlan", {}).get("value") != monitoring_plan):
            raise DeploymentError("An existing public ingress request differs from the current input")
    deadline = clock() + 3600
    role_retries = 0
    while clock() < deadline:
        observed = require_success(transport.request("GET", path), "Read public ingress deployment")
        if str(observed.get("id", "")).casefold() != resource.casefold():
            raise DeploymentError("Public ingress deployment returned another resource")
        props = observed.get("properties", {})
        status = props.get("provisioningState")
        if status == "Succeeded":
            value = props.get("outputs", {}).get("gateway", {}).get("value")
            expected_url = "https://" + config["gateway"]["publicHostName"]
            if (not isinstance(value, dict) or value.get("publicUrl") != expected_url
                    or str(value.get("id", "")).casefold() != gateway_id(config).casefold()
                    or value.get("publicIpId") != gateway_plan.get("publicIpId")
                    or value.get("publicIp") != gateway_plan.get("publicIpAddress")):
                raise DeploymentError("Public ingress output does not match the prepared gateway")
            return value
        if (status == "Failed" and role_retries < 5 and clock() + 30 < deadline
                and waiting_for_appgw_certificate_role(props.get("error"))):
            role_retries += 1
            sleep(30)
            latest = require_success(transport.request("GET", path), "Confirm failed public ingress deployment")
            submit("Retry public ingress certificate access", latest, retry=True)
            continue
        if status in ("Failed", "Canceled", "Deleted"):
            raise DeploymentError("Public ingress deployment did not succeed")
        sleep(min(10, max(0, deadline - clock())))
    raise DeploymentError("Public ingress deployment is still pending; inspect the existing request")


def finish_public_dns(config, outputs, transport):
    certificate = config["certificate"]
    dns_transport = None
    if certificate.get("mode") == "dnsPlugin" and certificate.get("plugin") == "Azure":
        dns_transport = ArmTransport({**config, "subscriptionId": certificate["azureDnsSubscriptionId"]})
        print("公開DNS: GatewayとPortalのAエイリアスを確認しています。", flush=True)
    return configure_public_dns(config, outputs, transport, dns_transport)


def _read_backend_health(config, *, timeout):
    # Azure CLI handles the asynchronous ARM operation. Use the deployment's
    # JSON runner so the Windows MSI CLI emits UTF-8 even for localized text.
    command = ["az", "network", "application-gateway", "show-backend-health",
               "--subscription", config["subscriptionId"], "--resource-group", config["resourceGroupNames"]["nw"],
               "--name", "agw-" + config["resourceStem"], "--output", "json", "--only-show-errors"]
    try:
        report = run(command, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {}
    if not isinstance(report, dict):
        raise DeploymentError("App Gateway backend health response is invalid")
    return report


def finish_certificate_core(config, outputs, transport, l7_secret, firewall_root_ca):
    """基盤の依存先を記録し、初回発行・公開・DNSを同じ順序で完了する。"""
    from .helpers.certificate_jobs import complete_initial_certificates
    from .helpers.payload_audit import deploy_workloads as deploy_payload_audit
    from .helpers.payload_capture import ensure_capture
    from operations.common import OperationContext, OperationError

    workspace = local_paths(config, ROOT)
    context = OperationContext(workspace.params, config, state_from_outputs(config, outputs), workspace, transport)
    try:
        with context.locked():
            # 再開時も古いコア出力で、配備状態と通知経路を照合する。
            expected = config.get("monitoring", {}).get("notificationSettings", {}).get("phase") == "live"
            if (outputs["ingressMonitoringPlan"].get("notificationLive", False) is not expected
                    or expected and not _observed_notification_live(config, context.state, workspace, transport)):
                raise DeploymentError("Check notification routing before completing the foundation")
            _save_deployment_state(config, outputs)
            dns_path = workspace.state / "public-dns.json"
            dns_path.unlink(missing_ok=True)
            _require_windows_management_ready(config, outputs, transport)
            ensure_management_patch_logs(config, outputs, transport)
            verify_core_network_after_deployment(config, transport)
            if outputs.get("payloadAuditBootstrap"):
                ensure_capture(config, outputs, transport, protected_json, workspace, repository=ROOT)
            issued = complete_initial_certificates(config, outputs, transport, protected_json,
                                                   workspace=workspace, repository=ROOT)
            if outputs.get("payloadAuditBootstrap"):
                print("監査中継と索引Jobを非公開ACR経由で配備しています。", flush=True)
                payload_audit = deploy_payload_audit(config, outputs, transport, protected_json, workspace, repository=ROOT)
                outputs = {**outputs, "payloadAuditBootstrap": payload_audit}
                _save_deployment_state(config, outputs)
            # 証明書発行中の変更と旧版の途中再開も考慮し、入口の直前に照合する。
            if not expected:
                routes = _existing_alert_routes(config, transport)
                if routes:
                    outputs = {**outputs, "ingressMonitoringPlan": {
                        **outputs["ingressMonitoringPlan"], "existingAlertRoutes": routes}}
            pending_path = workspace.state / "public-ingress-pending.json"
            pending = {key: config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "resourceGroupNames")}
            pending.update(apimInstanceId=apim_instance_id(config), gatewayPlan=outputs["gatewayPlan"],
                           ingressMonitoringPlan=outputs["ingressMonitoringPlan"])
            protected_json(pending_path, pending)
            gateway = deploy_public_ingress(config, outputs, transport, l7_secret, firewall_root_ca)
            require_appgw_backend_tls_ready(config, transport)
            require_audit_backend_healthy(config, transport, read_health=_read_backend_health)
            final = {**outputs, "gateway": gateway,
                     "endpoints": {**outputs["endpoints"], "public": gateway["publicUrl"]},
                     "certificateBootstrap": {**outputs["certificateBootstrap"], "imageDigest": issued["imageDigest"]},
                     "ingressSecrets": {**outputs["ingressSecrets"], "enabled": True}}
            protected_json(workspace.state / "ingress-bootstrap.json",
                           verify_apim_endpoint(config, final, transport))
            receipt = finish_public_dns(config, final, transport)
            protected_json(dns_path, receipt)
            _save_deployment_state(config, final)
            pending_path.unlink(missing_ok=True)
            return final, receipt
    except OperationError as error:
        raise DeploymentError(str(error)) from None


def postprovision(config: dict) -> None:
    """今回の基盤の初回発行と公開入口を仕上げる。"""
    from operations.common import lock_environment

    workspace = local_paths(config, ROOT)
    try:
        env = run(["azd", "env", "get-values", "--environment", config["environmentName"], "-o", "json"])
        deployment_name = env.get("CORE_DEPLOYMENT_NAME")
        if not deployment_name:
            raise DeploymentError("CORE_DEPLOYMENT_NAME is missing; deployment outputs were not recorded")
        response = run(["az", "deployment", "sub", "show", "--subscription", config["subscriptionId"],
                        "--name", deployment_name, "-o", "json"])
        outputs = {key: item["value"] for key, item in response["properties"]["outputs"].items()}
        if outputs.get("resourceGroups") != config["resourceGroupNames"]:
            raise DeploymentError("The deployment group list differs from the configured five groups")
        if response["properties"].get("provisioningState") != "Succeeded" or not outputs.get("certificateBootstrap"):
            raise DeploymentError("The infrastructure deployment did not succeed or has no certificate bootstrap output")
        transport = ArmTransport(config)
        parameters_path = workspace.checked(workspace.parameters)
        check_private_permissions(parameters_path)
        generated = json.loads(parameters_path.read_text(encoding="utf-8"))
        entries = generated["parameters"]
        credential = entries["l7IngressSecret"]["value"]
        firewall_root_ca = entries["firewallTlsInspection"]["value"].get("rootCaData", "")
        outputs, dns_receipt = finish_certificate_core(config, outputs, transport, credential, firewall_root_ca)
        with lock_environment(workspace):
            _deploy_firewall_renewal(config, state_from_outputs(config, outputs), workspace, transport)
    finally:
        workspace.parameters.unlink(missing_ok=True)
    print(json.dumps({"deployed": True, "publicUrl": outputs["endpoints"]["public"],
                      "publicDnsStatus": dns_receipt["status"],
                      "apiPublicationStatus": "managed-separately"}))


def finish_firewall_ca(config):
    """Resume only the renewal stage after a completed core deployment."""
    from operations.common import lock_environment

    azure_preflight(config)
    transport = ArmTransport(config)
    workspace = local_paths(config, ROOT)
    with lock_environment(workspace):
        prior = _read_core_checkpoint(config)
        if not prior or not prior.get("outputs", {}).get("gateway"):
            raise DeploymentError("Finish the core and Application Gateway deployment before resuming Firewall CA renewal")
        _deploy_firewall_renewal(config, prior, workspace, transport)
    print("Firewall CA renewal deployment completed.")


def main(argv=None) -> int:
    """CLI/hookを振り分ける。validate・読取確認・構築・撤去でAzure変更の有無が異なる。"""
    from operations.common import OperationError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "capacity", "register-providers", "clear-inputs",
                                            "preprovision", "postprovision", "finish-firewall-ca", "recover-sql-migration",
                                            "recover-capture-access", "recover-build-workers", "predown", "postdown"))
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--component", choices=("gateway", "portal"))
    args = parser.parse_args(argv)
    if (args.command == "recover-sql-migration") != (args.component is not None):
        parser.error("recover-sql-migration requires --component gateway or portal")
    try:
        selected = args.config or configuration_path(ROOT)
        source = selected if selected.is_absolute() else ROOT / selected
        validate_parameters = None
        if args.command in ("validate", "preprovision"):
            validate_parameters = lambda config: _validate_parameter_registrations(config, source)
        foundation_commands = ("capacity", "clear-inputs", "preprovision",
                               "postprovision", "finish-firewall-ca", "recover-sql-migration",
                               "recover-capture-access", "recover-build-workers", "predown", "postdown")
        config = (provider_registration_scope(source) if args.command == "register-providers"
                  else load_configuration(source, validate_parameters=validate_parameters,
                                          foundation_only=args.command in foundation_commands))
        if args.command in ("validate", "preprovision"):
            require_bastion_client_sources(config)
        workspace = local_paths(config, ROOT)
        workspace.checked(source)
        workspace.check_selection(config)
        if args.command == "clear-inputs":
            workspace.parameters.unlink(missing_ok=True)
            print("Generated credential inputs removed. Protected source files are unchanged.")
            return 0
        if args.command not in ("validate", "register-providers"):
            workspace.ensure()
        if args.command == "validate":
            print(json.dumps({
                "valid": True,
                "resourceGroups": config["resourceGroupNames"],
                "apiPublicationStatus": config["apiPublicationStatus"],
                "subnets": {
                    role: {"name": SUBNET_NAMES[role], "addressPrefix": prefix}
                    for role, prefix in config["network"]["subnetPrefixes"].items()
                },
            }))
        elif args.command == "capacity":
            from operations.common import lock_environment

            with lock_environment(workspace):
                azure_preflight(config)
                transport = ArmTransport(config)
                report = capacity_preflight(config, transport)
            print(json.dumps(report))
        elif args.command == "register-providers":
            from operations.common import lock_environment

            with lock_environment(workspace):
                azure_preflight(config)
                report = register_providers(config)
            print(json.dumps(report))
        elif args.command == "preprovision":
            preprovision(config)
        elif args.command == "postprovision":
            postprovision(config)
        elif args.command == "finish-firewall-ca":
            finish_firewall_ca(config)
        elif args.command == "recover-capture-access":
            from operations.common import lock_environment
            from .helpers.capture_access import recover_capture_access, recover_stale_assignments

            with lock_environment(workspace):
                azure_preflight(config)
                transport = ArmTransport(config)
                local = recover_capture_access(config, transport, workspace=workspace, save_json=protected_json)
                stale = recover_stale_assignments(config, transport)
            print(json.dumps({"captureRecovery": {"localReceiptChecked": local, "staleAssignmentsRemoved": stale}}))
        elif args.command == "recover-build-workers":
            from operations.common import lock_environment
            from .helpers.build_worker import recover_workers

            with lock_environment(workspace):
                azure_preflight(config)
                recover_workers(config, ArmTransport(config))
            print("Expired Linux build workers and their temporary roles were checked.")
        elif args.command == "recover-sql-migration":
            from operations.common import lock_environment
            from .helpers.sql_migration import recover, target

            with lock_environment(workspace):
                transport = ArmTransport(config)
                recover(config, target(config, args.component, transport), transport)
            print(json.dumps({"component": args.component, "sqlMigrationAccess": "removed"}))
        else:
            from .helpers.cleanup import CleanupError, pre_down, post_down
            if not (local_paths(config, ROOT).state / "latest.json").exists():
                raise DeploymentError("Recover the original infrastructure deployment outputs before cleanup because deployment state is missing")
            state = json.loads((local_paths(config, ROOT).state / "latest.json").read_text())
            _read_application_infrastructure_checkpoint(config)
            if args.command == "predown":
                # native downもbridgeを評価する。撤去中は秘密なしの入力だけを残す。
                write_arm_parameters(config, parameters(config, "core"))
            operation = pre_down if args.command == "predown" else post_down
            receipt_path = local_paths(config, ROOT).state / ("cleanup-" + args.command + ".json")
            receipt_path.unlink(missing_ok=True)
            try:
                def checkpoint(inventory: list[dict]) -> None:
                    # CAEの削除後は管理RG名をAzureから再取得できないため、
                    # 変更前に確認したIDを保護保存し、中断後の撤去でも引き継ぐ。
                    updated = {**state, "applicationInfrastructure": inventory}
                    protected_json((local_paths(config, ROOT).state / "latest.json"), updated)
                    state["applicationInfrastructure"] = inventory

                cleanup_transport = ArmTransport(config)

                def recover_build_workers() -> None:
                    from operations.common import lock_environment
                    from .helpers.build_worker import recover_workers

                    with lock_environment(workspace):
                        recover_workers(config, cleanup_transport, stop_active=True)

                options = {"checkpoint": checkpoint, "recover_build_workers": recover_build_workers} if args.command == "predown" else {}
                result = operation(source, state, cleanup_transport, **options)
                if args.command == "predown" and "relay" in config["network"]["subnetPrefixes"]:
                    from operations.common import lock_environment
                    from .helpers.capture_access import recover_capture_access, recover_stale_assignments, remove_role_definition

                    with lock_environment(workspace):
                        recover_capture_access(config, cleanup_transport, workspace=workspace, save_json=protected_json)
                        recover_stale_assignments(config, cleanup_transport)
                        remove_role_definition(config, cleanup_transport)
                receipt = {"subscriptionId": config["subscriptionId"], "tenantId": config["tenantId"],
                           "apimInstanceId": apim_instance_id(config),
                           "resourceStem": config["resourceStem"], "result": result,
                           "observedAtUtc": datetime.now(timezone.utc).isoformat()}
                protected_json(receipt_path, receipt)
                print(json.dumps(receipt, ensure_ascii=False))
            except CleanupError as error:
                raise DeploymentError(f"Cleanup requires attention: {error.code}: {error}") from error
            if args.command == "postdown":
                local_paths(config, ROOT).parameters.unlink(missing_ok=True)
                remove_ingress_secrets(config, ROOT)
                if receipt["result"].get("credentialManager", {}).get("status") == "unverified":
                    print("Credential Manager: 公開資源の撤去確認は終了しましたが、Microsoft内部アカウントの解放・"
                          "同名CM再構築は未確認です。同名account競合が起きた場合は、削除・配備の記録を添えて"
                          "Microsoftサポートへ確認してください。", file=sys.stderr)
        return 0
    except (ValueError, OSError, KeyError, DeploymentError, LogPrivacyError, OperationError) as error:
        # 任意の辞書や外部コマンドのstderrを、そのまま利用者向け出力へ混ぜない。
        message = str(error) if isinstance(error, (DeploymentError, ValueError, OperationError)) else type(error).__name__
        print("Infrastructure operation failed: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
