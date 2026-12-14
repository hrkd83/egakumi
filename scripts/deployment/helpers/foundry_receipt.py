"""Load a protected Foundry deployment receipt and verify its publication inventory."""
from __future__ import annotations

import json

from deployment.arm_response import same_azure_location
from .foundry_accounts import foundry_account_ids, published_foundry_models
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


def publication_inventory(config: dict, foundation_state: dict, receipt: dict | None) -> dict:
    """Select the verified model inventory associated with the same Foundry accounts."""
    if receipt is None:
        return foundation_state
    if not isinstance(foundation_state, dict) or not isinstance(receipt, dict):
        raise ValueError("The Foundry deployment inventory is malformed")
    if receipt.get("status") != "deployed":
        raise ValueError("The Foundry deployment receipt does not confirm completed deployment")

    profile = config.get("capacityProfile")
    region = config["foundryLocation"]
    for record in (foundation_state, receipt):
        if (any(not _same_identifier(record.get(field), config[field])
                for field in ("subscriptionId", "tenantId", "resourceStem"))
                or "capacityProfile" not in record or record["capacityProfile"] != profile):
            raise ValueError("The Foundry deployment inventory differs from the selected environment")
    if not same_azure_location(receipt.get("foundryLocation"), region):
        raise ValueError("The Foundry deployment receipt differs from the selected region")

    accounts = foundry_account_ids(config)
    recorded = receipt.get("serviceResourceIds")
    foundations = foundation_state.get("serviceResourceIds")
    regions = foundation_state.get("serviceLocations")
    if (not isinstance(recorded, dict) or set(recorded) != set(accounts)
            or not isinstance(foundations, dict) or not isinstance(regions, dict)
            or any(not _same_identifier(recorded[key], expected)
                   or not _same_identifier(foundations.get(key), expected)
                   or not same_azure_location(regions.get(key), region)
                   for key, expected in accounts.items())):
        raise ValueError("The Foundry deployment receipt does not match the selected foundation accounts")

    inventory = {key: receipt.get(key) for key in ("foundryModels", "skippedFoundryModels")}
    published_foundry_models(config, inventory)
    return inventory
