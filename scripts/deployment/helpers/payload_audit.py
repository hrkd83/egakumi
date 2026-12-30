"""初回公開前に、専用ワーカーで監査中継と索引Jobのイメージを準備する。"""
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
from .capture_access import BLOB_WRITE, CONTAINER_WRITE
from .paths import REPOSITORY
from .private_permissions import check_private_permissions
from .registry_naming import registry_name
from .tags import resource_tags

ARM_API = "2022-09-01"
MARKER = "CORE_PAYLOAD_AUDIT_IMAGE_RESULT="
IMAGE_NAMES = {"relay": "gateway-audit-relay", "processor": "gateway-audit-index"}


def index_job_name(stem: str) -> str:
    name = f"caj-{stem}-audit-index"
    return name if len(name) <= 31 else f"caj-{stem}-index"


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

    return (allows(CONTAINER_WRITE.casefold(), "actions", "notActions")
            and allows(BLOB_WRITE.casefold(), "dataActions", "notDataActions"))

def _sources(root, app):
    directory = Path(root).resolve() / "apps/gateway-audit" / app
    if app == "relay":
        names = ["Dockerfile", "GatewayAuditRelay.csproj",
                 *(path.name for path in sorted(directory.glob("*.cs")))]
    else:
        names = ["Dockerfile", "requirements.txt", "index_archive.py", "parallel_job.py",
                 "capture_request.py", "response_items.py", "request_history.py", "history_store.py"]
    return [directory / name for name in names]


def _build_image(config, outputs, transport, save_json, workspace, repository, app):
    image_name = IMAGE_NAMES[app]
    state = {"outputs": outputs}

    def targets(selected, recorded):
        return image_build.build_targets(selected, recorded, output="payloadAuditBootstrap",
                                         repository=image_name)

    def render(selected, target, data, source_hash, tag):
        if app == "relay":
            check = 'docker run --rm --network none --entrypoint dotnet "$image" --list-runtimes'
        else:
            check = ("docker run --rm --network none --entrypoint python \"$image\" -I -B -c "
                     "'import azure.storage.blob, fastavro, runpy; runpy.run_path(\"/app/parallel_job.py\")'")
        return image_build.render_private_build_script(
            repository, selected, target, data, source_hash, tag, repository=image_name, marker=MARKER,
            names=[path.name for path in sources], startup_check=check + ' >"$work/startup-check.log" 2>&1')

    def parse(view, source_hash):
        return image_build.parse_build_result(view, source_hash, marker=MARKER, label=image_name)

    sources = _sources(repository, app)
    data, source_hash = image_build.source_bundle(sources)
    path = workspace.checked(workspace.state / (image_name + "-build.json"))
    if path.exists():
        check_private_permissions(path)
    prior = image_build.read_build_receipt(path)

    def record(value):
        save_json(path, value)

    return credential_image.build_image(
        config, state, transport, data=data, source_hash=source_hash, prior_receipt=prior, record=record,
        registry_api=certificate_image.REGISTRY_API,
        pipeline=(targets, render, parse, certificate_image.ensure_private_registry, image_name, MARKER), repository=repository)


def deploy_workloads(config, outputs, transport, save_json, workspace, *, repository=REPOSITORY,
                     sleep=time.sleep, monotonic=time.monotonic):
    from ..lifecycle import run

    bootstrap = outputs["payloadAuditBootstrap"]
    stem = config["resourceStem"]
    svc_group = config["resourceGroupNames"]["svc"]
    index_group = config["resourceGroupNames"]["monitor"]
    group_prefix = "/subscriptions/" + config["subscriptionId"] + "/resourceGroups/"
    group_id, index_group_id = group_prefix + svc_group, group_prefix + index_group
    plan = bootstrap["plan"]
    app_name, job_name = "ca-" + stem + "-audit", index_job_name(stem)
    environment_name = "cae-" + stem + "-audit"
    environments = "/providers/Microsoft.App/managedEnvironments/"
    environment_id = group_id + environments + environment_name
    index_environment_name = environment_name + "-index"
    index_environment_id = index_group_id + environments + index_environment_name
    route_name = plan.get("backendRouteName")
    backend_host = plan.get("backendHost")
    if (bootstrap["resourceGroup"] != svc_group or bootstrap.get("indexResourceGroup") != index_group
            or plan.get("tags") != resource_tags(config, "svc") or plan.get("indexTags") != resource_tags(config, "monitor")
            or plan["appName"] != app_name or plan["jobName"] != job_name
            or plan["environmentName"] != environment_name or plan["environmentId"].casefold() != environment_id.casefold()
            or plan.get("indexEnvironmentName") != index_environment_name
            or str(plan.get("indexEnvironmentId", "")).casefold() != index_environment_id.casefold()
            or plan["registryServer"] != registry_name(stem) + ".azurecr.io"):
        raise ValueError("Audit workloads do not identify the configured Azure resources")
    if (not isinstance(route_name, str) or not re.fullmatch(r"[a-z][a-z0-9]{2,62}", route_name)
            or not isinstance(backend_host, str) or not 4 <= len(backend_host) <= 63
            or backend_host != f"{route_name}.{plan['defaultDomain']}"
            or backend_host != outputs["gatewayPlan"]["auditBackendHost"]):
        raise ValueError("Audit HTTP route does not match the configured App Gateway backend")
    relay_targets = {"relayId": group_id + "/providers/Microsoft.App/containerApps/" + app_name,
                     "backendRouteId": f"{environment_id}/httpRouteConfigs/{route_name}"}
    index_targets = {"indexJobId": index_group_id + "/providers/Microsoft.App/jobs/" + job_name}

    # 各配備の入力と配備名を分け、片方だけの変更で他方を更新しない。
    common = ("location", "registryServer", "pullIdentityId", "eventHubName")
    relay_plan = {key: plan[key] for key in (*common, "environmentName", "environmentId", "appName", "tags",
                                            "relay", "capacity", "apimGatewayHost", "eventHubHost", "backendRouteName")}
    enabled = config.get("gateway", {}).get("responsesWebSocketEnabled", False)
    if enabled:
        from .apim_naming import apim_name
        if enabled is not True or not {"pii", "relay"} <= config.get("network", {}).get("subnetPrefixes", {}).keys():
            raise ValueError("Prepare the dedicated PII and audit subnets for Responses WebSocket")
        if relay_plan["apimGatewayHost"] != apim_name(config) + ".azure-api.net":
            raise ValueError("The audit relay must target the selected APIM gateway")
    relay_plan["responsesWebSocketEnabled"] = enabled
    index_plan = {key: plan[key] for key in (*common, "indexEnvironmentId", "jobName", "indexTags", "indexer",
                                            "storageUrl", "eventHubNamespace", "replayDays")}

    relay = _build_image(config, outputs, transport, save_json, workspace, repository, "relay")
    index = _build_image(config, outputs, transport, save_json, workspace, repository, "processor")
    if any(not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in (relay, index)):
        raise ValueError("Audit workloads require immutable image digests")
    modules = Path(repository) / "infra/modules/audit"
    relay_template = run(["az", "bicep", "build", "--file", str(modules / "workloads.bicep"), "--stdout"])
    index_template = run(["az", "bicep", "build", "--file", str(modules / "index-job.bicep"), "--stdout"])
    # 初回は内部パスの競合を確認して待機する。稼働中の経路では既存の検査を省略しない。
    from .responses_endpoint import responses_socket_open
    if enabled and responses_socket_open(config, transport):
        from .pii_platform import verify_pii_platform
        from .pii_routing import verify_routing
        from .responses_catalog import resolve_websocket_configuration, uses_responses

        if config["gateway"].get("piiRelayEnabled") is not True:
            raise ValueError("Enable the PII relay for the active Responses WebSocket API")
        selected = resolve_websocket_configuration(config, transport, workspace.checked(workspace.params))
        if not uses_responses(selected):
            raise ValueError("Publish Responses before accepting WebSocket requests")
        platform = verify_pii_platform(selected, transport)
        verify_routing(selected, transport, platform, provision_socket=True, after=True)
    _deploy_workload(transport, group_id, relay_template, {"plan": relay_plan, "relayDigest": relay},
                     {**relay_targets, "backendHost": backend_host}, sleep=sleep, monotonic=monotonic)
    _deploy_workload(transport, index_group_id, index_template, {"plan": index_plan, "indexDigest": index},
                     index_targets, sleep=sleep, monotonic=monotonic)
    return {**bootstrap, "relayDigest": relay, "indexDigest": index, **relay_targets, **index_targets}


def _relay_matches(transport, identifier, plan, digest):
    """切り戻し時に過去の同一配備名があっても、現行の受付設定を確認する。"""
    app = credential_image.checked(transport, "GET", identifier + "?api-version=2025-07-01",
                                   allowed=(200, 404), label="Read audit relay configuration")
    if not app:
        return False
    tags = app.get("tags") or {}
    props = app.get("properties") or {}
    environment = props.get("environmentId") or props.get("managedEnvironmentId")
    if (str(app.get("id")).casefold() != identifier.casefold()
            or str(app.get("type")).casefold() != "microsoft.app/containerapps"
            or str(environment).casefold() != plan["environmentId"].casefold()
            or any(tags.get(key) != plan["tags"][key] for key in ("azd-env-name", "azd-product", "module"))):
        raise ValueError("Audit relay differs from the selected environment")
    containers = (props.get("template") or {}).get("containers") or []
    relays = [item for item in containers if item.get("name") == "relay"]
    if len(relays) != 1 or relays[0].get("image") != f"{plan['registryServer']}/gateway-audit-relay@{digest}":
        return False

    def values(name):
        return [item.get("value") if not item.get("secretRef") else None
                for item in (relays[0].get("env") or []) if item.get("name") == name]

    return (values("RESPONSES_WEBSOCKET_ENABLED") == ["true" if plan["responsesWebSocketEnabled"] else "false"]
            and values("APIM_GATEWAY_HOST") == [plan["apimGatewayHost"]])


def _deploy_workload(transport, group_id, template, settings, expected, *, sleep, monotonic):
    fingerprint = hashlib.sha256(json.dumps([template, settings], sort_keys=True).encode()).hexdigest()[:16]
    identifier = group_id + "/providers/Microsoft.Resources/deployments/payload-audit-" + fingerprint
    path = identifier + "?api-version=" + ARM_API
    result = credential_image.checked(transport, "GET", path, allowed=(200, 404), label="Read audit workload deployment")
    if result and str(result.get("id", "")).casefold() != identifier.casefold():
        raise ValueError("Audit deployment belongs to another resource group")
    status = result.get("properties", {}).get("provisioningState") if result else None
    changed = (status == "Succeeded" and "relayId" in expected
               and not _relay_matches(transport, expected["relayId"], settings["plan"], settings["relayDigest"]))
    if not result or status in ("Failed", "Canceled") or changed:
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
                   for key, value in expected.items()):
                raise ValueError("Deployed audit workloads differ from the selected environment")
            return
        if state in ("Failed", "Canceled"):
            raise ValueError("Audit workload deployment failed")
        sleep(min(5, max(0, deadline - monotonic())))
    raise ValueError("Audit workload deployment is pending")
