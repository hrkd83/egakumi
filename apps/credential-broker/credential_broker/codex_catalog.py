"""Codex 用の表示候補。モデルの実行権限は推論要求ごとに判定する。"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re


_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")


def _version(value: str) -> tuple[int, ...]:
    """Codex はプレリリースの接尾辞を除いた版を送る。"""
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError("Invalid Codex client version")
    return tuple(int(part) for part in value.split("."))


# OpenAI Codex, Copyright 2025 OpenAI (Apache-2.0).
# rust-v0.178.0-alpha.5 の models-manager/models.json から Astra 1 件を抽出。
# この経路では速度の追加選択と WebSocket の優先指定を無効にした。
_CATALOG = json.loads(Path(__file__).with_name("codex_models.json").read_text(encoding="utf-8"))


def models_response(client_version: str) -> dict:
    """利用中のクライアント版に適合する ModelsResponse を返す。"""
    version = _version(client_version)
    return {"models": [
        deepcopy(model) for model in _CATALOG["models"]
        if version >= _version(model["minimal_client_version"])
    ]}
