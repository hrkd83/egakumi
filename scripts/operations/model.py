#!/usr/bin/env python3
"""config正本のモデル一配備を計画し、明示実行で作成・更新する。"""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import copy
from contextlib import nullcontext
import json
from pathlib import Path
import re
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers import capacity
from deployment.arm_response import same_azure_location
from deployment.helpers.foundry_accounts import (FOUNDRY_INITIAL_SKU, ai_account_location, concrete_model_version,
                                                 model_account, published_foundry_models)
from deployment.helpers.foundry_receipt import publication_inventory, read_foundry_receipt
from deployment.helpers.paths import STANDARD_CONFIG_PROFILES
from operations.common import OperationContext, OperationError, poll_delay


API = "2025-06-01"
TYPE = "Microsoft.CognitiveServices/accounts/deployments"
# 容量PATCHはsku、作成・版変更PUTはDeploymentを受ける。変更要求は再送しない。
# https://learn.microsoft.com/rest/api/microsoftfoundry/accountmanagement/deployments/update?view=rest-microsoftfoundry-accountmanagement-2025-06-01
# https://learn.microsoft.com/rest/api/microsoftfoundry/accountmanagement/deployments/create-or-update?view=rest-microsoftfoundry-accountmanagement-2025-06-01
READ_ONLY = {"provisioningState", "capabilities", "callRateLimit", "rateLimits",
             "dynamicThrottlingEnabled", "currentCapacity"}


def _read(context, target: str) -> dict:
    """指定した一配備の存在・ID・種類だけを確認し、応答本文は表示しない。"""
    response = context.request("GET", target, API)
    if response.get("statusCode") == 404:
        return response
    value = response.get("body")
    if (response.get("statusCode") != 200 or not isinstance(value, dict)
        or str(value.get("id", "")).casefold() != target.casefold()
        or str(value.get("type", "")).casefold() != TYPE.casefold()
        or not isinstance(value.get("properties"), dict)
        or not isinstance(value.get("sku"), dict)
        or not isinstance(value["properties"].get("model"), dict)):
        raise OperationError("Model deployment metadata could not be verified")
    return response


def _etag(response: dict) -> str | None:
    """返された具体的ETagだけを使用し、空値・重複・wildcardを拒否する。"""
    headers = response.get("headers", {})
    if headers is None:
        headers = {}
    if not isinstance(headers, dict):
        raise OperationError("Invalid concurrency metadata")
    values = [v for k, v in headers.items() if str(k).casefold() == "etag"]
    body = response.get("body") or {}
    if "etag" in body:
        values.append(body["etag"])
    if not values:
        return None
    if (len([k for k in headers if str(k).casefold() == "etag"]) > 1
        or any(not isinstance(v, str) or len(v) > 512
               or not re.fullmatch(r'(?:W/)?"[^"\x00-\x20\x7f,]+"|[A-Za-z0-9._:-]+', v)
               or v.strip('"') == "*"
               for v in values) or len(set(values)) != 1):
        raise OperationError("Invalid concurrency metadata")
    return values[0]


def _writable(value: dict) -> dict:
    """設定値を保持し、公開仕様の読取専用・稼働容量だけを更新本文から除く。"""
    result = {key: copy.deepcopy(value[key]) for key in ("sku", "properties", "tags") if key in value}
    properties = result["properties"]
    for key in READ_ONLY:
        properties.pop(key, None)
    properties.get("model", {}).pop("callRateLimit", None)
    if not result.get("tags"):
        result.pop("tags", None)
    return result


def _contains(actual, expected) -> bool:
    """新規配備は要求値をすべて確認し、サービスが補う既定値を許す。"""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and _contains(actual[k], v) for k, v in expected.items())
    return actual == expected


def _summary(value: dict | None) -> dict | None:
    """計画・復旧で必要なモデル識別と採用値だけを保護記録へ渡す。"""
    if value is None:
        return None
    properties = value.get("properties", {})
    model = properties.get("model", {})
    return {"model": {k: model.get(k) for k in ("format", "name", "version")},
            "sku": copy.deepcopy(value.get("sku")),
            "versionUpgradeOption": properties.get("versionUpgradeOption")}


def _regional_model_catalog(context, account: str) -> list:
    catalog = json.loads(context.run_cli([
        "az", "cognitiveservices", "model", "list", "--location", ai_account_location(context.config, account),
        "--subscription", context.config["subscriptionId"], "-o", "json",
    ], timeout_seconds=120))
    if not isinstance(catalog, list):
        raise capacity.Unverified()
    return catalog


def _creation_capacity(context, deployment: dict, *, require_ga: bool = False) -> int:
    """標準環境は対象リージョンで配備SKUが許容する最小容量を使う。"""
    if context.config.get("capacityProfile") not in STANDARD_CONFIG_PROFILES:
        return deployment["capacity"]
    try:
        catalog = _regional_model_catalog(context, model_account(deployment))
        match = capacity.ga_foundry_sku_matches if require_ga else capacity.model_sku_matches
        usage_name = deployment.get("quotaUsageName")
        choices = [sku for _, sku in match(catalog, deployment)
                   if usage_name is None or usage_name == sku.get("usageName")]
        usage_names = {sku.get("usageName") for sku in choices}
        if len(usage_names) != 1 or any(not isinstance(name, str) or not name for name in usage_names):
            raise capacity.Unverified()
        minima = {capacity.minimum_model_capacity(sku.get("capacity")) for sku in choices}
        if len(minima) != 1:
            raise capacity.Unverified()
        return minima.pop()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OperationError("The initial model capacity could not be verified") from None


def _pause(delay, deadline, sleep, monotonic) -> bool:
    """待機指示を短縮せず、期限内だけ最大60秒ずつ待って次のGETを許す。"""
    if delay >= deadline - monotonic():
        return False
    while delay > 0:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        seconds = min(delay, remaining, 60)
        sleep(seconds)
        delay -= seconds
    return monotonic() < deadline


def operate(context, name: str, intent: str, *, model_version: str | None = None, allow_version_change: bool = False,
            execute: bool = False, sleep=time.sleep, monotonic=time.monotonic,
            timeout: float = 900) -> dict:
    """一配備を照合し、計画または一変更要求と有限の読戻しを実施する。

    configのモデル名・形式・SKUを既存配備の別用途へ置換しない。ETagのないAPIは
    直前比較で停止条件を設けるが、外部操作との原子的競合防止は保証しない。
    """
    rows = [row for row in context.config["services"]["modelDeployments"] if row["name"] == name]
    if (len(rows) != 1 or intent not in ("create", "update")
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name)):
        raise OperationError("Select one configured deployment and an explicit intent")
    if model_version is not None and (intent != "update" or not allow_version_change or not concrete_model_version(model_version)):
        raise OperationError("A target model version requires an explicit update and version-change option")
    row = rows[0]
    automatic = "skuName" not in row
    if automatic:
        foundry_receipt = read_foundry_receipt(context.workspace)
        inventory_state = publication_inventory(context.config, context.state, foundry_receipt)
        inventory = inventory_state.get("foundryModels")
        if not isinstance(inventory, list):
            raise OperationError("The verified Foundry deployment inventory is missing or malformed")
        recorded = [item for item in inventory if isinstance(item, dict) and item.get("name") == name]
        if len(recorded) == 1:
            try:
                row, = published_foundry_models({"services": {"modelDeployments": [row]}}, {"foundryModels": recorded})
            except ValueError as error:
                raise OperationError(str(error)) from None
        elif (not recorded and foundry_receipt is not None and model_version is not None
              and any(item["name"] == name for item in inventory_state["skippedFoundryModels"])):
            # Explicit version recovery still verifies the live identity, policy, and target GA version.
            row = {**row, "skuName": FOUNDRY_INITIAL_SKU}
        else:
            raise OperationError("This model has no verified Foundry SKU; run the Foundry deployment first")
    if model_version is not None:
        row = {**row, "modelVersion": model_version}
    account_key = model_account(row)
    account = context.service_id(account_key)
    parent = context.verify_resource(account, API, expected_type="Microsoft.CognitiveServices/accounts")
    if context.config.get("foundryLocations"):
        region = ai_account_location(context.config, account_key)
        if not (same_azure_location(parent.get("location"), region)
                and same_azure_location(context.state.get("serviceLocations", {}).get(account_key), region)):
            raise OperationError("The selected Foundry account differs from the configured region")
    if (not isinstance(parent.get("properties"), dict)
        or parent["properties"].get("provisioningState") != "Succeeded"):
        raise OperationError("The Foundry account is not ready")
    target = account + "/deployments/" + name
    observed = _read(context, target)
    current = observed.get("body") if observed["statusCode"] == 200 else None
    if (intent == "create") != (current is None):
        raise OperationError("Create or update intent differs from the current deployment")
    desired = {"sku": {"name": row["skuName"],
                       "capacity": _creation_capacity(context, row, require_ga=automatic) if current is None else row["capacity"]},
               "properties": {"model": {"format": row["modelFormat"], "name": row["modelName"],
                                         "version": row["modelVersion"]},
                              "versionUpgradeOption": row["versionUpgradeOption"]}}
    method, body = "PUT", desired
    if current is not None:
        properties = current.get("properties", {})
        model = properties.get("model", {})
        if properties.get("provisioningState") != "Succeeded":
            raise OperationError("Reconcile the existing model operation before updating")
        if (model.get("format") != row["modelFormat"] or model.get("name") != row["modelName"]
            or current.get("sku", {}).get("name") != row["skuName"]
            or properties.get("versionUpgradeOption") != row["versionUpgradeOption"]):
            raise OperationError("Existing model identity, SKU or upgrade policy differs")
        live_version = model.get("version")
        if not concrete_model_version(live_version):
            raise OperationError("The current model version could not be verified")
        target_version = live_version if automatic and model_version is None else row["modelVersion"]
        version_changed = live_version != target_version
        if version_changed and not allow_version_change:
            raise OperationError("Version changes require an explicit version-change option")
        if version_changed and properties.get("dynamicThrottlingEnabled") not in (None, False):
            # 2025-06-01ではreadOnlyだが、非既定の既存動作をPUTで保持できると仮定しない。
            raise OperationError("The existing dynamic throttling setting cannot be safely preserved by a version PUT")
        if version_changed and model_version is not None:
            try:
                if not capacity.ga_foundry_sku_matches(_regional_model_catalog(context, account_key), row):
                    raise capacity.Unverified()
            except (ValueError, KeyError, TypeError, AttributeError):
                raise OperationError("The requested model version could not be verified as GA on the current SKU") from None
        desired = _writable(current)
        if context.config.get("capacityProfile") in STANDARD_CONFIG_PROFILES:
            # 標準環境の版変更は、個別配備で確定した現在の容量を引き継ぐ。
            actual_capacity = desired["sku"].get("capacity")
            if type(actual_capacity) is not int or actual_capacity < 1:
                raise OperationError("The existing model capacity could not be verified")
        else:
            desired["sku"]["capacity"] = row["capacity"]
        desired["properties"]["model"]["version"] = target_version
        method = "PUT" if version_changed else "PATCH"
        body = copy.deepcopy(desired) if version_changed else {"sku": desired["sku"]}
        if version_changed and "currentCapacity" in properties:
            # 仕様上書込可能な値はPUTでも保持する。読戻しでは稼働容量と設定上限を分ける。
            body["properties"]["currentCapacity"] = properties["currentCapacity"]
    changed = current is None or _writable(current) != desired
    return submit_model_change(context, target, intent, observed, desired, method, body,
                               changed=changed, execute=execute, sleep=sleep, monotonic=monotonic, timeout=timeout)


def submit_model_change(context, target: str, intent: str, observed: dict, desired: dict, method: str, body: dict,
                        *, changed: bool, execute: bool, sleep=time.sleep, monotonic=time.monotonic,
                        timeout: float = 900) -> dict:
    """Submit one checked change, never replay its request, and verify the final settings."""
    current = observed.get("body") if observed["statusCode"] == 200 else None
    etag = _etag(observed)
    receipt = {"status": "planned", "resourceId": target, "intent": intent,
               "method": method, "changed": changed, "before": _summary(current),
               "expected": _summary(desired), "ifMatchAvailable": etag is not None,
               "nonAtomicComparison": True, "requestSubmitted": False,
               "requestAttempted": False, "requestAccepted": False, "runtimeVerified": False}
    context.record("model", receipt)
    if not execute or not changed:
        receipt["status"] = "planned" if not execute else "unchanged"
        if execute:
            context.record("model", receipt)
        return receipt
    fresh = _read(context, target)
    if (fresh.get("statusCode") != observed.get("statusCode") or
        current is not None and (fresh.get("body") != current or _etag(fresh) != etag)):
        raise OperationError("Model changed after comparison; prepare a new plan")
    headers = {"If-None-Match": "*"} if current is None else {"If-Match": etag} if etag else None
    # 条件ヘッダーのAPI側保証に依存せず、直前GETと最後の設定照合も必須にする。
    context.record("model", {**receipt, "status": "requesting", "requestAttempted": True})
    updated = context.request(method, target, API, body=body, headers=headers)
    receipt.update(requestAttempted=True, requestSubmitted=True, httpStatus=updated.get("statusCode"))
    if updated.get("statusCode") not in (200, 201, 202):
        context.record("model", {**receipt, "status": "rejected"})
        raise OperationError("Model update was rejected; inspect current state before retrying")
    receipt["requestAccepted"] = True
    context.record("model", {**receipt, "status": "accepted"})
    deadline = monotonic() + timeout
    delay = poll_delay(updated, default=0)
    for _ in range(180):
        if not _pause(delay, deadline, sleep, monotonic):
            break
        readback = _read(context, target)
        value = readback.get("body") if readback["statusCode"] == 200 else None
        state = (value or {}).get("properties", {}).get("provisioningState")
        if state == "Succeeded":
            actual = _writable(value)
            matches = _contains(actual, desired) if current is None else actual == desired
            if not matches and (current is None or actual != _writable(current)):
                raise OperationError("Model readback differs from the requested settings")
            if (current is not None and "dynamicThrottlingEnabled" in current["properties"]
                and value["properties"].get("dynamicThrottlingEnabled") != current["properties"]["dynamicThrottlingEnabled"]):
                raise OperationError("The existing dynamic throttling setting changed")
            if matches:
                receipt.update(status="applied", requestSubmitted=True, after=_summary(value))
                context.record("model", receipt)
                return receipt
        elif not (current is None and readback["statusCode"] == 404) and state not in ("Accepted", "Creating", "Updating", "Moving"):
            raise OperationError("Model operation is not confirmed successful")
        delay = poll_delay(readback)
    raise OperationError("Model operation is pending; do not repeat the change blindly")


def main(argv=None) -> int:
    """秘密や実資源IDを表示せず、計画・変更結果の要約だけを返す。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--name", required=True)
    parser.add_argument("--intent", required=True, choices=("create", "update"))
    parser.add_argument("--model-version")
    parser.add_argument("--allow-version-change", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    context = None
    try:
        context = OperationContext.load(args.config)
        with context.locked() if args.execute else nullcontext():
            result = operate(context, args.name, args.intent, model_version=args.model_version, allow_version_change=args.allow_version_change,
                             execute=args.execute)
        print(json.dumps({"status": result["status"], "changed": result["changed"]}))
        return 0
    except (OperationError, ValueError, OSError, KeyError, TypeError):
        if context is not None:
            try:
                context.record("model", {"status": "failed", "execute": args.execute,
                                         "reason": "inspect-operation-and-current-model"})
            except (OperationError, ValueError, OSError, TypeError):
                pass
        print("Model maintenance stopped; inspect the protected operation records.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
