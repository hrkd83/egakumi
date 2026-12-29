"""Verify a live Foundry inventory or a protected receipt selected for publication."""
from __future__ import annotations

import json

from deployment.arm_response import same_azure_location
from .cleanup import AI_ACCOUNT_API, CleanupError, owned_model_deployments
from .foundry_accounts import foundry_account_ids, foundry_account_locations, model_account, published_foundry_models
from .paths import LocalPaths
from .private_permissions import check_private_permissions


def read_foundry_receipt(workspace: LocalPaths) -> dict | None:
    """Read the selected runtime receipt. Only an absent file permits legacy fallback."""
    try:
        path = workspace.checked(workspace.state / "foundry-deployment.json")
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        for directory in (workspace.root.parent, workspace.root, path.parent):
            check_private_permissions(directory, directory=True)
        check_private_permissions(path)
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("The protected Foundry deployment receipt could not be read") from None
    if not isinstance(receipt, dict):
        raise ValueError("The protected Foundry deployment receipt is malformed")
    return receipt


def _same_identifier(value: object, expected: str) -> bool:
    return isinstance(value, str) and value.casefold() == expected.casefold()


def _verify_scope(config: dict, foundation_state: dict, receipt: dict) -> None:
    if not isinstance(foundation_state, dict) or not isinstance(receipt, dict):
        raise ValueError("The Foundry deployment inventory is malformed")
    if receipt.get("status") != "deployed":
        raise ValueError("The Foundry deployment receipt does not confirm completed deployment")

    profile = config.get("capacityProfile")
    for record in (foundation_state, receipt):
        if (any(not _same_identifier(record.get(field), config[field])
                for field in ("subscriptionId", "tenantId", "resourceStem"))
                or "capacityProfile" not in record or record["capacityProfile"] != profile):
            raise ValueError("The Foundry deployment inventory differs from the selected environment")
    accounts = foundry_account_ids(config)
    expected_regions = foundry_account_locations(config)
    # 旧記録を読むときだけ、当時の単一リージョンをアカウント別の値へ展開する。
    recorded_regions = receipt.get("foundryLocations", dict.fromkeys(accounts, receipt.get("foundryLocation")))
    recorded = receipt.get("serviceResourceIds")
    foundations = foundation_state.get("serviceResourceIds")
    regions = foundation_state.get("serviceLocations")
    if (not isinstance(recorded, dict) or set(recorded) != set(accounts)
            or not isinstance(recorded_regions, dict) or set(recorded_regions) != set(accounts)
            or not isinstance(foundations, dict) or not isinstance(regions, dict)
            or any(not _same_identifier(recorded[key], expected)
                   or not _same_identifier(foundations.get(key), expected)
                   or not same_azure_location(recorded_regions[key], expected_regions[key])
                   or not same_azure_location(regions.get(key), expected_regions[key])
                   for key, expected in accounts.items())):
        raise ValueError("The Foundry deployment receipt does not match the selected foundation accounts")


def verify_foundry_account(config: dict, parent: dict, account_id: str, location: str) -> None:
    """Verify ownership and readiness before reading or changing child deployments."""
    tags, sku, properties = parent.get("tags"), parent.get("sku"), parent.get("properties")
    if (not _same_identifier(parent.get("id"), account_id)
            or not _same_identifier(parent.get("type"), "Microsoft.CognitiveServices/accounts")
            or not same_azure_location(parent.get("location"), location)
            or parent.get("kind") != "AIServices" or not isinstance(sku, dict) or sku.get("name") != "S0"
            or not isinstance(properties, dict) or properties.get("provisioningState") != "Succeeded"
            or not isinstance(tags, dict) or tags.get("azd-product") != config["productName"]
            or tags.get("azd-env-name") != config["environmentName"]):
        raise ValueError("Unable to verify Foundry account ownership, location or readiness")


def missing_foundry_inventory(config: dict, foundation_state: dict, receipt: dict | None) -> bool:
    """Only absent inventories can trigger an online lookup from a local plan."""
    if not isinstance(foundation_state, dict):
        raise ValueError("The selected foundation record is malformed")
    if receipt is not None or "foundryModels" in foundation_state:
        return False
    if "skippedFoundryModels" in foundation_state:
        raise ValueError("The selected foundation has an incomplete Foundry inventory")
    return any("skuName" not in model for model in config.get("services", {}).get("modelDeployments", []))


def current_foundry_receipt(config: dict, foundation_state: dict, transport) -> dict | None:
    """Resolve automatic candidates from the selected accounts without changing any saved receipt."""
    candidates = config.get("services", {}).get("modelDeployments", [])
    if not any("skuName" not in model for model in candidates):
        return None
    accounts = foundry_account_ids(config)
    locations = foundry_account_locations(config)
    receipt = {
        "status": "deployed",
        **{key: config.get(key) for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile")},
        "serviceResourceIds": accounts, "foundryLocations": locations,
        "foundryModels": [], "skippedFoundryModels": [],
    }
    _verify_scope(config, foundation_state, receipt)
    deployments = {}
    for key, account_id in accounts.items():
        response = transport.request("GET", account_id + "?api-version=" + AI_ACCOUNT_API)
        if (not isinstance(response, dict) or response.get("statusCode") != 200
                or not isinstance(response.get("body"), dict)):
            raise ValueError("Unable to read the selected Foundry account")
        verify_foundry_account(config, response["body"], account_id, locations[key])
        try:
            children = owned_model_deployments(transport, account_id)
        except CleanupError:
            raise ValueError("Unable to verify the selected Foundry deployment list") from None
        for child in children:
            deployments[key, child["name"].casefold()] = child

    for candidate in candidates:
        name = candidate["name"]
        child = deployments.get((model_account(candidate), name.casefold()))
        if child is None:
            receipt["skippedFoundryModels"].append({"name": name, "reason": "model-not-listed"})
            continue
        sku, properties = child.get("sku"), child.get("properties")
        if (not isinstance(sku, dict) or not isinstance(properties, dict)
                or properties.get("provisioningState") != "Succeeded"
                or not isinstance(properties.get("model"), dict)):
            raise ValueError("The selected Foundry deployment is incomplete or not ready")
        model = properties["model"]
        receipt["foundryModels"].append({
            **candidate, "modelName": model.get("name"), "modelFormat": model.get("format"),
            "modelVersion": model.get("version"), "versionUpgradeOption": properties.get("versionUpgradeOption"),
            "skuName": sku.get("name"), "capacity": sku.get("capacity"),
        })
    published_foundry_models(config, receipt)
    return receipt


def publication_inventory(config: dict, foundation_state: dict, receipt: dict | None) -> dict:
    """Select the verified model inventory associated with the same Foundry accounts."""
    if receipt is None:
        regions = foundation_state.get("serviceLocations")
        if not isinstance(regions, dict) or any(
                not same_azure_location(regions.get(key), expected)
                for key, expected in foundry_account_locations(config).items()):
            raise ValueError("The selected Foundry regions differ from the foundation record")
        return foundation_state
    _verify_scope(config, foundation_state, receipt)
    inventory = {key: receipt.get(key) for key in ("foundryModels", "skippedFoundryModels")}
    published_foundry_models(config, inventory)
    return inventory
