"""Scope temporary Capture deployment access to the platform audit account."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
import time
from uuid import uuid4

from .log_privacy import resource_ids
from .paths import private_parent
from .private_permissions import check_private_permissions


ROLE_ID = "b7e6dc6d-f1e8-4753-8033-0f276bb0955b"
API_VERSION = "?api-version=2022-04-01"
RECEIPT_FILE = "capture-deployment-role.json"
DESCRIPTION = "Event Hubs Capture temporary deployment access "
GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
PRINCIPAL_TYPES = ("User", "ServicePrincipal")


class CaptureAccessError(ValueError):
    """A bounded Capture role operation could not be verified."""


def _same(left, right):
    return isinstance(left, str) and left.casefold() == right.casefold()


def _guid(value):
    return isinstance(value, str) and GUID.fullmatch(value) and value != "00000000-0000-0000-0000-000000000000"


def _role_definition(config):
    return f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Authorization/roleDefinitions/{ROLE_ID}"


def _receipt_path(config, workspace):
    if workspace.environment != config["environmentName"]:
        raise CaptureAccessError("Temporary Capture role receipt is outside the selected environment")
    return private_parent(workspace.checked(workspace.state / RECEIPT_FILE), workspace.repository)


def _read_receipt(config, scope, path):
    if not path.exists():
        return None
    check_private_permissions(path)
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CaptureAccessError("Temporary Capture role receipt could not be read") from None
    if (not isinstance(receipt, dict) or type(receipt.get("version")) is not int or receipt["version"] != 1
            or receipt.get("phase") not in ("pending", "complete")
            or receipt["phase"] == "pending" and not _guid(receipt.get("name"))
            or not _guid(receipt.get("principalId"))
            or receipt.get("principalType") not in PRINCIPAL_TYPES
            or not _same(receipt.get("scope"), scope)
            or not _same(receipt.get("roleDefinitionId"), _role_definition(config))):
        raise CaptureAccessError("Temporary Capture role receipt does not match the selected Storage account")
    return receipt


def _assignment_id(scope, receipt):
    return f"{scope}/providers/Microsoft.Authorization/roleAssignments/{receipt['name']}"


def _assignment_properties(receipt):
    return {
        "principalId": receipt["principalId"],
        "principalType": receipt["principalType"],
        "roleDefinitionId": receipt["roleDefinitionId"],
        "description": DESCRIPTION + receipt["name"],
    }


def _verify_assignment(scope, receipt, body):
    properties = body.get("properties") if isinstance(body, dict) else None
    expected = _assignment_properties(receipt)
    scoped_role = expected["roleDefinitionId"]
    builtin_role = f"/providers/Microsoft.Authorization/roleDefinitions/{ROLE_ID}"
    if (not isinstance(properties, dict) or not _same(body.get("id"), _assignment_id(scope, receipt))
            or not _same(body.get("name"), receipt["name"]) or not _same(properties.get("scope"), scope)
            or not any(_same(properties.get("roleDefinitionId"), role) for role in (scoped_role, builtin_role))
            or not _same(properties.get("principalId"), expected["principalId"])
            or properties.get("principalType") != expected["principalType"]
            or properties.get("description") != expected["description"] or properties.get("condition")):
        raise CaptureAccessError("The observed Capture role assignment differs from the protected receipt")


def _read_assignment(scope, receipt, transport):
    response = transport.request("GET", _assignment_id(scope, receipt) + API_VERSION)
    if response["statusCode"] == 404:
        return False
    if response["statusCode"] != 200:
        raise CaptureAccessError("Temporary Capture role assignment could not be read")
    _verify_assignment(scope, receipt, response.get("body"))
    return True


def _assignment_observed(scope, receipt, transport, *, expected, sleep):
    for attempt in range(7):
        if _read_assignment(scope, receipt, transport) is expected:
            return True
        if attempt < 6:
            sleep(5)
    return False


def _recover(scope, receipt, path, transport, *, save_json, may_be_pending, keep_if_absent, sleep):
    try:
        if may_be_pending:
            present = _assignment_observed(scope, receipt, transport, expected=True, sleep=sleep)
        else:
            present = _read_assignment(scope, receipt, transport)
        if present:
            receipt["grant"] = "temporary"
            receipt["cleanup"] = "unconfirmed"
            try:
                response = transport.request("DELETE", _assignment_id(scope, receipt) + API_VERSION)
                receipt["deleteStatus"] = response["statusCode"]
            except (OSError, RuntimeError):
                # The server may have deleted it even if its response was lost.
                receipt["deleteStatus"] = None
            if not _assignment_observed(scope, receipt, transport, expected=False, sleep=sleep):
                if receipt["deleteStatus"] not in {200, 202, 204, 404}:
                    raise CaptureAccessError("Temporary Capture role removal was rejected or could not be confirmed")
                raise CaptureAccessError("Temporary Capture role still exists after the removal request")
            receipt["cleanup"] = "removed"
            print("Capture: removed the temporary deployment role on the platform audit Storage account.", flush=True)
        elif keep_if_absent:
            raise CaptureAccessError("Capture role creation could not be confirmed. Check the protected receipt on the next run")
        else:
            receipt["cleanup"] = "absent"
        receipt.update(phase="complete", absenceStatus=404)
        return present
    finally:
        save_json(path, receipt)


def recover_capture_access(config, transport, *, workspace, save_json, sleep=time.sleep):
    """Check a previous interrupted operation under the deployment environment lock."""
    scope = resource_ids(config)["storage"]
    path = _receipt_path(config, workspace)
    receipt = _read_receipt(config, scope, path)
    if receipt is None or receipt["phase"] == "complete":
        return False
    if not _recover(scope, receipt, path, transport, save_json=save_json,
                    may_be_pending=True, keep_if_absent=False, sleep=sleep):
        print("Capture: the previously recorded temporary assignment is absent.", flush=True)
    return True


def _effective(check_access):
    access = check_access()
    if type(access) is not bool:
        raise CaptureAccessError("Capture deployment permissions could not be confirmed")
    return access


def _wait_for_access(check_access, sleep):
    for attempt in range(61):
        if _effective(check_access):
            return
        if attempt < 60:
            sleep(10)
    raise CaptureAccessError("Capture deployment permissions have not propagated")


@contextmanager
def temporary_capture_access(config, storage, transport, *, principal_id, principal_type,
                             workspace, save_json, check_access, sleep=time.sleep):
    """Yield verified access for a Capture operation under the existing environment lock."""
    scope = resource_ids(config)["storage"]
    if not _same(storage.get("collectPlatform", {}).get("id"), scope):
        raise CaptureAccessError("Capture storage differs from the selected platform audit Storage account")
    if not _guid(principal_id) or principal_type not in PRINCIPAL_TYPES:
        raise CaptureAccessError("The Capture deployment principal was not confirmed")
    path = _receipt_path(config, workspace)
    recover_capture_access(config, transport, workspace=workspace, save_json=save_json, sleep=sleep)
    receipt = {"version": 1, "scope": scope, "principalId": principal_id,
               "principalType": principal_type, "roleDefinitionId": _role_definition(config)}
    if _effective(check_access):
        receipt.update(phase="complete", grant="preexisting", cleanup="not-required")
        save_json(path, receipt)
        print("Capture: using the deployment principal's existing permissions.", flush=True)
        yield {"grant": "preexisting", "cleanup": "not-required"}
        return

    receipt.update(phase="pending", name=str(uuid4()), grant="unconfirmed", cleanup="unconfirmed")
    if _read_assignment(scope, receipt, transport):
        raise CaptureAccessError("The temporary Capture role assignment ID already exists")
    save_json(path, receipt)
    outcome = {"grant": "temporary", "cleanup": "pending"}
    creation = "unknown"
    try:
        response = transport.request("PUT", _assignment_id(scope, receipt) + API_VERSION,
                                     body={"properties": _assignment_properties(receipt)})
        status = response["statusCode"]
        receipt["putStatus"] = status
        if status in {200, 201}:
            creation = "created"
            _verify_assignment(scope, receipt, response.get("body"))
            if not _assignment_observed(scope, receipt, transport, expected=True, sleep=sleep):
                raise CaptureAccessError("The newly created Capture role assignment could not be read back")
            creation = "observed"
            receipt["grant"] = "temporary"
            save_json(path, receipt)
            print("Capture: assigned the temporary deployment role on the platform audit Storage account.", flush=True)
        elif status == 409 and (response.get("body") or {}).get("error", {}).get("code") == "RoleAssignmentExists":
            # A concurrent administrator may have assigned this role while we were checking access.
            creation = "rejected"
            outcome = {"grant": "preexisting", "cleanup": "not-required"}
        else:
            if 400 <= status < 500 and status not in {408, 429}:
                creation = "rejected"
            raise CaptureAccessError("Temporary Capture role creation could not be confirmed")
        _wait_for_access(check_access, sleep)
        if creation == "rejected":
            receipt["grant"] = "preexisting"
            print("Capture: using the deployment principal's existing permissions.", flush=True)
        yield outcome
    finally:
        if creation == "rejected":
            receipt.update(phase="complete", cleanup="not-required")
            save_json(path, receipt)
        else:
            removed = _recover(scope, receipt, path, transport, save_json=save_json,
                               may_be_pending=creation != "observed", keep_if_absent=creation != "observed", sleep=sleep)
            outcome["cleanup"] = "removed" if removed else "absent"
