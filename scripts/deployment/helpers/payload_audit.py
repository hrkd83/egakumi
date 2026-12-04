"""初回公開前に、管理VM経由で監査中継と索引Jobを準備する。"""
from __future__ import annotations

from collections.abc import Mapping
from fnmatch import fnmatchcase
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from . import certificate_image, credential_image, image_build
from .paths import REPOSITORY
from .private_permissions import check_private_permissions

ARM_API = "2022-09-01"
MARKER = "CORE_PAYLOAD_AUDIT_IMAGE_RESULT="
IMAGE_NAMES = {"relay": "gateway-audit-relay", "processor": "gateway-audit-index"}


def retention_is_released(properties: Mapping) -> bool:
    """Recognize the Storage readback for a released immutability policy."""
    period = properties.get("immutabilityPeriodSinceCreationInDays")
    return properties.get("state") in ("Unlocked", "Deleted") and type(period) is int and period == 0


def has_capture_deployment_access(config, storage, transport):
    """CaptureのARM要求が照合する、配備者のStorageアカウント権限を先に読む。"""
    from .log_privacy import resource_ids

    expected = resource_ids(config)["storage"]
    if storage.get("collectPlatform", {}).get("id", "").casefold() != expected.casefold():
        raise ValueError("Audit Capture storage differs from the selected Azure resources")
    path = expected + "/providers/Microsoft.Authorization/permissions?api-version=2022-04-01"
    permissions = []
    for _ in range(20):
        page = credential_image.checked(transport, "GET", path, label="Read Capture deployment permissions")
        values = page.get("value")
        if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
            raise ValueError("Capture deployment permissions could not be verified")
        permissions.extend(values)
        link = page.get("nextLink")
        if not link:
            break
        parsed = urlsplit(link)
        if (parsed.scheme != "https" or parsed.netloc != "management.azure.com"
                or parsed.path.casefold() != path.split("?")[0].casefold() or parsed.fragment):
            raise ValueError("Capture permission continuation differs from the selected Storage account")
        path = parsed.path + "?" + parsed.query
    else:
        raise ValueError("Capture deployment permission listing exceeded its limit")

    def allows(operation, kind, excluded):
        return any(any(fnmatchcase(operation, selector.casefold()) for selector in (item.get(kind) or []))
                   and not any(fnmatchcase(operation, selector.casefold()) for selector in (item.get(excluded) or []))
                   for item in permissions)

    container = "microsoft.storage/storageaccounts/blobservices/containers"
    return (allows(container + "/write", "actions", "notActions")
            and allows(container + "/blobs/write", "dataActions", "notDataActions"))

def _sources(root, app):
    directory = Path(root).resolve() / "apps/gateway-audit" / app
    if app == "relay":
        names = ["Dockerfile", "GatewayAuditRelay.csproj",
                 *(path.name for path in sorted(directory.glob("*.cs")))]
    else:
        names = ["Dockerfile", "requirements.txt", "index_archive.py"]
    return [directory / name for name in names]


def _build_image(config, outputs, transport, save_json, workspace, repository, app):
    image_name = IMAGE_NAMES[app]
    state = {"outputs": outputs}

    def targets(selected, recorded):
        return image_build.build_targets(selected, recorded, output="payloadAuditBootstrap",
                                         command="build-" + image_name)

    def render(selected, target, data, source_hash, tag):
        if app == "relay":
            check = 'docker run --rm --network none --entrypoint dotnet "$image" --list-runtimes'
        else:
            check = ("docker run --rm --network none --entrypoint python \"$image\" -I -B -c "
                     "'import ast; import azure.storage.blob; import fastavro; ast.parse(open(\"/app/index_archive.py\").read())'")
        return image_build.render_private_build_script(
            repository, selected, target, data, source_hash, tag, repository=image_name, marker=MARKER,
            names=[path.name for path in sources], startup_check=check + ' >"$work/startup-check.log" 2>&1')

    def parse(view, source_hash):
        return image_build.parse_build_result(view, source_hash, marker=MARKER, label=image_name)

    target = targets(config, state)
    registry = credential_image.checked(
        transport, "GET", target["registryId"] + "?api-version=" + certificate_image.REGISTRY_API,
        label="Read private audit build registry")
    certificate_image.ensure_private_registry(registry)
    generation = image_build.registry_generation(registry, target)
    sources = _sources(repository, app)
    data, source_hash = image_build.source_bundle(sources)
    path = workspace.checked(workspace.state / (image_name + "-build.json"))
    if path.exists():
        check_private_permissions(path)
    prior = image_build.read_build_receipt(path)

    def record(value):
        save_json(path, value)

    if prior and prior.get("temporaryResourcesRemoved") is not True:
        prior = certificate_image._reconcile_build(config, target, prior, transport, record, parser=parse)
    digest = image_build.reusable_digest(prior, source_hash, target["commandId"], registry_generation=generation)
    if digest:
        return digest
    return credential_image.build_image(
        config, state, transport, data=data, source_hash=source_hash, prior_receipt=prior, record=record,
        registry_api=certificate_image.REGISTRY_API,
        pipeline=(targets, render, parse, certificate_image.ensure_private_registry, image_name))


def deploy_workloads(config, outputs, transport, save_json, workspace, *, repository=REPOSITORY,
                     sleep=time.sleep, monotonic=time.monotonic):
    from ..lifecycle import run

    bootstrap = outputs["payloadAuditBootstrap"]
    stem = config["resourceStem"]
    svc_group = config["resourceGroupNames"]["svc"]
    group_id = "/subscriptions/" + config["subscriptionId"] + "/resourceGroups/" + svc_group
    plan = bootstrap["plan"]
    app_name, job_name = "ca-" + stem + "-audit", "caj-" + stem + "-audit-index"
    environment_name = "cae-" + stem + "-audit"
    environment_id = group_id + "/providers/Microsoft.App/managedEnvironments/" + environment_name
    route_name = plan.get("backendRouteName")
    backend_host = plan.get("backendHost")
    if (bootstrap["resourceGroup"] != svc_group or plan["appName"] != app_name or plan["jobName"] != job_name
            or plan["environmentName"] != environment_name or plan["environmentId"].casefold() != environment_id.casefold()
            or plan["registryServer"] != "acr" + stem.replace("-", "") + ".azurecr.io"):
        raise ValueError("Audit workloads do not identify the configured Azure resources")
    if (not isinstance(route_name, str) or not re.fullmatch(r"[a-z][a-z0-9]{2,62}", route_name)
            or not isinstance(backend_host, str) or not 4 <= len(backend_host) <= 63
            or backend_host != f"{route_name}.{plan['defaultDomain']}"
            or backend_host != outputs["gatewayPlan"]["auditBackendHost"]):
        raise ValueError("Audit HTTP route does not match the configured App Gateway backend")
    expected = {"relayId": group_id + "/providers/Microsoft.App/containerApps/" + app_name,
                "indexJobId": group_id + "/providers/Microsoft.App/jobs/" + job_name,
                "backendRouteId": f"{environment_id}/httpRouteConfigs/{route_name}"}

    relay = _build_image(config, outputs, transport, save_json, workspace, repository, "relay")
    index = _build_image(config, outputs, transport, save_json, workspace, repository, "processor")
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in (relay, index)):
        raise ValueError("Audit workloads require immutable image digests")
    template = run(["az", "bicep", "build", "--file",
                    str(Path(repository) / "infra/modules/audit/workloads.bicep"), "--stdout"])
    settings = dict(plan=plan, relayDigest=relay, indexDigest=index)
    fingerprint = hashlib.sha256(json.dumps([template, settings], sort_keys=True).encode()).hexdigest()[:16]
    identifier = group_id + "/providers/Microsoft.Resources/deployments/payload-audit-" + fingerprint
    path = identifier + "?api-version=" + ARM_API
    result = credential_image.checked(transport, "GET", path, allowed=(200, 404), label="Read audit workload deployment")
    if result and str(result.get("id", "")).casefold() != identifier.casefold():
        raise ValueError("Audit deployment belongs to another resource group")
    if not result or result.get("properties", {}).get("provisioningState") in ("Failed", "Canceled"):
        credential_image.checked(transport, "PUT", path, {
            "properties": {"mode": "Incremental", "template": template,
                           "parameters": {key: {"value": value} for key, value in settings.items()}}},
            allowed=(200, 201, 202), label="Deploy audit workloads")
    deadline = monotonic() + 1500
    while monotonic() < deadline:
        result = credential_image.checked(transport, "GET", path, allowed=(200, 404), label="Read deployed audit workloads")
        if result and str(result.get("id", "")).casefold() != identifier.casefold():
            raise ValueError("Audit deployment belongs to another resource group")
        properties = result.get("properties", {})
        state = properties.get("provisioningState")
        if state == "Succeeded":
            deployed = properties.get("outputs", {})
            if any(str(deployed.get(key, {}).get("value", "")).casefold() != value.casefold()
                   for key, value in {**expected, "backendHost": backend_host}.items()):
                raise ValueError("Deployed audit workloads differ from the selected environment")
            return {**bootstrap, "relayDigest": relay, "indexDigest": index, **expected}
        if state in ("Failed", "Canceled"):
            raise ValueError("Audit workload deployment failed")
        sleep(min(5, max(0, deadline - monotonic())))
    raise ValueError("Audit workload deployment is pending")
