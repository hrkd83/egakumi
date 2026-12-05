"""Scope temporary Capture deployment access to the platform audit account."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from .log_privacy import resource_ids
from .paths import private_parent
from .private_permissions import check_private_permissions


API_VERSION = "?api-version=2022-04-01"
RECEIPT_FILE = "capture-deployment-role.json"
DESCRIPTION = "Event Hubs Capture temporary deployment access "
CONTAINER_WRITE = "Microsoft.Storage/storageAccounts/blobServices/containers/write"
BLOB_WRITE = "Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write"
RECOVERY_AGE = timedelta(hours=1)
GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
PRINCIPAL_TYPES = ("User", "ServicePrincipal")


class CaptureAccessError(ValueError):
    """A bounded Capture role operation could not be verified."""


def _same(left, right):
    return isinstance(left, str) and left.casefold() == right.casefold()


def _guid(value):
    return isinstance(value, str) and GUID.fullmatch(value) and value != "00000000-0000-0000-0000-000000000000"


def _role_definition(config):
    storage = resource_ids(config)["storage"]
    identifier = uuid5(NAMESPACE_URL, storage.casefold() + "/egakumi-capture-deployment-writer")
    return f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Authorization/roleDefinitions/{identifier}"


def _role_properties(config):
    group = resource_ids(config)["storage"].split("/providers/", 1)[0]
    return {
        "roleName": "egakumi Event Hubs Capture writer " + _role_definition(config).rsplit("/", 1)[-1],
        "type": "CustomRole",
        "description": "Write permissions required to configure Event Hubs Capture.",
        "assignableScopes": [group],
        "permissions": [{"actions": [CONTAINER_WRITE], "dataActions": [BLOB_WRITE],
                         "notActions": [], "notDataActions": []}],
    }


def _group_role_id(role_definition, group):
    return group + role_definition[role_definition.index("/providers/"):]


def _matches_role(value, role_definition, scope):
    group = scope.split("/providers/", 1)[0]
    return any(_same(value, expected) for expected in (role_definition, _group_role_id(role_definition, group)))


def _ensure_role_definition(config, transport):
    identifier = _role_definition(config)
    expected = _role_properties(config)
    path = _group_role_id(identifier, expected["assignableScopes"][0]) + API_VERSION
    response = transport.request("GET", path)
    if response["statusCode"] == 404:
        result = transport.request("PUT", path, body={"properties": expected})
        if result["statusCode"] not in (200, 201):
            raise CaptureAccessError("The Capture write-only role definition could not be created")
        response = transport.request("GET", path)
    _verify_role_definition(identifier, expected, response)


def _verify_role_definition(identifier, expected, response):
    role = response.get("body") or {}
    observed = role.get("properties") or {}
    scopes = observed.get("assignableScopes")
    if (response["statusCode"] != 200 or not _matches_role(role.get("id"), identifier, expected["assignableScopes"][0])
            or str(observed.get("type") or observed.get("roleType")).casefold() != "customrole"
            or observed.get("roleName") != expected["roleName"]
            or not isinstance(scopes, list) or len(scopes) != 1
            or not _same(scopes[0], expected["assignableScopes"][0])
            or observed.get("permissions") != expected["permissions"]):
        raise CaptureAccessError("The Capture role definition does not match the required write permissions")


def remove_role_definition(config, transport):
    """Remove only the unused role definition for this environment during teardown."""
    identifier = _role_definition(config)
    expected = _role_properties(config)
    path = _group_role_id(identifier, expected["assignableScopes"][0]) + API_VERSION
    response = transport.request("GET", path)
    if response["statusCode"] == 404:
        return
    _verify_role_definition(identifier, expected, response)
    result = transport.request("DELETE", path)
    if result["statusCode"] not in (200, 204, 404) or transport.request("GET", path)["statusCode"] != 404:
        raise CaptureAccessError("Capture write-only role definition remains. Check for assignments before continuing teardown")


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
    if (not isinstance(properties, dict) or not _same(body.get("id"), _assignment_id(scope, receipt))
            or not _same(body.get("name"), receipt["name"]) or not _same(properties.get("scope"), scope)
            or not _matches_role(properties.get("roleDefinitionId"), scoped_role, scope)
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


def recover_stale_assignments(config, transport, *, now=None, sleep=time.sleep):
    """Find and remove expired operation markers from Azure, independently of local state."""
    scope = resource_ids(config)["storage"]
    storage = transport.request("GET", scope + "?api-version=2023-05-01")
    if storage["statusCode"] == 404:
        return 0
    resource = storage.get("body") or {}
    tags = resource.get("tags") or {}
    if (storage["statusCode"] != 200 or not _same(resource.get("id"), scope)
            or tags.get("azd-product") != config["productName"] or tags.get("azd-env-name") != config["environmentName"]):
        raise CaptureAccessError("The Azure Capture storage account ownership could not be verified")
    assignment_collection = scope + "/providers/Microsoft.Authorization/roleAssignments"
    path = assignment_collection + API_VERSION + "&%24filter=atScope%28%29"
    found = []
    for _ in range(20):
        page = transport.request("GET", path)
        body = page.get("body") or {}
        if page["statusCode"] != 200 or not isinstance(body.get("value"), list):
            raise CaptureAccessError("Azure Capture assignment listing could not be read")
        found.extend(body["value"])
        link = body.get("nextLink")
        if not link:
            break
        parsed = urlsplit(link)
        if (parsed.scheme != "https" or parsed.netloc != "management.azure.com" or parsed.fragment
                or not _same(parsed.path, assignment_collection)):
            raise CaptureAccessError("Azure Capture assignment continuation differs from the audit account")
        path = parsed.path + "?" + parsed.query
    else:
        raise CaptureAccessError("Azure Capture assignment listing exceeded its limit")

    current = now or datetime.now(timezone.utc)
    stale = []
    for item in found:
        props = item.get("properties", {}) if isinstance(item, dict) else {}
        if not (_same(props.get("scope"), scope)
                and _matches_role(props.get("roleDefinitionId"), _role_definition(config), scope)):
            continue
        name = item.get("name")
        if not _guid(name) or props.get("description") != DESCRIPTION + name:
            continue
        receipt = {"name": name, "roleDefinitionId": _role_definition(config),
                   "principalId": props.get("principalId"), "principalType": props.get("principalType")}
        if not _guid(receipt["principalId"]) or receipt["principalType"] not in PRINCIPAL_TYPES:
            raise CaptureAccessError("An Azure Capture assignment has an unexpected principal")
        _verify_assignment(scope, receipt, item)
        try:
            created = datetime.fromisoformat(props.get("createdOn", ""))
            expired = current - created >= RECOVERY_AGE
        except (TypeError, ValueError):
            raise CaptureAccessError("The age of an Azure Capture assignment could not be verified") from None
        if not expired:
            raise CaptureAccessError("A recent Capture grant is still present. Confirm the other operation or try recovery after one hour")
        stale.append(receipt)

    removed = 0
    for receipt in stale:
        if not _read_assignment(scope, receipt, transport):
            continue
        identifier = _assignment_id(scope, receipt)
        transport.request("DELETE", identifier + API_VERSION)
        if not _assignment_observed(scope, receipt, transport, expected=False, sleep=sleep):
            raise CaptureAccessError("A stale Azure Capture grant could not be confirmed absent")
        removed += 1
    return removed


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

    _ensure_role_definition(config, transport)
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
