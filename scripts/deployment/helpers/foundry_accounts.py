"""Names and placement keys for the managed Azure AI accounts."""

import re

LANGUAGE_ACCOUNT_KEY = "foundryLanguage"
FOUNDRY_ACCOUNT_SUFFIXES = {
    LANGUAGE_ACCOUNT_KEY: "-language",
    "foundryAudio": "-audio",
    "foundryCreative": "-creative",
    "foundryWorkflow": "-workflow",
}
FOUNDRY_ACCOUNT_KEYS = tuple(FOUNDRY_ACCOUNT_SUFFIXES)
FOUNDRY_DEPLOYMENT_LIMIT = 32
MAX_MODEL_CAPACITY = 2_147_483_647
FOUNDRY_INITIAL_SKU = "GlobalStandard"
# 既存の配備記録と明示的な運用で扱う SKU。標準初期配備には FOUNDRY_INITIAL_SKU を使う。
FOUNDRY_STANDARD_SKUS = ("DataZoneStandard", FOUNDRY_INITIAL_SKU, "Standard")
FOUNDRY_SKIP_REASONS = (
    "model-not-listed", "no-ga-version", "configured-sku-not-listed", "configured-version-not-listed", "ga-unverified",
    "quota-unverified", "insufficient-quota", "deployment-capacity-unverified",
    "insufficient-deployment-capacity", "deployment-limit-reached",
)
DOCUMENT_ACCOUNT_KEY = "documentIntelligence"
# The Private Endpoint suffixes are independent of the account name prefixes.
AI_ACCOUNT_SUFFIXES = {**FOUNDRY_ACCOUNT_SUFFIXES, DOCUMENT_ACCOUNT_KEY: "-document"}
AI_ACCOUNT_KEYS = tuple(AI_ACCOUNT_SUFFIXES)


def model_account(model: dict) -> str:
    return model.get("foundry", LANGUAGE_ACCOUNT_KEY)


def ai_account_location(config: dict, key: str) -> str:
    if key == DOCUMENT_ACCOUNT_KEY:
        return config["documentIntelligenceLocation"]
    return config["foundryLocations"][key]


def foundry_account_locations(config: dict) -> dict[str, str]:
    return {key: config["foundryLocations"][key] for key in FOUNDRY_ACCOUNT_KEYS}


def concrete_model_version(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.casefold() != "latest"


def published_foundry_models(config: dict, state: dict) -> list[dict]:
    """Validate the resolved deployment inventory before using it to publish a catalog."""
    candidates = config.get("services", {}).get("modelDeployments", [])
    unresolved = any("skuName" not in model for model in candidates)
    if "foundryModels" not in state and not unresolved:
        # Standalone internal configuration can already supply concrete model definitions.
        return candidates
    models = state.get("foundryModels")
    skipped = state.get("skippedFoundryModels", [])
    if not isinstance(models, list) or not isinstance(skipped, list):
        raise ValueError("The resolved Foundry deployment inventory is missing or malformed")
    remaining = {model["name"]: model for model in candidates}
    fields = ("modelName", "modelFormat", "versionUpgradeOption")
    for model in models:
        name = model.get("name") if isinstance(model, dict) else None
        candidate = remaining.pop(name, None) if isinstance(name, str) else None
        if (candidate is None or model_account(model) != model_account(candidate)
                or set(model) - (candidate.keys() | {"modelVersion", "skuName", "quotaUsageName"})
                or any(model.get(key) != candidate.get(key) for key in fields)
                or not concrete_model_version(model.get("modelVersion"))
                or ("modelVersion" in candidate and model["modelVersion"] != candidate["modelVersion"])
                or model.get("skuName") not in FOUNDRY_STANDARD_SKUS
                or ("skuName" in candidate and model["skuName"] != candidate["skuName"])
                or type(model.get("capacity")) is not int or not 1 <= model["capacity"] <= MAX_MODEL_CAPACITY
                or ("quotaUsageName" in model and (
                    not isinstance(model["quotaUsageName"], str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", model["quotaUsageName"])))):
            raise ValueError("A resolved Foundry deployment does not match the configured model catalog")
    for item in skipped:
        if (not isinstance(item, dict) or set(item) != {"name", "reason"}
                or not isinstance(item["name"], str) or item["name"] not in remaining
                or item["reason"] not in FOUNDRY_SKIP_REASONS):
            raise ValueError("A skipped Foundry deployment does not match the configured model catalog")
        remaining.pop(item["name"])
    if remaining:
        raise ValueError("The Foundry deployment inventory does not account for every configured model")
    return models


def ai_account_name(stem: str, key: str) -> str:
    if key == DOCUMENT_ACCOUNT_KEY:
        return f"di-{stem}"
    return f"aif-{stem}{FOUNDRY_ACCOUNT_SUFFIXES[key]}"


def ai_account_names(stem: str) -> dict[str, str]:
    return {key: ai_account_name(stem, key) for key in AI_ACCOUNT_KEYS}


def foundry_account_names(stem: str) -> dict[str, str]:
    return {key: ai_account_name(stem, key) for key in FOUNDRY_ACCOUNT_KEYS}


def ai_account_ids(config: dict) -> dict[str, str]:
    stem = config.get("resourceStem") or f"{config['environmentName']}-{config['productName']}"
    group = config.get("resourceGroupNames", {}).get("svc", f"rg-{stem}-svc")
    prefix = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{group}/providers/Microsoft.CognitiveServices/accounts/"
    return {key: prefix + name for key, name in ai_account_names(stem).items()}


def foundry_account_ids(config: dict) -> dict[str, str]:
    return {key: value for key, value in ai_account_ids(config).items() if key in FOUNDRY_ACCOUNT_SUFFIXES}


def foundry_service_endpoint(name: str) -> str:
    return f"https://{name}.services.ai.azure.com"


def ai_account_endpoint(key: str, name: str) -> str:
    if key == DOCUMENT_ACCOUNT_KEY:
        return f"https://{name}.cognitiveservices.azure.com"
    return foundry_service_endpoint(name)
