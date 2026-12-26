"""Provision the audit Event Hub, bounding the deployer's Blob access to this operation."""
from __future__ import annotations

import json
from pathlib import Path
import re
import time
import uuid

from . import credential_image
from .capture_access import recover_capture_access, temporary_capture_access
from .log_privacy import resource_ids
from .payload_audit import has_capture_deployment_access, retention_is_released
from .paths import REPOSITORY
from .tags import managed_resource_tags

ARM_API = "2022-09-01"
EVENT_HUB_API = "2024-01-01"
ROLE_API = "2022-04-01"
STORAGE_API = "2023-05-01"
BLOB_CONTRIBUTOR = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
EVENT_HUB_SENDER = "2b629674-e913-4c01-ae53-ef4638d8f975"
ARCHIVE_FORMAT = "{Namespace}/{EventHub}/{Year}/{Month}/{Day}/{Hour}/{Minute}/{Second}/{PartitionId}"


def _is_id(value, expected):
    return isinstance(value, str) and value.casefold() == expected.casefold()


def _object_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Audit Capture could not identify the Azure principal") from None


def _read(transport, identifier, api, *, missing=False):
    allowed = (200, 404) if missing else (200,)
    resource = credential_image.checked(transport, "GET", f"{identifier}?api-version={api}",
                                        allowed=allowed, label="Read audit Capture resource")
    if resource and not _is_id(resource.get("id"), identifier):
        raise ValueError("Audit Capture resource identity differs from the configured environment")
    return resource


def _deployment(transport, group, prefix, template, parameters, *, sleep, monotonic):
    identifier = f"{group}/providers/Microsoft.Resources/deployments/{prefix}-{uuid.uuid4().hex[:12]}"
    path = f"{identifier}?api-version={ARM_API}"
    credential_image.checked(transport, "PUT", path, {
        "properties": {"mode": "Incremental", "template": template,
                       "parameters": {key: {"value": value} for key, value in parameters.items()}},
    }, allowed=(200, 201, 202), label="Start audit Capture deployment")
    deadline = monotonic() + 600
    while monotonic() < deadline:
        result = _read(transport, identifier, ARM_API, missing=True)
        properties = result.get("properties", {})
        state = properties.get("provisioningState")
        if state == "Succeeded":
            return {key: value["value"] for key, value in properties.get("outputs", {}).items()}
        if state in ("Failed", "Canceled"):
            credential_image.checked_response(
                {"statusCode": 400, "body": {"error": properties.get("error")}},
                label="Audit Capture deployment",
            )
        sleep(min(5, max(0, deadline - monotonic())))
    raise ValueError("Audit Capture deployment is pending")


def _deployer(config, group, transport, *, sleep, monotonic):
    """Read ARM's caller identity without accessing a token payload or querying Graph."""
    from ..lifecycle import run

    account = run(["az", "account", "show", "--subscription", config["subscriptionId"], "-o", "json"])
    principal_type = {"user": "User", "serviceprincipal": "ServicePrincipal",
                      "managedidentity": "ServicePrincipal"}.get(str(account.get("user", {}).get("type")).casefold())
    if (principal_type is None or not _is_id(account.get("id"), config["subscriptionId"])
            or not _is_id(account.get("tenantId"), config["tenantId"])):
        raise ValueError("Azure CLI account does not match the audit Capture deployment context")
    template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "resources": [],
        "outputs": {
            "principalId": {"type": "string", "value": "[deployer().objectId]"},
            "tenantId": {"type": "string", "value": "[deployer().tenantId]"},
        },
    }
    result = _deployment(transport, group, "payload-audit-deployer", template, {},
                         sleep=sleep, monotonic=monotonic)
    if not _is_id(result.get("tenantId"), config["tenantId"]):
        raise ValueError("The ARM caller belongs to a different tenant")
    return _object_id(result.get("principalId")), principal_type


def _capture_matches(resource, storage, identity, capacity):
    properties = resource.get("properties", {})
    retention = properties.get("retentionDescription") or {}
    capture = properties.get("captureDescription") or {}
    destination = capture.get("destination") or {}
    binding = destination.get("identity") or {}
    target = destination.get("properties") or {}
    return (
        properties.get("status") == "Active" and properties.get("partitionCount") == capacity["partitions"]
        and retention.get("cleanupPolicy") == "Delete"
        and retention.get("retentionTimeInHours") == capacity["retentionDays"] * 24
        and capture.get("enabled") is True and capture.get("encoding") == "Avro"
        and capture.get("intervalInSeconds") == 300 and capture.get("sizeLimitInBytes") == 104857600
        and capture.get("skipEmptyArchives") is True
        and destination.get("name") == "EventHubArchive.AzureBlockBlob"
        and binding.get("type") == "UserAssigned"
        and _is_id(binding.get("userAssignedIdentity"), identity)
        and _is_id(target.get("storageAccountResourceId"), storage)
        and target.get("blobContainer") == "gateway-audit-payload"
        and target.get("archiveNameFormat") == ARCHIVE_FORMAT
    )


def _role_matches(resource, scope, principal, role):
    properties = resource.get("properties", {})
    builtin_role = role[role.index("/providers/"):]
    return (
        _is_id(properties.get("scope"), scope)
        and _is_id(properties.get("principalId"), principal)
        and any(_is_id(properties.get("roleDefinitionId"), expected) for expected in (role, builtin_role))
        and not properties.get("condition")
    )


def protect_capture_archive(storage, archive, transport):
    """Create and verify retention after Capture is configured and before granting send access."""
    from ..lifecycle import lock_and_verify_policies

    if storage["immutabilityMode"] == "Disabled":
        return
    policy_id = archive + "/immutabilityPolicies/default"
    if (not _is_id(storage.get("captureImmutabilityPolicyId"), policy_id)
            or not any(_is_id(path, policy_id) for path in storage["immutabilityPolicyIds"])):
        raise ValueError("Audit Capture retention policy scope differs from the configured archive")
    policy = _read(transport, policy_id, STORAGE_API, missing=True)
    properties = policy.get("properties", {})
    if not policy or retention_is_released(properties):
        credential_image.checked(transport, "PUT", f"{policy_id}?api-version={STORAGE_API}", {
            "properties": {"immutabilityPeriodSinceCreationInDays": storage["retentionInDays"],
                           "allowProtectedAppendWrites": True},
        }, allowed=(200, 201), label="Set audit Capture archive retention")
    lock_and_verify_policies({**storage, "immutabilityPolicyIds": [policy_id]}, transport)


def ensure_capture(config, outputs, transport, save_json, workspace, *, repository=REPOSITORY,
                   sleep=time.sleep, monotonic=time.monotonic):
    """Reconcile the Event Hub and verify its sender grant before starting audit workloads."""
    from ..lifecycle import run

    recover_capture_access(config, transport, workspace=workspace, save_json=save_json, sleep=sleep)
    bootstrap = outputs["payloadAuditBootstrap"]
    storage_outputs = outputs["auditStorage"]
    subscription = f"/subscriptions/{config['subscriptionId']}"
    group = f"{subscription}/resourceGroups/{config['resourceGroupNames']['monitor']}"
    roles = f"{subscription}/providers/Microsoft.Authorization/roleDefinitions/"
    prefix = group + "/providers/"
    stem = config["resourceStem"]
    storage = resource_ids(config)["storage"]
    archive = storage + "/blobServices/default/containers/gateway-audit-payload"
    namespace = prefix + f"Microsoft.EventHub/namespaces/evhns-{stem}-audit"
    identity = (f"{subscription}/resourceGroups/{config['resourceGroupNames']['id']}"
                f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-{stem}-audit-capture")
    event_hub = namespace + "/eventhubs/payload-audit"
    required = {"eventHubId": event_hub, "eventHubNamespaceId": namespace,
                "captureIdentityId": identity, "archiveContainerId": archive}
    expected_storage_name = storage.rsplit("/", 1)[-1]
    if (any(not _is_id(bootstrap.get(key), value) for key, value in required.items())
            or not _is_id(storage_outputs["collectPlatform"].get("id"), storage)
            or bootstrap.get("captureStorageAccountName") != expected_storage_name):
        raise ValueError("Audit Capture outputs differ from the configured environment")
    capacity_path = Path(repository) / "infra/config/capacity/event-hubs.json"
    profiles = json.loads(capacity_path.read_text(encoding="utf-8"))["profiles"]
    capacity = profiles[config.get("capacityProfile", "dev")]["auditEventHubs"]
    if bootstrap.get("eventHubCapacity") != capacity:
        raise ValueError("Audit Event Hubs capacity differs from the selected profile")

    read_namespace = _read(transport, namespace, EVENT_HUB_API)
    tags = read_namespace.get("tags", {})
    assigned = read_namespace.get("identity", {}).get("userAssignedIdentities", {})
    if (tags.get("azd-product") != config["productName"] or tags.get("azd-env-name") != config["environmentName"]
            or not any(_is_id(identifier, identity) for identifier in assigned)):
        raise ValueError("The audit Event Hubs namespace or Capture identity has different ownership")

    capture_principal = _object_id(bootstrap.get("capturePrincipalId"))
    capture_resource = _read(transport, identity, "2023-01-31")
    identity_tags = capture_resource.get("tags") or {}
    if any(identity_tags.get(key) != value for key, value in managed_resource_tags(config, "id").items()):
        raise ValueError("The Capture managed identity ownership differs from the configured environment")
    if not _is_id(capture_resource.get("properties", {}).get("principalId"), capture_principal):
        raise ValueError("The Capture managed identity principal differs from the core deployment output")
    capture_role = bootstrap.get("captureWriteRoleAssignmentId", "")
    sender_role = bootstrap.get("relaySenderRoleAssignmentId", "")
    for scope, identifier in ((archive, capture_role), (event_hub, sender_role)):
        if not isinstance(identifier, str) or not re.fullmatch(
                re.escape(scope) + r"/providers/Microsoft\.Authorization/roleAssignments/"
                r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",
                identifier, flags=re.IGNORECASE):
            raise ValueError("Audit Capture role assignment scope differs from the configured resource")
    if not _role_matches(_read(transport, capture_role, ROLE_API), archive, capture_principal,
                         roles + BLOB_CONTRIBUTOR):
        raise ValueError("The audit Capture identity lacks its expected archive role")

    def deploy():
        observed = _deployment(transport, group, "payload-audit-capture", template, settings,
                               sleep=sleep, monotonic=monotonic)
        if (not _is_id(observed.get("eventHubId"), event_hub)
                or not _capture_matches(_read(transport, event_hub, EVENT_HUB_API), storage, identity, capacity)):
            raise ValueError("Deployed Event Hubs Capture could not be verified")

    result = {"eventHubId": event_hub, "captureIdentityId": identity, "grant": "not-required", "cleanup": "not-required"}
    if not _capture_matches(_read(transport, event_hub, EVENT_HUB_API, missing=True), storage, identity, capacity):
        template = run(["az", "bicep", "build", "--file",
                        str(Path(repository) / "infra/modules/audit/event-hub-capture.bicep"), "--stdout"])
        settings = {"stem": stem, "storageAccountName": expected_storage_name,
                    "captureIdentityId": identity, "capacity": capacity}

        def check_access():
            return has_capture_deployment_access(config, storage_outputs, transport)

        if check_access():
            deploy()
            result["grant"] = "preexisting"
        else:
            principal, principal_type = _deployer(config, group, transport, sleep=sleep, monotonic=monotonic)
            with temporary_capture_access(config, storage_outputs, transport, principal_id=principal,
                                          principal_type=principal_type, workspace=workspace, save_json=save_json,
                                          check_access=check_access, sleep=sleep) as access:
                deploy()
            result.update(access)
    else:
        print("本文監査: 既存の Event Hubs Capture の設定を確認しました。", flush=True)

    protect_capture_archive(storage_outputs, archive, transport)
    sender_principal = _object_id(bootstrap["plan"]["relay"].get("principalId"))
    sender = _read(transport, sender_role, ROLE_API, missing=True)
    if not sender:
        credential_image.checked(transport, "PUT", f"{sender_role}?api-version={ROLE_API}", {"properties": {
            "roleDefinitionId": roles + EVENT_HUB_SENDER,
            "principalId": sender_principal, "principalType": "ServicePrincipal",
        }}, label="Grant audit relay Event Hubs Sender")
        sender = _read(transport, sender_role, ROLE_API)
    if not _role_matches(sender, event_hub, sender_principal, roles + EVENT_HUB_SENDER):
        raise ValueError("The audit relay sender role differs from the configured resources")
    save_json(workspace.state / "payload-audit-capture.json", result)
    print("本文監査: Event Hubs Capture と監査中継の送信権限を確認しました。", flush=True)
