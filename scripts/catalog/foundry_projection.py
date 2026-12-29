"""Project the API source onto the confirmed Foundry deployment inventory."""
from __future__ import annotations

import copy

from catalog.model_capabilities import codex_catalog_models
from deployment.helpers.foundry_accounts import FOUNDRY_ACCOUNT_KEYS, model_account

MODEL_MAPS = ("maxOutputTokensByModel", "outputTokenLimitKinds")


def _select_websocket_models(api: dict, available: set[str]) -> list[str] | None:
    websocket = api.get("websocket", {})
    if "allowedModels" in websocket:
        models = [name for name in websocket["allowedModels"] if name in available]
        websocket["allowedModels"] = models
        if models and websocket["defaultModel"] not in models:
            websocket["defaultModel"] = models[0]
        return models
    if "session" in websocket:
        session = websocket["session"]
        session["models"] = [name for name in session["models"] if name in available]
        return session["models"]
    # Fixed provider query arguments, including Voice Live model names, do
    # not identify customer-managed Foundry deployments.
    return None


def _restrict_constraint(constraint: dict, models: list[str]) -> None:
    for field in MODEL_MAPS:
        if field in constraint:
            constraint[field] = {name: value for name, value in constraint[field].items() if name in models}
    if "maxOutputTokensByModel" in constraint:
        values = constraint["maxOutputTokensByModel"].values()
        constraint["maxOutputTokens"] = max((value for value in values if value is not None), default=None)


def _call_route(account: str, constraint: dict) -> tuple:
    return account, constraint["publicCallPath"], constraint["sessionTtlSeconds"]


def _project_operations(api: dict, models_by_account: dict[str, set[str]]) -> bool:
    account = model_account(api)
    websocket_models = _select_websocket_models(api, models_by_account[account])
    if websocket_models == []:
        return False
    constraints = api["authorization"]["operationConstraints"]
    retained = set()
    for operation in api["operations"]:
        name = operation["name"]
        constraint = constraints[name]
        available = models_by_account[operation.get("backendOverride", {}).get("foundry", account)]
        models = websocket_models
        if "allowedModels" in constraint:
            models = [name for name in constraint["allowedModels"] if name in available]
            constraint["allowedModels"] = models
        elif "model" in constraint:
            model = constraint["model"]
            models = [model] if model in available else []
        if models == []:
            continue
        if models is not None:
            _restrict_constraint(constraint, models)
        retained.add(name)

    if "codex-models" in retained:
        responses = constraints.get("responses-create", {})
        if "responses-create" not in retained or not codex_catalog_models() <= set(responses.get("allowedModels", [])):
            retained.remove("codex-models")
    if not any(constraints[name]["kind"] == "realtimeCreate" for name in retained):
        retained = {name for name in retained if constraints[name]["kind"] != "realtimeHangup"}
    if not retained:
        return False
    api["operations"] = [operation for operation in api["operations"] if operation["name"] in retained]
    api["authorization"]["operationConstraints"] = {name: constraint for name, constraint in constraints.items() if name in retained}
    if "mcp" in api:
        names = [name for name in api["mcp"]["operationNames"] if name in retained]
        if names:
            api["mcp"]["operationNames"] = names
        else:
            del api["mcp"]
    return True


def project_foundry_apis(definitions: list[dict], deployments: list[dict]) -> list[dict]:
    """Keep available model operations, protocol pairs and independent service APIs."""
    models_by_account = {account: set() for account in FOUNDRY_ACCOUNT_KEYS}
    for deployment in deployments:
        models_by_account[model_account(deployment)].add(deployment["name"])
    result = [api for api in copy.deepcopy(definitions) if _project_operations(api, models_by_account)]
    call_routes = {
        _call_route(operation.get("backendOverride", {}).get("foundry", model_account(api)), constraint)
        for api in result for operation in api["operations"]
        if (constraint := api["authorization"]["operationConstraints"][operation["name"]])["kind"] == "realtimeCreate"
    }
    return [
        api for api in result
        if not (observer := api.get("websocket", {}).get("realtimeObserver"))
        or _call_route(model_account(api), observer) in call_routes
    ]


def apim_definitions(definitions: list[dict]) -> list[dict]:
    """配備先との照合後、Gateway の初回配備と再公開へ同じ実行設定を渡す。"""
    result = copy.deepcopy(definitions)
    for api in result:
        for item in api["authorization"]["operationConstraints"].values():
            for key in ("allowedModels", "maxOutputTokensByModel", "outputTokenLimitKinds",
                        "outputTokenParameter", "embeddingInputField"):
                item.pop(key, None)
            if item["kind"] != "realtimeCreate":
                item.pop("maxOutputTokens", None)
        socket = api.get("websocket", {})
        socket.pop("allowedModels", None)
        if "session" in socket:
            socket["session"].pop("models", None)
    return result
