#!/usr/bin/env python3
"""Plan or apply the Foundry model catalog after the foundation is ready."""
from __future__ import annotations

import os
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
from dataclasses import replace
import json
from pathlib import Path
from subprocess import TimeoutExpired

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT / "scripts"))

from deployment.arm_response import DeploymentError, same_azure_location
from deployment.helpers import capacity
from deployment.helpers.cleanup import CleanupError, owned_model_deployments
from deployment.helpers.foundry_accounts import (FOUNDRY_DEPLOYMENT_LIMIT, ai_account_location, foundry_account_ids,
                                                 foundry_account_locations, model_account)
from deployment.helpers.foundry_quota import QuotaCandidate, plan_max_capacities
from deployment.helpers.foundry_receipt import publication_inventory, verify_foundry_account
from deployment.helpers.paths import LocalPaths, private_parent
from deployment.helpers.private_permissions import check_private_permissions
from deployment.lifecycle import azure_preflight, run
from operations import model
from operations.common import OperationContext, OperationError


def _read_accounts(context: OperationContext) -> tuple[dict[str, str], list[dict], dict[str, int]]:
    """Verify the four selected parents before trusting their child collections."""
    accounts = foundry_account_ids(context.config)
    deployments, remaining_slots = [], {}
    locations = context.state.get("serviceLocations", {})
    for key, expected in accounts.items():
        region = ai_account_location(context.config, key)
        recorded = context.service_id(key)
        if recorded.casefold() != expected.casefold() or not same_azure_location(locations.get(key), region):
            raise OperationError("The selected Foundry account differs from the foundation record")
        parent = context.verify_resource(recorded, model.API, expected_type="Microsoft.CognitiveServices/accounts")
        try:
            verify_foundry_account(context.config, parent, expected, region)
        except ValueError as error:
            raise OperationError(str(error)) from None
        children = owned_model_deployments(context.transport, recorded)
        deployments.extend(children)
        remaining_slots[key] = max(0, FOUNDRY_DEPLOYMENT_LIMIT - len(children))
    return accounts, deployments, remaining_slots


def _model_identity(row: dict) -> dict:
    return {"name": row["modelName"], "format": row["modelFormat"], "version": row["modelVersion"]}


def _verify_current(response: dict, row: dict, expected_capacity: int) -> None:
    """A missing resource is expected only for planned creates."""
    if response["statusCode"] == 404 and expected_capacity == 0:
        return
    body = response.get("body") or {}
    properties = body.get("properties", {})
    if (response["statusCode"] != 200 or expected_capacity <= 0
            or not model._contains(properties.get("model"), _model_identity(row))
            or properties.get("versionUpgradeOption") != row["versionUpgradeOption"]
            or properties.get("provisioningState") != "Succeeded"
            or body.get("sku", {}).get("name") != row["skuName"]
            or body.get("sku", {}).get("capacity") != expected_capacity):
        raise OperationError("A Foundry deployment changed or differs from the approved plan")


def _fresh_target(config: dict, row: dict, candidate: QuotaCandidate, run_json) -> tuple[int, str | None]:
    """Refresh one allocation within the originally planned budget."""
    location = ai_account_location(config, model_account(row))
    subscription = config["subscriptionId"]
    current = candidate.current_capacity

    def query(command):
        return capacity._entries(run_json([*command, "--subscription", subscription, "-o", "json"]))

    failures = (DeploymentError, OperationError, OSError, ValueError, TypeError, KeyError, AttributeError)
    try:
        usage = query(["az", "cognitiveservices", "usage", "list", "--location", location])
        quota = capacity._usage(usage, row["quotaUsageName"], 0)
    except failures:
        return current, "quota-unverified"
    if quota["remaining"] == 0:
        return current, "insufficient-quota"

    identity = _model_identity(row)
    try:
        available = query(capacity.foundry_capacity_query(
            subscription, (identity["format"], identity["name"], identity["version"])))
        headroom = capacity._deployment_capacity(available, row, location, 0)
    except failures:
        return current, "deployment-capacity-unverified"

    bounded = replace(candidate, quota_remaining=quota["remaining"],
                      physical_remaining=headroom["availableCapacity"],
                      sku_rules={**candidate.sku_rules, "maximum": row["capacity"]})
    decision = plan_max_capacities([bounded])
    target = decision.targets.get(row["name"], current)
    reason = decision.skipped.get(row["name"])
    if target == current and reason is None:
        reason = "no-additional-capacity"
    return target, reason


def _read_cli(arguments):
    try:
        return run(arguments, timeout=90)
    except TimeoutExpired:
        raise OperationError("Azure CLI did not return current Foundry metadata in time") from None


def _model_plan(config: dict, report: dict, remaining_slots: dict[str, int]):
    """Keep the verified current allocation separate from each candidate's additional budget."""
    observed = {row["deploymentName"]: row for row in report["models"] if row["status"] == "verified"}
    candidates = {}
    for row in report["resolvedModelDeployments"]:
        name, account = row["name"], model_account(row)
        region = ai_account_location(config, account)
        snapshot = observed[name]
        if "preserveReason" in snapshot:
            continue
        candidates[name] = QuotaCandidate(
            name=name, quota_pool=(config["subscriptionId"], region, row["quotaUsageName"]),
            quota_remaining=snapshot["quota"]["remaining"],
            physical_pool=(region, row["modelFormat"], row["modelName"],
                           row["modelVersion"], row["skuName"]),
            physical_remaining=snapshot["availability"]["availableCapacity"],
            sku_rules=snapshot["capacityRules"], current_capacity=int(snapshot["existingCapacity"]),
            account_pool=account, account_slots_remaining=remaining_slots[account],
        )
    decision = plan_max_capacities(candidates.values())
    skipped = {row["deploymentName"]: row["skipReason"] for row in report["models"] if row["status"] == "skipped"}
    skipped.update(decision.skipped)
    retained = {name: row["preserveReason"] for name, row in observed.items() if "preserveReason" in row}
    before = {name: int(row["existingCapacity"]) for name, row in observed.items()}
    models = [{**row, "capacity": decision.targets.get(row["name"], before[row["name"]])}
              for row in report["resolvedModelDeployments"] if row["name"] not in skipped]
    return models, candidates, before, skipped, retained


def _apply_targets(context: OperationContext, models: list[dict], candidates: dict, accounts: dict, before: dict,
                   skipped: dict, retained: dict, run_json) -> list[dict]:
    """Create admitted deployments first, then use a capacity-only PATCH for increases."""
    applied = {}
    for row in sorted(models, key=lambda row: (before[row["name"]] != 0, row["name"].casefold())):
        name = row["name"]
        current = before[name]
        if row["capacity"] == current:
            applied[name] = row
            continue
        target = accounts[model_account(row)] + "/deployments/" + name
        observed = model._read(context, target)
        _verify_current(observed, row, current)
        target_capacity, reason = _fresh_target(context.config, row, candidates[name], run_json)
        if target_capacity == current:
            if current == 0:
                skipped[name] = reason
            else:
                retained[name] = reason
                applied[name] = {**row, "capacity": current}
            continue

        if current == 0:
            desired = {"sku": {"name": row["skuName"], "capacity": target_capacity},
                       "properties": {"model": _model_identity(row), "versionUpgradeOption": row["versionUpgradeOption"]}}
            method, body, intent = "PUT", desired, "create"
        else:
            desired = model._writable(observed["body"])
            desired["sku"]["capacity"] = target_capacity
            method, body, intent = "PATCH", {"sku": desired["sku"]}, "increase-capacity"
        model.submit_model_change(context, target, intent, observed, desired, method, body,
                                  changed=True, execute=True)
        applied[name] = {**row, "capacity": target_capacity}
    return [applied[row["name"]] for row in models if row["name"] in applied]


def _dispositions(reasons: dict) -> list[dict]:
    return [{"name": name, "reason": reason} for name, reason in reasons.items()]


def _record_summary(context, status: str, models: list[dict], before: dict, skipped: dict, retained: dict) -> dict:
    changes = [{"name": row["name"], "fromCapacity": before[row["name"]], "toCapacity": row["capacity"]}
               for row in models if row["capacity"] != before[row["name"]]]
    result = {"status": status, "created": sum(item["fromCapacity"] == 0 for item in changes),
              "increased": sum(item["fromCapacity"] > 0 for item in changes),
              "unchanged": len(models) - len(changes), "skipped": len(skipped)}
    context.record("foundry", {**result, "changes": changes, "skippedModels": _dispositions(skipped),
                              "retainedModels": _dispositions(retained)})
    return result


def deploy(context: OperationContext, *, apply: bool = False, run_json=_read_cli) -> dict:
    """Compute all admissions before writes and save only successfully verified deployments."""
    config = context.config
    accounts, deployments, remaining_slots = _read_accounts(context)
    report = capacity.check_foundry_models(config, run_json, deployments)
    if report["status"] != "verified":
        context.record("foundry", {"status": "blocked", "issues": report["issues"]})
        raise OperationError("Foundry deployment identity or catalog could not be verified")
    try:
        models, candidates, before, skipped, retained = _model_plan(config, report, remaining_slots)
    except capacity.Unverified:
        context.record("foundry", {"status": "blocked", "issues": [{"code": "MODEL_SHARED_CAPACITY_UNVERIFIED"}]})
        raise

    receipt = {"status": "deployed",
               **{key: config.get(key) for key in ("subscriptionId", "tenantId", "resourceStem", "capacityProfile")},
               "foundryLocations": foundry_account_locations(config),
               "serviceResourceIds": accounts, "foundryModels": models, "skippedFoundryModels": _dispositions(skipped)}
    publication_inventory(config, context.state, receipt)
    result = _record_summary(context, "planned", models, before, skipped, retained)
    if not apply:
        return result

    # Check the output boundary before the first write without requiring a previous deployment result.
    workspace = context.workspace
    path = private_parent(workspace.checked(workspace.state / "foundry-deployment.json"), workspace.repository)
    if path.exists():
        check_private_permissions(path)
    models = _apply_targets(context, models, candidates, accounts, before, skipped, retained, run_json)
    for row in models:
        target = accounts[model_account(row)] + "/deployments/" + row["name"]
        _verify_current(model._read(context, target), row, row["capacity"])
    receipt.update(foundryModels=models, skippedFoundryModels=_dispositions(skipped))
    publication_inventory(config, context.state, receipt)
    context.save_private(path, receipt, overwrite=True)
    return _record_summary(context, "deployed", models, before, skipped, retained)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--params", type=Path)
    parser.add_argument("--runtime-root", type=Path, default=ROOT)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        workspace = LocalPaths(args.runtime_root, args.environment)
        params = workspace.checked(args.params or workspace.params)
        initial = OperationContext.for_deployment(params, runtime_root=workspace.repository)
        if initial.workspace != workspace:
            raise OperationError("The params must match the selected environment")
        os.environ["AZURE_LOGGING_ENABLE_LOG_FILE"] = "false"
        with initial.locked():
            context = OperationContext.for_deployment(params, runtime_root=workspace.repository)
            if context.workspace != workspace or context.config != initial.config:
                raise OperationError("The selected Foundry deployment changed before acquiring the lock")
            azure_preflight(context.config)
            result = deploy(context, apply=args.apply)
        print(json.dumps(result))
        return 0
    except (CleanupError, DeploymentError, OperationError, ValueError, OSError, KeyError, TypeError):
        print("Foundry deployment stopped. Check the protected operation records and Azure before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
