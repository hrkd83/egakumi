"""Codex 用の表示候補。モデルの実行権限は推論要求ごとに判定する。"""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import re


_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
_DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_REQUIRED = {"name", "model", "version"}
_LIMITS = {"contextWindow", "maxOutputTokens"}
_PLACEMENT = {"sku", "location"}


class CatalogUnavailable(RuntimeError):
    """配備時の候補を確認できない。要求のバージョン不正とは区別する。"""


def _version(value: str) -> tuple[int, ...]:
    """Codex はプレリリースの接尾辞を除いた版を送る。"""
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError("Invalid Codex client version")
    return tuple(int(part) for part in value.split("."))


# OpenAI Codex, Copyright 2025 OpenAI (Apache-2.0).
# 出典と更新手順は README の「Codex のモデルカタログ」を参照。
_MIN_CLIENT = "0.177.0"
_PROFILES = {
    model["slug"].casefold(): model
    for model in json.loads(Path(__file__).with_name("codex_models.json").read_text(encoding="utf-8"))["models"]
}

# 一覧の採否には使わない。Codex が Fast を提供し、Foundry の Priority processing にも
# 掲載された基底モデルと版だけ、配備条件を照合する。出典は README の「Codex のモデルカタログ」。
_FAST_VERSIONS = {
    "gpt-6-sol": "2026-09-22",
    "gpt-5.6-sol": "2026-07-09",
    "gpt-5.6-terra": "2026-07-09",
    "gpt-5.5": "2026-04-24",
}
_US_ZONES = {"centralus", "eastus", "eastus2", "northcentralus", "southcentralus", "westus", "westus3"}
_GLOBAL_REGIONS = _US_ZONES | {
    "australiaeast", "brazilsouth", "canadacentral", "canadaeast", "francecentral", "germanywestcentral",
    "italynorth", "japaneast", "koreacentral", "norwayeast", "polandcentral", "southafricanorth",
    "southeastasia", "southindia", "spaincentral", "swedencentral", "switzerlandnorth", "switzerlandwest",
    "uaenorth", "uksouth", "westeurope",
}


def _supports_fast(item: dict, base: str) -> bool:
    if _FAST_VERSIONS.get(base) != item["version"]:
        return False
    location = item.get("location", "").replace(" ", "").casefold()
    if item.get("sku") == "DataZoneStandard":
        return location in _US_ZONES and base in {"gpt-6-sol", "gpt-5.5"}
    if item.get("sku") == "GlobalStandard":
        return location in _GLOBAL_REGIONS or (location == "northeurope" and base == "gpt-5.5")
    return False


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CatalogUnavailable()
        result[key] = value
    return result


def _text(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 160 and value.strip() == value and value.isprintable()


def _deployments() -> list[dict]:
    try:
        data = json.loads(os.environ.get("FOUNDRY_RESPONSES_CATALOG", ""), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise CatalogUnavailable() from None
    if (not isinstance(data, dict) or set(data) != {"schemaVersion", "models"}
            or type(data["schemaVersion"]) is not int or data["schemaVersion"] != 1
            or not isinstance(data["models"], list)):
        raise CatalogUnavailable()
    seen = set()
    for item in data["models"]:
        if (not isinstance(item, dict) or not _REQUIRED <= item.keys() <= _REQUIRED | _LIMITS | _PLACEMENT
                or not all(_text(item[key]) for key in _REQUIRED)
                or (_PLACEMENT & item.keys() and not all(_text(item.get(key)) for key in _PLACEMENT))
                or not _DEPLOYMENT.fullmatch(item["name"])
                or item["name"].casefold() in seen):
            raise CatalogUnavailable()
        for key in _LIMITS & item.keys():
            if type(item[key]) is not int or not 0 < item[key] <= 2**63 - 1:
                raise CatalogUnavailable()
        seen.add(item["name"].casefold())
    return data["models"]


def _generic_model(name: str) -> dict:
    # Codex の ModelInfo に必要な項目と、未確認の任意機能を広告しない既定値。
    # truncation_policy はツール結果の切り詰め用。Foundry の出力上限とは独立。
    return {
        "display_name": name,
        "minimal_client_version": _MIN_CLIENT,
        "visibility": "list",
        "supported_in_api": True,
        "model_messages": {"instructions_template": "You are a coding assistant. Follow the workspace instructions."},
        "shell_type": "unified_exec",
        "input_modalities": ["text"],
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "default_reasoning_level": None,
        "supported_reasoning_levels": [],
        "supports_reasoning_summary_parameter": False,
        "support_verbosity": False,
        "experimental_supported_tools": [],
        "node_repl_disabled": True,
        "service_tiers": [],
        "additional_speed_tiers": [],
        "default_service_tier": None,
    }


def _router_model(name: str) -> dict:
    # Foundry 独自の転送先。none や関数の最上位の anyOf を受け付けないモデルがある。
    model = _generic_model(name)
    model.update(
        tool_mode="code_mode_only",
        input_modalities=["text", "image"],
        default_reasoning_level="medium",
        supported_reasoning_levels=[
            {"effort": "low", "description": "Lighter reasoning"},
            {"effort": "medium", "description": "Balanced reasoning"},
            {"effort": "high", "description": "Deeper reasoning"},
            {"effort": "xhigh", "description": "Extra high reasoning"},
            {"effort": "max", "description": "Maximum reasoning"},
            {"effort": "ultra", "description": "Maximum reasoning with automatic task delegation"},
        ],
    )
    return model


def _deployment_model(item: dict) -> dict | None:
    name = item["name"]
    base = item["model"].casefold()
    if base == "model-router":
        return _router_model(name)
    profile = _PROFILES.get(base)
    if profile is None:
        return _generic_model(name)
    if profile["visibility"] != "list" or not profile["supported_in_api"]:
        return None

    # 同じ基底モデルの別配備に変更を持ち越さない。経路・料金・移行先は Gateway が決める。
    model = deepcopy(profile)
    model.update(default_service_tier=None, upgrade=None, availability_nux=None)
    if _version(model["minimal_client_version"]) < _version(_MIN_CLIENT):
        model["minimal_client_version"] = _MIN_CLIENT
    if (_supports_fast(item, base) and "fast" in profile["additional_speed_tiers"]
            and any(tier["id"] == "priority" for tier in profile["service_tiers"])):
        model["service_tiers"] = [{
            "id": "priority", "name": "Fast", "description": "Foundry priority processing. May cost more."
        }]
        model["additional_speed_tiers"] = ["fast"]
    else:
        model["service_tiers"] = []
        model["additional_speed_tiers"] = []
    return model


def models_response(client_version: str) -> dict:
    """配備側で確認した順序を保ち、対象クライアント向けの ModelsResponse を返す。"""
    version = _version(client_version)
    # 公式カタログの値は引き継がず、配備側が確認した経路だけを案内する。
    prefer_websockets = os.environ.get("RESPONSES_WEBSOCKET_ENABLED") == "true"
    models = []
    for item in _deployments():
        model = _deployment_model(item)
        if model is None or version < _version(model["minimal_client_version"]):
            continue
        name = item["name"]
        model.update(slug=name, priority=len(models) + 1, prefer_websockets=prefer_websockets)
        if name != item["model"]:
            model["display_name"] = name
        if "contextWindow" in item:
            for key in ("context_window", "max_context_window"):
                model[key] = min(model.get(key) or item["contextWindow"], item["contextWindow"])
        models.append(model)
    return {"models": models}
