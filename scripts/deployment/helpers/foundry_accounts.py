"""Names and placement keys for the managed Azure AI accounts."""

LANGUAGE_ACCOUNT_KEY = "foundryLanguage"
FOUNDRY_ACCOUNT_SUFFIXES = {
    LANGUAGE_ACCOUNT_KEY: "-language",
    "foundryAudio": "-audio",
    "foundryCreative": "-creative",
    "foundryWorkflow": "-workflow",
}
FOUNDRY_ACCOUNT_KEYS = tuple(FOUNDRY_ACCOUNT_SUFFIXES)
FOUNDRY_DEPLOYMENT_LIMIT = 32
DOCUMENT_ACCOUNT_KEY = "documentIntelligence"
AI_ACCOUNT_SUFFIXES = {**FOUNDRY_ACCOUNT_SUFFIXES, DOCUMENT_ACCOUNT_KEY: "-document"}
AI_ACCOUNT_KEYS = tuple(AI_ACCOUNT_SUFFIXES)


def model_account(model: dict) -> str:
    return model.get("foundry", LANGUAGE_ACCOUNT_KEY)


def ai_account_name(stem: str, key: str) -> str:
    return f"aif-{stem}{AI_ACCOUNT_SUFFIXES[key]}"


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
