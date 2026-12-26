#!/usr/bin/env python3
"""用途別WAFの保守を計画し、明示指定時だけ既存の配備処理で反映する。"""
from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from catalog.standard_apis import infrastructure_api_definitions
from deployment.helpers.foundry_accounts import published_foundry_models
from deployment.helpers.foundry_receipt import publication_inventory, read_foundry_receipt
from operations import waf_policy
from operations.common import OperationContext, OperationError
from deployment.helpers.waf_body import DISABLED_GATEWAY_PROFILES

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/api-gateway/deploy"))
from gateway_ingress import configure_gateway_speech_waf, gateway_audit_backend, speech_content_type_paths


def run(context: OperationContext, *, scope: str = "all",
        execute: bool = False, manifest: Path | None = None) -> dict:
    """所有する経路を照合し、既存の限定除外・ETag保護をそのまま利用する。"""
    scopes = ("gateway", "portal") if scope == "all" else (scope,)
    if scope not in {"all", "gateway", "portal"}:
        raise OperationError("Select a Gateway or Portal WAF scope")
    config = context.config
    if "gateway" in scopes and config.get("apiDefinitions") == []:
        inventory = publication_inventory(config, context.state, read_foundry_receipt(context.workspace))
        models = published_foundry_models(config, inventory)
        config = {**config, "infrastructureApiDefinitions": infrastructure_api_definitions([], foundry_models=models)}
    data = waf_policy.load_manifest(manifest or waf_policy.MANIFEST)
    # SpeechはJSON項目のmanifestに含まれない。標準保守でのみ同じ公開操作を同期する。
    speech_config = {**config, "apiDefinitions": config.get("apiDefinitions")
                     or config.get("infrastructureApiDefinitions", [])}
    speech_paths, audit_backend = [], None
    if "gateway" in scopes and manifest is None and not config.get("gateway", {}).get("existingWafPolicyId"):
        speech_paths = speech_content_type_paths(speech_config)
        if execute and speech_paths:
            audit_backend = gateway_audit_backend(speech_config, context.state)
    if execute:
        resource_id = waf_policy.gateway_id(config)
        context.verify_resource(resource_id, "2024-05-01", "Microsoft.Network/applicationGateways")
    result = waf_policy.reconcile(config, context.transport if execute else None,
                                  scopes=scopes, manifest=data, execute=execute,
                                  progress=lambda *args, **kwargs: None)
    if speech_paths and result["status"] in ("planned", "reconciled"):
        result["profiles"].append({"name": "g-speech", "scope": "gateway", "paths": speech_paths,
                                   "requestBodyCheck": "g-speech" not in DISABLED_GATEWAY_PROFILES,
                                   "exclusions": []})
        if execute:
            speech = configure_gateway_speech_waf(speech_config, context.transport, audit_backend=audit_backend,
                                                  progress=lambda *args, **kwargs: None)
            if speech["required"]:
                result["status"] = "reconciled"
                result["azureWrites"] += int(speech["policyUpdated"]) + int(speech["gatewayUpdated"])
                result["policyUpdates"] = result.get("policyUpdates", 0) + int(speech["policyUpdated"])
                result["gatewayUpdated"] = result.get("gatewayUpdated", False) or speech["gatewayUpdated"]
            elif result["status"] == "planned":
                result["status"] = "waf-not-enabled-skipped"
    context.record("waf", {"execute": execute, "result": result})
    return result


def main(argv=None) -> int:
    """通常の計画と、ローカル排他を伴う反映を区別する。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--scope", choices=("gateway", "portal", "all"), default="all")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        context = OperationContext.load(args.config)
        if args.execute:
            with context.locked():
                current = OperationContext.load(args.config)
                if current.workspace != context.workspace:
                    raise OperationError("WAF configuration changed its selected environment before the operation lock")
                result = run(current, scope=args.scope, execute=True, manifest=args.manifest)
        else:
            result = run(context, scope=args.scope, manifest=args.manifest)
        print(json.dumps({"status": result["status"], "azureWrites": result.get("azureWrites", 0)}))
        return 0
    except (OperationError, ValueError, OSError, KeyError, TypeError):
        print(json.dumps({"status": "failed", "message": "WAF operation stopped; inspect the protected record and current state"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
