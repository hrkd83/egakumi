"""Run PII verification in a disposable, owner-tagged Azure resource group."""

import os
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json
import re
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.paths import LocalPaths, private_parent
from deployment.helpers.private_permissions import check_private_permissions
from deployment.lifecycle import ArmTransport, protected_json, run
from operations.common import lock_environment


REPO = Path(__file__).resolve().parents[2]
INFRA = Path(__file__).parent / "pii/environment.bicep"
GROUP_API = "2021-04-01"
APIM_API = "2024-05-01"
DEPLOYMENT = "pii-mask-verification"
PURPOSE_TAG = "pii-masking-validation"
PROVIDERS = ("Microsoft.ApiManagement", "Microsoft.CognitiveServices", "Microsoft.Authorization")


class VerificationError(RuntimeError):
    pass


def arm_ok(arm, method, path, *, action, body=None, headers=None, accepted=(200, 201, 202, 204), evidence=None):
    result = arm.request(method, path, body, headers=headers)
    if result["statusCode"] not in accepted:
        if evidence:
            protected_json(evidence / "failure.json", {"action": action, "response": result})
        raise VerificationError(f"{action}: HTTP {result['statusCode']}")
    return result


def load_state(path):
    check_private_permissions(path)
    state = json.loads(path.read_text(encoding="utf-8"))
    for key in ("subscriptionId", "tenantId"):
        if str(uuid.UUID(state[key])) != state[key].lower():
            raise VerificationError("Invalid protected verification state")
    if not re.fullmatch(r"[a-f0-9]{16}", state["nonce"]):
        raise VerificationError("Invalid protected resource group ownership token")
    return state


def group_id(state):
    return f"/subscriptions/{state['subscriptionId']}/resourceGroups/rg-egakumi-pii-{state['nonce']}"


def ownership_tags(state):
    return {"application": "egakumi", "purpose": PURPOSE_TAG, "verificationRun": state["nonce"]}


def group_url(state):
    return group_id(state) + f"?api-version={GROUP_API}"


def deployment_url(state):
    return group_id(state) + f"/providers/Microsoft.Resources/deployments/{DEPLOYMENT}?api-version=2022-09-01"


def require_owned_group(arm, state, evidence):
    result = arm_ok(arm, "GET", group_url(state), action="Read verification resource group", evidence=evidence)
    resource = result.get("body") or {}
    if (resource.get("id", "").casefold() != group_id(state).casefold()
            or resource.get("tags") != ownership_tags(state)
            or resource.get("location", "").casefold() != state["location"].casefold()):
        raise VerificationError("The verification group identity or ownership did not match")


def prepare(location, path, evidence):
    if path.exists():
        raise VerificationError("Verification environment already has state; use status or cleanup")
    if not re.fullmatch(r"[a-z0-9]+", location):
        raise VerificationError("Select a canonical Azure region name")
    template = run(["az", "bicep", "build", "--file", str(INFRA), "--stdout", "--no-restore"], timeout=90)
    account = run(["az", "account", "show", "--only-show-errors", "-o", "json"], timeout=90)
    if (account.get("state") != "Enabled" or account.get("environmentName") != "AzureCloud"
            or re.search(r"(?:^|[^a-z])(?:prod(?:uction)?|live)(?:[^a-z]|$)|本番", account.get("name", ""), re.I)):
        raise VerificationError("Select an enabled Azure public cloud subscription for isolated testing")
    state = {"subscriptionId": str(uuid.UUID(account["id"])), "tenantId": str(uuid.UUID(account["tenantId"])),
             "nonce": uuid.uuid4().hex[:16], "location": location}
    arm = ArmTransport(state)
    for provider in PROVIDERS:
        response = arm_ok(arm, "GET", f"/subscriptions/{state['subscriptionId']}/providers/{provider}?api-version={GROUP_API}",
                          action="Read provider registration", evidence=evidence)
        if response.get("body", {}).get("registrationState") != "Registered":
            raise VerificationError(f"Azure resource provider is not registered: {provider}")
    arm_ok(arm, "GET", group_url(state), action="Check verification group before creation", accepted=(404,), evidence=evidence)
    protected_json(path, state)
    arm_ok(arm, "PUT", group_url(state), action="Create verification resource group", evidence=evidence,
           body={"location": location, "tags": ownership_tags(state)})
    require_owned_group(arm, state, evidence)
    print("Dedicated verification resource group created.", flush=True)
    arm_ok(arm, "PUT", deployment_url(state), action="Start isolated deployment", evidence=evidence,
           body={"properties": {"mode": "Incremental", "template": template,
                                "parameters": {"resourcePrefix": {"value": "egakumi-pii"}}}})
    print("APIM and Azure Language deployment submitted.", flush=True)


def status(arm, state, path, evidence):
    require_owned_group(arm, state, evidence)
    response = arm_ok(arm, "GET", deployment_url(state), action="Read isolated deployment", evidence=evidence)
    properties = response.get("body", {}).get("properties", {})
    phase = properties.get("provisioningState")
    if phase in ("Failed", "Canceled"):
        protected_json(evidence / "deployment-failure.json", response)
        raise VerificationError(f"Isolated deployment {phase.lower()}")
    if phase == "Succeeded":
        outputs = properties.get("outputs", {})
        names = {key: outputs[key]["value"] for key in ("apimName", "languageName")}
        if any(not re.fullmatch(r"egakumi-pii-(?:apim|lang)-[a-z0-9]{13}", name) for name in names.values()):
            raise VerificationError("Verification deployment returned unexpected resource names")
        protected_json(path, {**state, **names})
    print("Deployment state: " + (phase if phase in {"Accepted", "Running", "Succeeded", "Creating", "Updating"} else "pending"), flush=True)
    return phase == "Succeeded"


def cleanup(arm, state, evidence):
    current = arm_ok(arm, "GET", group_url(state), action="Check verification group before deletion",
                     accepted=(200, 404), evidence=evidence)
    if current["statusCode"] == 200:
        require_owned_group(arm, state, evidence)
        inventory = arm_ok(arm, "GET", group_id(state) + f"/resources?api-version={GROUP_API}",
                           action="Read verification group inventory", evidence=evidence).get("body") or {}
        known = {"microsoft.apimanagement/service": "apim", "microsoft.cognitiveservices/accounts": "lang"}
        if inventory.get("nextLink") or not isinstance(inventory.get("value"), list):
            raise VerificationError("Verification group inventory is incomplete")
        for resource in inventory["value"]:
            kind = known.get(resource.get("type", "").casefold())
            expected = f"egakumi-pii-{kind}-[a-z0-9]{{13}}"
            tags = resource.get("tags") or {}
            if (not kind or not re.fullmatch(expected, resource.get("name", ""))
                    or tags.get("application") != "egakumi" or tags.get("purpose") != PURPOSE_TAG):
                raise VerificationError("Verification group contains an unexpected resource")
        protected_json(evidence / "cleanup-inventory.json", inventory)
        arm_ok(arm, "DELETE", group_url(state), action="Delete the owned verification group", evidence=evidence)
        print("Dedicated verification resource group deletion submitted.", flush=True)
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        current = arm_ok(arm, "GET", group_url(state), action="Verify resource group deletion",
                         accepted=(200, 404), evidence=evidence)
        if current["statusCode"] == 404:
            record = {"resourceGroupId": group_id(state), "status": 404, "softDeletedResources": {}}
            prefix = f"/subscriptions/{state['subscriptionId']}/providers/"
            location = state["location"]
            group_name = group_id(state).rsplit("/", 1)[-1]
            checks = {
                "apimName": f"Microsoft.ApiManagement/locations/{location}/deletedservices/{{name}}?api-version={APIM_API}",
                "languageName": (f"Microsoft.CognitiveServices/locations/{location}/resourceGroups/{group_name}"
                                 "/deletedAccounts/{name}?api-version=2025-06-01"),
            }
            for key, template in checks.items():
                name = state.get(key, "")
                if re.fullmatch(r"egakumi-pii-(?:apim|lang)-[a-z0-9]{13}", name):
                    try:
                        observed = arm.request("GET", prefix + template.format(name=name))
                    except Exception as exc:
                        record["softDeletedResources"][key] = {"error": type(exc).__name__}
                    else:
                        record["softDeletedResources"][key] = {"status": observed["statusCode"]}
            protected_json(evidence / "cleanup-result.json", record)
            print("Dedicated verification resource group is absent.", flush=True)
            return
        time.sleep(12)
    raise VerificationError("Timed out waiting for resource group deletion")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "status", "test", "cleanup"))
    parser.add_argument("--environment", required=True, help="Dedicated protected local environment name")
    parser.add_argument("--region", default="japaneast")
    options = parser.parse_args()
    local = LocalPaths(REPO, options.environment)
    path = private_parent(local.state / "pii-verification.json", REPO)
    evidence = private_parent(local.root / "evidence/pii-verification/.boundary", REPO).parent
    with lock_environment(local):
        if options.phase == "prepare":
            prepare(options.region, path, evidence)
            return
        state = load_state(path)
        arm = ArmTransport(state)
        if options.phase == "status":
            status(arm, state, path, evidence)
        elif options.phase == "cleanup":
            cleanup(arm, state, evidence)
        else:
            from validation.pii.exercise import verify
            require_owned_group(arm, state, evidence)
            verify(arm, state, evidence)


if __name__ == "__main__":
    # Give test support modules the same lifecycle types as the CLI entry point.
    sys.modules["validation.pii_verification"] = sys.modules[__name__]
    try:
        main()
    except VerificationError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as exc:
        print(f"Verification stopped ({type(exc).__name__}); consult protected evidence.", file=sys.stderr)
        raise SystemExit(1) from None
