"""native azdと静的Bicep bridgeが共有するARM入力の契約。

実値は呼出元が.local/<environment>/generatedへ保護保存する。このモジュールは
ファイルや環境を書き換えず、値を表示せず、Azureにも接続しない。
"""
from __future__ import annotations

import copy
import re

from .paths import checked_environment


ARM_PARAMETERS_ENV = "EGAKUMI_ARM_PARAMETERS_FILE"
ARM_PARAMETERS_SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#"
ARM_REQUIRED_OBJECTS = {"configuration", "certificateNotificationContact"}

# infra/main.bicepの省略可能な入力と同じ既定値。bridgeとの一致は合成テストで検査する。
ARM_PARAMETER_DEFAULTS = {
    "notificationSettings": {},
    "phase": "core",
    "managementAdminPassword": "",
    "firewallTlsInspection": {},
    "l7IngressSecret": "",
    "realtimeTicketKey": "",
    "ingressSecretRegistration": {},
    "manageAuditImmutabilityPolicies": True,
    "retainedAuditImmutabilityPolicyIds": [],
    "preserveAuditCollection": False,
    "preserveAgentContentExport": False,
    "appInsightsLocalAuthDisabled": False,
    "existingNetworkSecurityGroupNames": [],
    "existingRouteTableRoutes": {},
    "existingApimHostnameConfigurations": {},
    "existingApimCustomProperties": {},
    "existingPortalApp": False,
    "existingWorkspaceDataCollectionRuleResourceId": "",
    "diagnosticSettingProperties": {},
}


def arm_parameters_reference(environment_name: str) -> str:
    """azd環境へ保存する、実行ルート基準の非秘密の相対パスを返す。"""
    return f".local/{checked_environment(environment_name)}/generated/main.parameters.json"


def complete_arm_parameters(document: dict) -> dict:
    """正規ARMドキュメントに、秘密を含まないBicep既定値を補完する。

    schemaとcontentVersionはproducerが指定し、構成と通知先の検査済みobjectを必須とする。
    入力を変更せず、
    未知のparameterやKey Vault reference等の別形式を黙って無視しない。
    返り値に秘密があれば、呼出元は保護した生成入力としてだけ扱う。
    """
    if not isinstance(document, dict) or set(document) - {"$schema", "contentVersion", "parameters"}:
        raise ValueError("ARM parameter document has unsupported fields")
    if document.get("$schema") != ARM_PARAMETERS_SCHEMA:
        raise ValueError("ARM parameter document requires the deployment parameters schema")
    version = document.get("contentVersion")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version):
        raise ValueError("ARM parameter document requires a four-part contentVersion")
    parameters = document.get("parameters")
    if not isinstance(parameters, dict) or set(parameters) - (ARM_REQUIRED_OBJECTS | ARM_PARAMETER_DEFAULTS.keys()):
        raise ValueError("ARM parameter document has unsupported parameters")
    if not ARM_REQUIRED_OBJECTS <= parameters.keys():
        raise ValueError("ARM parameter document requires configuration and certificate notification contact")
    for entry in parameters.values():
        if not isinstance(entry, dict) or set(entry) != {"value"}:
            raise ValueError("ARM parameters must use value entries")
    if any(not isinstance(parameters[name]["value"], dict) for name in ARM_REQUIRED_OBJECTS):
        raise ValueError("ARM configuration and certificate notification contact must be objects")
    result = {
        "$schema": document["$schema"],
        "contentVersion": version,
        "parameters": {name: {"value": copy.deepcopy(value)}
                       for name, value in ARM_PARAMETER_DEFAULTS.items()},
    }
    result["parameters"].update(copy.deepcopy(parameters))
    return result
