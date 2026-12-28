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


def _verify_storage(config, ids, state):
    """保持ポリシーの読取先を、構成から導いた監査コンテナーの集合に限定する。"""
    try:
        verified = cleanup._validate_state(config, state)
    except cleanup.CleanupError:
        raise DeploymentError("Cannot verify the current audit checkpoint") from None
    storage = verified["storage"]
    monitoring = config["monitoring"]
    if (not storage or storage != state["outputs"].get("auditStorage")
            or not isinstance(storage.get("collectPlatform"), dict)
            or not _same(storage.get("collectPlatform", {}).get("id"), ids["storage"])
            or storage.get("immutabilityMode") != monitoring["auditImmutabilityMode"]
            or storage.get("retentionInDays") != monitoring["auditRetentionDays"]):
        raise DeploymentError("Current audit storage or retention differs from the selected configuration")
    # 監査索引はライフサイクル規則で保持する。本文の保持ポリシーはCapture設定後に別途作る。
    containers = log_privacy.audit_collector_containers("collectPlatform") - {"gateway-audit-index"}
    if "relay" not in config["network"]["subnetPrefixes"]:
        containers = containers - {"gateway-audit-payload"}
    elif not _same(storage.get("captureImmutabilityPolicyId"), ids["storage"] +
                   "/blobServices/default/containers/gateway-audit-payload/immutabilityPolicies/default"):
        raise DeploymentError("Cannot verify the audit Capture policy scope")
    accounts = {account: names for account, (_, names) in verified["regionalArchives"].items()}
    accounts[ids["storage"]] = containers
    expected = {f"{account}/blobServices/default/containers/{name}/immutabilityPolicies/default".casefold()
                for account, names in accounts.items() for name in names}
    policies = storage.get("immutabilityPolicyIds", [])
    if len(policies) != len(expected) or {item.casefold() for item in policies} != expected:
        raise DeploymentError("Cannot confirm the complete audit retention policy inventory")


def verify_current_monitoring(config, transport, deployment, state):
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
    current = state.get("monitoring", {})
    if not isinstance(current, dict) or not isinstance(state.get("outputs"), dict):
        raise DeploymentError("Cannot verify the current monitoring checkpoint")
    customer = current.get("workspaceCustomerId")
    if (current != state.get("outputs", {}).get("monitoring")
            or not _same(current.get("workspaceId"), ids["workspace"])
            or not _same(current.get("workspaceName"), ids["workspace"].rsplit("/", 1)[1])
            or not _same(current.get("workspacePrivacyDataCollectionRuleId"), ids["dcr"])
            or not _same(current.get("auditExportName"), ids["export"].rsplit("/", 1)[1])
            or current.get("auditCollectionEnabled") is not True
            or not isinstance(customer, str)
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", customer, re.I)):
        raise DeploymentError("Cannot verify the current monitoring checkpoint")
    _verify_storage(config, ids, state)
    # 別の保存先が稼働中か、権限不足で読めない場合は処理を続けない。
    require_success(transport.request("GET", previous + "?api-version=" + log_privacy.WORKSPACE_API),
                    "Confirm previous monitoring workspace is no longer active", allowed=(404,))
    workspace = _owned(config, transport, ids["workspace"], log_privacy.WORKSPACE_API)
    props = workspace["properties"]
    if (not _same(props.get("customerId"), customer)
            or not _same(props.get("defaultDataCollectionRuleResourceId"), ids["dcr"])
            or props.get("retentionInDays") != config["monitoring"]["retentionInDays"]):
        raise DeploymentError("Current monitoring workspace identity, transformation or retention differs")
    rule = _owned(config, transport, ids["dcr"], log_privacy.DCR_API)
    desired = log_privacy.desired_dcr(config)
    if rule.get("kind") != desired["kind"] or not log_privacy._contains(rule["properties"], desired["properties"]):
        raise DeploymentError("Cannot confirm all workspace privacy transformations")
    _owned(config, transport, ids["storage"], cleanup.API["storage"])
