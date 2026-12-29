"""監視の配備履歴と現在の台帳が異なるとき、稼働中の監査先を読み取りで確認する。"""
import re

from ..arm_response import DeploymentError, require_success, same_azure_location
from . import cleanup, log_privacy


def _same(value, expected):
    return isinstance(value, str) and value.casefold() == expected.casefold()


def _owned(config, transport, identifier, version):
    item = require_success(transport.request("GET", identifier + "?api-version=" + version),
                           "Read current monitoring resource", allowed=(200,))
    tags = {"azd-product": config["productName"], "azd-env-name": config["environmentName"], "module": "monitor"}
    resource_type = identifier.split("/providers/")[1].rsplit("/", 1)[0]
    if (not isinstance(item, dict) or not _same(item.get("id"), identifier) or not _same(item.get("type"), resource_type)
            or not same_azure_location(item.get("location"), config["location"])
            or not log_privacy._contains(item.get("tags"), tags)
            or not isinstance(item.get("properties"), dict)
            or item.get("properties", {}).get("provisioningState") != "Succeeded"):
        raise DeploymentError("Cannot confirm current monitoring resource ownership or readiness")
    return item


def audit_storage(config):
    """現行の Bicep と同じ保存先・コンテナーから保持対象を決める。"""
    prefix = log_privacy.resource_ids(config)["storage"].rsplit("/", 1)[0]
    storage = {"retentionInDays": config["monitoring"]["auditRetentionDays"],
               "immutabilityMode": config["monitoring"]["auditImmutabilityMode"],
               "containerIds": [], "immutabilityPolicyIds": []}
    for key in ("collectPlatform", "collectDocumentIntelligence",
                *(entry["key"] for entry in log_privacy.foundry_audit_collectors(config))):
        name = log_privacy.audit_storage_account_name(config["resourceStem"], key,
                                                       document_region=config["documentIntelligenceLocation"])
        identifier = prefix + "/" + name
        storage[key] = {"id": identifier, "name": name}
        for container in sorted(log_privacy.audit_collector_containers(key)):
            if container in ("gateway-audit-index", "gateway-audit-payload") and "relay" not in config["network"]["subnetPrefixes"]:
                continue
            path = f"{identifier}/blobServices/default/containers/{container}"
            storage["containerIds"].append(path)
            if container != "gateway-audit-index":
                policy = path + "/immutabilityPolicies/default"
                storage["immutabilityPolicyIds"].append(policy)
                if container == "gateway-audit-payload":
                    storage["captureImmutabilityPolicyId"] = policy
    return storage


def verify_current_monitoring(config, transport, deployment):
    """履歴だけで確認先を変えない。削除済みの同一スコープと現行の保存経路を照合する。"""
    ids = log_privacy.resource_ids(config)
    history = deployment["properties"]["outputs"]["monitoring"]["value"]
    previous = history["workspaceId"]
    scope = ids["workspace"].rsplit("/", 1)[0]
    expected = (f"/subscriptions/{config['subscriptionId']}/providers/Microsoft.Resources/deployments/"
                f"{config['resourceStem']}-monitoring")
    if (not _same(deployment.get("id"), expected)
            or not log_privacy._contains(deployment.get("tags"), {"azd-env-name": config["environmentName"]})
            or deployment["properties"].get("provisioningState") != "Succeeded"
            or not isinstance(previous, str) or _same(previous, ids["workspace"])
            or not re.fullmatch(re.escape(scope) + r"/[a-z0-9][a-z0-9-]{2,61}[a-z0-9]", previous, re.I | re.ASCII)):
        raise DeploymentError("Cannot verify previous monitoring workspace scope")
    # 別の保存先が稼働中か、権限不足で読めない場合は処理を続けない。
    require_success(transport.request("GET", previous + "?api-version=" + log_privacy.WORKSPACE_API),
                    "Confirm previous monitoring workspace is no longer active", allowed=(404,))
    workspace = _owned(config, transport, ids["workspace"], log_privacy.WORKSPACE_API)
    props = workspace["properties"]
    if (not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", str(props.get("customerId")), re.I)
            or not _same(props.get("defaultDataCollectionRuleResourceId"), ids["dcr"])
            or props.get("retentionInDays") != config["monitoring"]["retentionInDays"]):
        raise DeploymentError("Current monitoring workspace identity, transformation or retention differs")
    rule = _owned(config, transport, ids["dcr"], log_privacy.DCR_API)
    desired = log_privacy.desired_dcr(config)
    if rule.get("kind") != desired["kind"] or not log_privacy._contains(rule["properties"], desired["properties"]):
        raise DeploymentError("Cannot confirm all workspace privacy transformations")
    _owned(config, transport, ids["storage"], cleanup.API["storage"])
