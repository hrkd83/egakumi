"""公開カタログの掲載候補と出力上限を、標準APIの操作ごとに展開する。"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

CAPABILITIES_FILE = Path(__file__).resolve().parents[2] / "apps/foundry/model-capabilities.json"
LIMIT_KINDS = {"documented", "dynamic", "unsupported", "unverified"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
MODEL_OPERATIONS = {"bodyModel", "statelessResponses", "textEmbeddings", "pathModel", "rerank"}


def _identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value)


def _validate_operation_models(catalog):
    """個別の能力表や次元表で表せない操作の掲載順を検査する。"""
    if not isinstance(catalog, dict):
        raise ValueError("Invalid operation model catalog")
    for api, operations in catalog.items():
        if not _identifier(api) or not isinstance(operations, dict) or not operations:
            raise ValueError("Invalid operation model API")
        for operation, models in operations.items():
            if (not _identifier(operation) or not isinstance(models, list) or not models
                    or not all(map(_identifier, models)) or len(models) != len(set(models))):
                raise ValueError("Invalid operation model list")


def load_model_capabilities(path=CAPABILITIES_FILE):
    """値と根拠の形式を検査し、未確認を架空の数値へ置き換えない。"""
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(value, dict) or set(value) - {"schemaVersion", "entries", "operationModels"}
            or value.get("schemaVersion") != 1 or not isinstance(value.get("entries"), list)):
        raise ValueError("Model capabilities have an invalid schema")
    _validate_operation_models(value.get("operationModels", {}))
    seen = set()
    for entry in value["entries"]:
        required = {"apiIds", "operationIds", "modelId", "maxOutputTokens", "limitKind", "sourceUrls", "checkedAt"}
        if not isinstance(entry, dict) or not required <= set(entry) or set(entry) - required - {"numericMaxOutputTokens", "supportsMaximumOutput"}:
            raise ValueError("Model capability entry has invalid fields")
        for field in ("apiIds", "operationIds"):
            values = entry[field]
            if not isinstance(values, list) or not values or not all(map(_identifier, values)) or len(values) != len(set(values)):
                raise ValueError("Model capability target is invalid")
        if not _identifier(entry["modelId"]) or entry["limitKind"] not in LIMIT_KINDS:
            raise ValueError("Model capability identity is invalid")
        maximum = entry["maxOutputTokens"]
        if entry["limitKind"] == "documented":
            if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum < 1:
                raise ValueError("Documented model capability requires a numeric limit")
        elif maximum is not None:
            raise ValueError("Variable or unsupported limits must not invent a numeric maximum")
        if "numericMaxOutputTokens" in entry and (isinstance(entry["numericMaxOutputTokens"], bool) or not isinstance(entry["numericMaxOutputTokens"], int) or maximum is None or not 1 <= entry["numericMaxOutputTokens"] <= maximum):
            raise ValueError("Numeric API limit must fit the model maximum")
        if "supportsMaximumOutput" in entry and not isinstance(entry["supportsMaximumOutput"], bool):
            raise ValueError("Maximum-output support must be explicit")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry["checkedAt"] or "") or not isinstance(entry["sourceUrls"], list) or not entry["sourceUrls"]:
            raise ValueError("Model capability requires its source and verification date")
        for source in entry["sourceUrls"]:
            if not isinstance(source, str):
                raise ValueError("Model capability source is invalid")
            url = urlsplit(source)
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError("Model capability source must use HTTPS")
        for api in entry["apiIds"]:
            for operation in entry["operationIds"]:
                if operation in value.get("operationModels", {}).get(api, {}):
                    raise ValueError("Operation models already have capability entries")
                key = (api, operation, entry["modelId"])
                if key in seen:
                    raise ValueError("Model capabilities must not duplicate a target")
                seen.add(key)
    return value


def codex_catalog_models() -> set[str]:
    """Brokerが配布する候補を配備検査にだけ使い、APIMには転記しない。"""
    path = CAPABILITIES_FILE.parents[1] / "credential-broker/credential_broker/codex_models.json"
    models = json.loads(path.read_text(encoding="utf-8"))["models"]
    names = [item["slug"] for item in models]
    if not names or not all(map(_identifier, names)) or len(set(names)) != len(names):
        raise ValueError("Invalid Codex catalog model identifiers")
    return set(names)


def apply_model_capabilities(definitions, capabilities=None, bindings=None, *, include_limits=True):
    """配備確認用の候補を展開する。モデル別の表示用上限はPortalにだけ渡す。"""
    capabilities = capabilities if capabilities is not None else load_model_capabilities()
    bindings = bindings or {}
    index = {}
    for entry in capabilities["entries"]:
        for api in entry["apiIds"]:
            for operation in entry["operationIds"]:
                index.setdefault((api, operation), {})[entry["modelId"]] = entry
    result = copy.deepcopy(definitions)
    for api in result:
        catalog = capabilities.get("operationModels", {}).get(api["name"], {})
        websocket = api.get("websocket", {})
        for operation, constraint in api.get("authorization", {}).get("operationConstraints", {}).items():
            entries = index.get((api["name"], operation), {})
            if "allowedModels" not in constraint and constraint.get("kind") in MODEL_OPERATIONS:
                models = list(entries) or list(catalog.get(operation, []))
                if not models:
                    raise ValueError("Missing operation model catalog")
                constraint["allowedModels"] = models
            if "defaultModel" in websocket and "allowedModels" not in websocket:
                if websocket["defaultModel"] not in entries:
                    raise ValueError("Default WebSocket model has no verified capability entry")
                websocket["allowedModels"] = list(entries)
            if not entries or (not include_limits and constraint["kind"] != "realtimeCreate"):
                continue
            models = (
                constraint.get("allowedModels")
                or ([constraint["model"]] if constraint.get("model") else None)
                or websocket.get("allowedModels")
                or websocket.get("session", {}).get("models")
                or [websocket.get("queryParameters", {}).get("model")]
            )
            resolved = [
                bindings.get(model[2:-2], model)
                if isinstance(model, str) and model.startswith("__") and model.endswith("__") else model
                for model in models
            ]
            if not resolved or any(model not in entries for model in resolved):
                raise ValueError("A published model has no verified capability entry")
            limits = {model: entries[model]["maxOutputTokens"] for model in resolved}
            if include_limits:
                constraint["maxOutputTokensByModel"] = limits
                constraint["outputTokenLimitKinds"] = {model: entries[model]["limitKind"] for model in resolved}
            numbers = [number for number in limits.values() if number is not None]
            constraint["maxOutputTokens"] = max(numbers) if numbers else None
    return result
