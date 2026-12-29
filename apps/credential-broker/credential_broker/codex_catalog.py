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


class CatalogUnavailable(RuntimeError):
    """配備時の候補を確認できない。要求のバージョン不正とは区別する。"""


def _version(value: str) -> tuple[int, ...]:
    """Codex はプレリリースの接尾辞を除いた版を送る。"""
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError("Invalid Codex client version")
    return tuple(int(part) for part in value.split("."))


# OpenAI Codex, Copyright 2025 OpenAI (Apache-2.0).
# rust-v0.178.0-alpha.5 の models-manager/models.json 由来の動作設定。
# 掲載元は配備時の一覧だけとし、基底モデルが一致した場合にのみ使う。
_ASTRA, = json.loads(Path(__file__).with_name("codex_models.json").read_text(encoding="utf-8"))["models"]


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
        if (not isinstance(item, dict) or not _REQUIRED <= item.keys() <= _REQUIRED | _LIMITS
                or not all(_text(item[key]) for key in _REQUIRED)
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
        "minimal_client_version": "0.177.0",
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
        "prefer_websockets": False,
        "service_tiers": [],
        "additional_speed_tiers": [],
        "default_service_tier": None,
    }


def models_response(client_version: str) -> dict:
    """配備側で確認した順序を保ち、対象クライアント向けの ModelsResponse を返す。"""
    version = _version(client_version)
    models = []
    for priority, item in enumerate(_deployments(), start=1):
        name = item["name"]
        model = deepcopy(_ASTRA) if item["model"] == _ASTRA["slug"] else _generic_model(name)
        if item["model"].casefold() == "model-router":
            # 転送先によっては none や個別の関数スキーマの最上位にある anyOf を受理しない。
            model.update(
                default_reasoning_level="medium",
                supported_reasoning_levels=[{"effort": "medium", "description": "Standard reasoning for Model Router."}],
                tool_mode="code_mode_only",
            )
        if version < _version(model["minimal_client_version"]):
            continue
        model.update(slug=name, priority=priority)
        if name != item["model"]:
            model["display_name"] = name
        if "contextWindow" in item:
            for key in ("context_window", "max_context_window"):
                model[key] = min(model.get(key, item["contextWindow"]), item["contextWindow"])
        models.append(model)
    return {"models": models}
