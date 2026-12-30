#!/usr/bin/env python3
"""PII 用の初期鍵、専用 ACA、APIM の REST 接続、Responses WebSocket を個別配備する。"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"

import argparse
import json
from pathlib import Path
import re
import secrets
import time
from uuid import uuid4

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.arm_response import DeploymentError, require_success
from deployment.helpers import pii_image
from deployment.helpers.apim_generations import assert_current_instance
from deployment.helpers.apim_naming import apim_instance_id
from deployment.helpers.configuration import load_configuration_source, normalize_configuration
from deployment.helpers.current_foundation import _owned, _prefix, base_state
from deployment.helpers.foundry_receipt import verify_foundry_account
from deployment.helpers.paths import REPOSITORY, LocalPaths
from deployment.helpers.pii_foundation import verify_receipt_store
from deployment.helpers.pii_platform import read_pii_environment, verify_pii_platform
from deployment.helpers.pii_routing import PII_KEY, verify_routing
from deployment.helpers.private_permissions import check_private_permissions
from deployment.helpers.registry_naming import registry_name
from deployment.helpers.responses_activation import switch_socket
from deployment.helpers.responses_catalog import audit_socket_ready, resolve_websocket_source, uses_responses
from deployment.helpers.responses_endpoint import responses_socket_open
from deployment.helpers.subnet_names import subnet_resource_id
from deployment.helpers.tags import managed_resource_tags
from deployment.lifecycle import ArmTransport, protected_json, run
from operations.common import OperationError, lock_environment

APP = REPOSITORY / "apps/pii-relay/deploy/main.bicep"
ROUTING = REPOSITORY / "apps/api-gateway/deploy/pii-routing.bicep"
STAGES = ("keys", "app", "rest", "websocket", "websocket-stop")
KEYS = (("apimVault", PII_KEY), ("keyVault", "core-pii-receipt-key"))
VAULT_API = "2024-11-01"
KEY_PENDING = "pii-key-pending.json"
GENERATION = "egakumi-pii-generation"


def selected_workspace(path, stage):
    """設定を開く前に親と出力先を確認する。計画時はファイルを作らない。"""
    path = path.expanduser().absolute()
    workspace = LocalPaths(REPOSITORY, path.parent.name)
    if path != workspace.params or workspace.checked(path) != workspace.params:
        raise ValueError("Use the selected environment's params.local.json")
    for directory in (workspace.root.parent, workspace.root):
        check_private_permissions(directory, directory=True)
    check_private_permissions(path)
    if workspace.checked(workspace.state).exists():
        check_private_permissions(workspace.state, directory=True)
        stage_record = KEY_PENDING if stage == "keys" else f"pii-{stage}-deployment.json"
        for name in ("latest.json", "cleanup-postdown.json", stage_record):
            record = workspace.checked(workspace.state / name)
            if record.exists():
                check_private_permissions(record)
    return workspace


def _key_metadata(transport, path):
    """指定 Vault の ARM メタデータだけを照合し、未作成の 404 だけを区別する。"""
    result = transport.request("GET", path + "?api-version=" + VAULT_API)
    if (result["statusCode"] == 404 and (result.get("body") or {}).get("error", {}).get("code")
            in ("SecretNotFound", "ResourceNotFound")):
        return None
    secret = require_success(result, "Read PII key metadata", allowed=(200,))
    attributes = secret.get("properties", {}).get("attributes", {})
    if (str(secret.get("id")).casefold() != path.casefold()
            or str(secret.get("type")).casefold() != "microsoft.keyvault/vaults/secrets"
            or attributes.get("enabled") is not True or (attributes.get("nbf") or 0) > time.time()
            or attributes.get("exp") is not None and attributes["exp"] <= time.time()):
        raise ValueError("Verify both PII keys and their validity before deployment")
    return secret


def _missing_keys(config, transport, ids):
    pending = []
    for vault, key in KEYS:
        _owned(config, transport, ids[vault], VAULT_API, "svc")
        path = ids[vault] + "/secrets/" + key
        if _key_metadata(transport, path) is None:
            pending.append(path)
    return pending


def _verify_generation(secret, generation):
    if secret is None or (secret.get("tags") or {}).get(GENERATION) != generation:
        raise DeploymentError("Check pending PII key creation and its generation before retrying")


def prepare_keys(config, transport, workspace, *, execute, progress, sleep=time.sleep):
    """初回だけ鍵を作成する。既存アプリの鍵の再発行やローテーションは行わない。"""
    ids = base_state(config)["serviceResourceIds"]
    pending = _missing_keys(config, transport, ids)
    # PUT の応答を失っても、同じ世代を確認できるまで作成要求を再送しない。
    record = workspace.checked(workspace.state / KEY_PENDING)
    if record.exists():
        check_private_permissions(record)
        previous = json.loads(record.read_text(encoding="utf-8"))
        resource, generation = previous["resource"], previous["generation"]
        if (resource not in {ids[v] + "/secrets/" + k for v, k in KEYS}
                or not re.fullmatch(r"[a-f0-9]{32}", generation)):
            raise ValueError("Unexpected pending PII key creation record")
        _verify_generation(_key_metadata(transport, resource), generation)
        if resource in pending:
            raise DeploymentError("Key Vault metadata changed during verification")
        if execute:
            record.unlink()
    progress(f"初回作成が必要な PII 用の鍵は {len(pending)} 件です。")
    if not pending:
        return
    gateway = config.get("gateway", {})
    target = _prefix(config, "svc") + "Microsoft.App/containerApps/ca-" + config["resourceStem"] + "-pii"
    if (gateway.get("piiRelayEnabled")
            or _owned(config, transport, target, "2025-07-01", "svc", ready=False, optional=True) is not None):
        raise ValueError("Inspect missing keys for the existing PII relay before recovery")
    reference = ids["apim"] + "/namedValues/" + PII_KEY + "?api-version=2025-09-01-preview"
    result = transport.request("GET", reference)
    if result["statusCode"] != 404:
        require_success(result, "Check APIM PII reference", allowed=(200,))
        raise ValueError("Inspect missing keys for the existing APIM reference before recovery")
    if not execute:
        return
    for path in pending:
        if _key_metadata(transport, path) is not None:
            raise ValueError("The PII key inventory changed before creation")
        generation = uuid4().hex
        tags = {**managed_resource_tags(config, "svc", deployment="script"), GENERATION: generation}
        body = {"tags": tags, "properties": {"attributes": {"enabled": True},
                                             "value": secrets.token_urlsafe(32)}}
        protected_json(record, {"resource": path, "generation": generation})
        response = transport.request("PUT", path + "?api-version=" + VAULT_API, body,
                                     headers={"If-None-Match": "*"})
        if response["statusCode"] in (400, 401, 403, 404, 409, 412):
            # 明示的に拒否された要求。競合・論理削除を含め、この実行内で再送しない。
            record.unlink()
        require_success(response, "Create initial PII key", allowed=(200, 201, 202))
        for attempt in range(6):
            current = _key_metadata(transport, path)
            if current is not None:
                _verify_generation(current, generation)
                record.unlink()
                break
            if attempt < 5:
                sleep(2)
        else:
            raise DeploymentError("Check initial PII key creation before retrying")


def dependencies(config, transport):
    """管理プレーンのメタデータだけを読む。秘密の取得や上書きはしない。"""
    state = base_state(config)
    ids = state["serviceResourceIds"]
    subnet = subnet_resource_id(config, "apim")
    current = require_success(transport.request("GET", subnet + "?api-version=2024-05-01"), "Read APIM subnet")
    properties = current.get("properties") or {}
    if (str(current.get("id")).casefold() != subnet.casefold()
            or properties.get("provisioningState") != "Succeeded"
            or properties.get("addressPrefix") != config["network"]["subnetPrefixes"]["apim"]):
        raise ValueError("APIM subnet differs from the selected configuration")
    if _missing_keys(config, transport, ids):
        raise ValueError("Prepare the initial PII keys before deployment")
    verify_receipt_store(config, transport, require_ready=True)
    for account in ("foundryLanguage", "foundryCreative"):
        resource = ids[account]
        value = require_success(transport.request("GET", resource + "?api-version=2025-06-01"), "Read Foundry")
        verify_foundry_account(config, value, resource, state["serviceLocations"][account])
    return state


def check_app(config, transport, platform, *, expected_digest=None):
    """初回は未作成を許し、更新・再試行は選択した環境だけに限る。"""
    target = _prefix(config, "svc") + "Microsoft.App/containerApps/" + platform["appName"]
    app = _owned(config, transport, target, "2025-07-01", "svc", ready=bool(expected_digest),
                 optional=not expected_digest)
    if not app:
        return
    props = app["properties"]
    bindings = [props[k] for k in ("environmentId", "managedEnvironmentId") if props.get(k)]
    containers = (props.get("template") or {}).get("containers") or []
    if (not bindings or any(rid.casefold() != platform["environmentId"].casefold() for rid in bindings)
            or len(containers) != 1 or containers[0].get("name") != "pii-relay"):
        raise ValueError("A different application occupies the PII relay name")
    if expected_digest:
        expected = registry_name(config["resourceStem"]) + ".azurecr.io/pii-relay@" + expected_digest
        if containers[0].get("image") != expected:
            raise ValueError("The active PII image differs from the selected digest")


def _deploy(config, transport, stage, template, values, *, sleep=time.sleep):
    # 今回の配備だけを追跡し、以前の成功記録で今回の更新を省略しない。
    rid = (_prefix(config, "svc") + "Microsoft.Resources/deployments/" + config["resourceStem"]
           + "-pii-" + stage + "-" + uuid4().hex[:12])
    url = rid + "?api-version=2022-09-01"
    request = {"properties": {"mode": "Incremental", "template": template,
                               "parameters": {k: {"value": v} for k, v in values.items()}}}
    require_success(transport.request("PUT", url, request), "Deploy PII resources", allowed=(200, 201, 202))
    for attempt in range(180):
        current = transport.request("GET", url)
        # ARM 受付直後に配備情報がまだ見えない間も、同じ配備の読取りだけを再試行する。
        if current["statusCode"] == 404 and attempt < 3:
            sleep(10)
            continue
        item = require_success(current, "Check PII deployment")
        if str(item.get("id")).casefold() != rid.casefold():
            raise ValueError("Unexpected PII deployment identity")
        status = item["properties"]["provisioningState"]
        if status == "Succeeded":
            return
        if status in ("Canceled", "Failed"):
            raise DeploymentError("The selected PII deployment did not succeed")
        sleep(10)
    raise DeploymentError("Check the pending PII deployment before retrying")


def apply_stage(source, args, workspace, transport, *, progress=lambda _: None):
    stage, digest = args.stage, args.image_digest
    if stage not in STAGES or digest is not None and (
            stage != "app" or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
        raise ValueError("Use a sha256 digest only for the PII application")
    config = normalize_configuration(source)
    if stage == "websocket-stop":
        progress("専用 API の新規 WebSocket 接続を停止するため、対象と現在の接続先を確認します。")
        switch_socket(config, transport, execute=args.execute)
        return
    if not config["network"]["subnetPrefixes"].get("pii"):
        raise ValueError("Prepare the PII subnet before deploying the relay")
    if stage == "keys":
        prepare_keys(config, transport, workspace, execute=args.execute, progress=progress)
        return
    if stage != "app" and not config.get("publishApis"):
        raise ValueError("API routing requires publishApis=true")
    progress("Bicep と専用サブネット、鍵の有効期間、検査記録、Foundry を確認します。")
    template = run(["az", "bicep", "build", "--file", str(APP if stage == "app" else ROUTING), "--stdout"])
    state = dependencies(config, transport)
    values = {"stem": config["resourceStem"]}
    if stage == "app":
        progress("内部環境、既存アプリ、実行・取得 ID、イメージの参照先を確認します。")
        platform = read_pii_environment(config, transport)
        check_app(config, transport, platform)
        for purpose in ("pii", "pii-pull"):
            identity = (_prefix(config, "id") + "Microsoft.ManagedIdentity/userAssignedIdentities/id-"
                        + config["resourceStem"] + "-" + purpose)
            _owned(config, transport, identity, "2023-01-31", "id", ready=False, optional=True)
        registry = pii_image.registry_state(config, transport)
        if not args.execute:
            if not digest:
                pii_image.bundle()
            return
        if not digest:
            progress("登録済みのビルド結果を確認し、必要な場合だけイメージを作成します。")
            digest = pii_image.build(config, transport, registry, workspace, protected_json)
        values.update(platform=platform, imageDigest=digest, apimPrefix=config["network"]["subnetPrefixes"]["apim"],
                      grantCreativeModelsAccess=config["services"]["grantApimFoundryModelsAccess"])
    else:
        socket = stage == "websocket"
        active = False
        progress("PII 専用 ACA と APIM の現在の接続設定を確認します。")
        if socket:
            config = resolve_websocket_source(config, transport, source, state)
            if not config.get("apiDefinitions") or not uses_responses(config):
                raise ValueError("Publish Responses before preparing WebSocket routing")
            if (config["gateway"].get("responsesWebSocketEnabled") is not True
                    or not audit_socket_ready(config, transport)):
                raise ValueError("Prepare the audit relay before enabling Responses WebSocket")
            active = responses_socket_open(config, transport)
        platform = verify_pii_platform(config, transport)
        flags = verify_routing(config, transport, platform, provision_socket=socket, after=active)
        if socket and active:
            progress("既に開通している WebSocket の認証と転送先を確認しました。")
            return
        if not args.execute:
            return
        values.update(apimInstanceId=apim_instance_id(config), provisionResponsesSocket=socket, **flags)
    progress("選択した段階のリソースを増分配備します。")
    _deploy(config, transport, stage, template, values)
    progress("配備したリソースを読み戻して照合します。")
    current = verify_pii_platform(config, transport)
    if current != platform:
        raise ValueError("The selected PII environment changed during deployment")
    if stage == "app":
        check_app(config, transport, current, expected_digest=digest)
    elif socket:
        progress("閉鎖中の接続先、認証、Product 所属と監査中継を照合してから開通します。")
        if (responses_socket_open(config, transport) or not audit_socket_ready(config, transport)
                or verify_routing(config, transport, current, provision_socket=True, after=True,
                                  closed_required=True) != flags):
            raise ValueError("Responses WebSocket changed while preparing access")
        switch_socket(config, transport, open_host=current["backendHost"], execute=True)
        if verify_routing(config, transport, current, provision_socket=True, after=True) != flags:
            raise ValueError("Responses access changed after activation")
    elif verify_routing(config, transport, current, provision_socket=False, after=True) != flags:
        raise ValueError("Responses access changed during routing deployment")
    record = workspace.checked(workspace.state / ("pii-" + stage + "-deployment.json"))
    protected_json(record, {"stage": stage, "imageDigest": digest, "targetVerified": True, "runtimeVerified": False})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="選択環境の params.local.json")
    parser.add_argument("--stage", choices=STAGES, required=True, help="今回確認または配備する段階")
    parser.add_argument("--image-digest", help="app 段階で既存イメージを使う場合の SHA-256 ダイジェスト")
    parser.add_argument("--execute", action="store_true", help="指定した段階を配備する。省略時は Azure の読取りのみ")
    args = parser.parse_args(argv)
    workspace = selected_workspace(args.config, args.stage)

    def perform():
        if args.execute:
            selected_workspace(args.config, args.stage)
        selected = load_configuration_source(workspace.params)
        workspace.check_selection(selected)
        if selected["environmentName"] != workspace.environment:
            raise ValueError("The selected PII environment changed before deployment")
        config = normalize_configuration(selected)
        assert_current_instance(config, workspace)
        apply_stage(selected, args, workspace, ArmTransport(config),
                    progress=lambda message: print(f"[{args.stage}] {message}", flush=True))

    if args.execute:
        with lock_environment(workspace):
            perform()
        print("PII 配備後の設定照合が完了しました。実通信は別途確認してください。")
    else:
        perform()
        print("PII の配備入力と現在の依存先を確認しました。Azure の変更はありません。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, KeyError, TypeError, AttributeError, DeploymentError, OperationError):
        raise SystemExit("PII の配備を停止しました。対象の設定、依存先、配備状態を確認してください。") from None
