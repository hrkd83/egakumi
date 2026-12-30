"""通常適用向けの依存先を現行入力と Azure の読取結果から組み立てる。"""
from .apim_naming import apim_instance_id, apim_name
from .foundry_accounts import (FOUNDRY_ACCOUNT_SUFFIXES, LANGUAGE_ACCOUNT_KEY, ai_account_endpoint,
                               ai_account_ids, ai_account_location, ai_account_names)
from .key_vault_naming import apim_vault_name, application_vault_name


def _prefix(config, group):
    return f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames'][group]}/providers/"


def base_state(config):
    """固定スコープだけを解決する。資源の存在確認は各操作の読取で行う。"""
    stem = config["resourceStem"]
    ai = ai_account_names(stem)
    names = {**ai, "apim": apim_name(config), "keyVault": application_vault_name(stem),
             "apimVault": apim_vault_name(stem), "project": f"proj-{stem}{FOUNDRY_ACCOUNT_SUFFIXES[LANGUAGE_ACCOUNT_KEY]}"}
    types = {"apim": "Microsoft.ApiManagement/service", "keyVault": "Microsoft.KeyVault/vaults",
             "apimVault": "Microsoft.KeyVault/vaults"}
    ids = {key: _prefix(config, "svc") + resource_type + "/" + names[key] for key, resource_type in types.items()}
    ids.update(ai_account_ids(config))
    locations = {key: ai_account_location(config, key) if key in ai else config["location"] for key in ids}
    endpoints = {key: ai_account_endpoint(key, name) for key, name in ai.items()}
    outputs = {"capacityProfile": config.get("capacityProfile"), "resourceGroups": config["resourceGroupNames"],
               "names": names, "endpoints": endpoints, "services": ids,
               "cleanup": {"serviceResourceIds": ids, "serviceLocations": locations}}
    return {**{key: config[key] for key in ("subscriptionId", "tenantId", "resourceStem", "resourceGroupNames")},
            "apimInstanceId": apim_instance_id(config), "capacityProfile": config.get("capacityProfile"),
            "serviceResourceIds": ids, "serviceLocations": locations, "outputs": outputs}


def _owned(config, transport, identifier, version, module, *, ready=True, location=None, optional=False):
    from ..arm_response import require_success, same_azure_location

    response = transport.request("GET", identifier + "?api-version=" + version)
    if optional and response["statusCode"] == 404:
        return None
    body = require_success(response, "Read current application dependency", allowed=(200,))
    resource_type = identifier.split("/providers/")[1].rsplit("/", 1)[0]
    tags = body.get("tags") or {}
    if (str(body.get("id", "")).casefold() != identifier.casefold()
            or str(body.get("type", "")).casefold() != resource_type.casefold()
            or not same_azure_location(body.get("location"), location or config["location"])
            or tags.get("azd-env-name") != config["environmentName"] or tags.get("azd-product") != config["productName"]
            or tags.get("module") != module or not isinstance(body.get("properties"), dict)
            or ready and body["properties"].get("provisioningState") != "Succeeded"):
        raise ValueError("Check ownership and readiness of the selected " + resource_type)
    return body


def _identity(config, transport, purpose):
    from .sql_foundation import identity_binding

    name = f"id-{config['resourceStem']}-{purpose}"
    identifier = _prefix(config, "id") + "Microsoft.ManagedIdentity/userAssignedIdentities/" + name
    body = _owned(config, transport, identifier, "2023-01-31", "id", ready=False)
    properties = body["properties"]
    if body.get("name") != name or properties.get("tenantId") != config["tenantId"]:
        raise ValueError("Check the application identity and tenant")
    return identity_binding(config, {"id": identifier, "name": name, "clientId": properties.get("clientId"),
                                     "principalId": properties.get("principalId")}, purpose)


def _maintenance(config, transport, state):
    from .log_privacy import resource_ids, WORKSPACE_API, foundry_audit_collectors
    from .monitoring_checkpoint import audit_storage
    from .management_client_assets import _expected_targets, SQL_ALIASES

    stem = config["resourceStem"]
    vm = _prefix(config, "maint") + f"Microsoft.Compute/virtualMachines/vm-{stem}-management"
    machine = _owned(config, transport, vm, "2024-07-01", "maint")
    principal = machine["identity"]["principalId"]
    if (machine["identity"].get("tenantId") != config["tenantId"]
            or machine["properties"]["storageProfile"]["osDisk"].get("osType") != "Windows"):
        raise ValueError("Check the management VM identity and OS")
    workspace = resource_ids(config)["workspace"]
    customer = _owned(config, transport, workspace, WORKSPACE_API, "monitor")["properties"]["customerId"]
    storage = audit_storage(config)
    archives = []
    regions = {"collectPlatform": config["location"], "collectDocumentIntelligence": config["documentIntelligenceLocation"],
               **{item["key"]: item["location"] for item in foundry_audit_collectors(config)}}
    for key, region in regions.items():
        account = storage[key]["id"]
        _owned(config, transport, account, "2023-05-01", "monitor", location=region)
        archives.append({"id": account, "containers": [path.rsplit("/", 1)[-1] for path in storage["containerIds"]
                                                       if path.startswith(account + "/")]})
    targets = _expected_targets(config)
    state["storage"] = storage
    state["monitoring"] = {"workspaceId": workspace, "workspaceCustomerId": customer}
    state["outputs"].update(managementVm={"id": vm, "principalId": principal}, monitoring=state["monitoring"],
                            auditStorage=storage, managementClientInventory={
        "schemaVersion": 1, "subscriptionId": config["subscriptionId"], "tenantId": config["tenantId"],
        "managementVmId": vm, "managementPrincipalId": principal, "applications": [], "jobs": [],
        "sqlDatabases": [{"alias": alias, "id": targets[key]["sqlDatabaseIds"][0]} for key, alias in SQL_ALIASES.items()],
        "environments": [entry["environmentIds"][0] for entry in targets.values()],
        "workspace": {"id": workspace, "customerId": customer}, "auditStorage": archives,
    })


def _gateway(config, transport, state):
    from ..arm_response import require_success
    from . import ingress
    from .cleanup import _arm_guid
    from .credential_manager_roles import ROLE_NAMES
    from .pii_foundation import receipt_account_name, receipt_database_name
    from .subnet_names import subnet_resource_id

    stem = config["resourceStem"]
    outputs = state["outputs"]
    services = state["serviceResourceIds"]
    names = outputs["names"]
    ticket = ingress.owner_ticket_enabled(config)
    for name in [ingress.SECRET_NAME] + ([ingress.TICKET_NAME] if ticket else []):
        path = services["apimVault"] + "/secrets/" + name
        item = require_success(transport.request("GET", path + "?api-version=2024-11-01"),
                               "Verify ingress secret metadata", allowed=(200,))
        if (str(item.get("id", "")).casefold() != path.casefold()
                or str(item.get("type", "")).casefold() != "microsoft.keyvault/vaults/secrets"
                or item.get("properties", {}).get("attributes", {}).get("enabled") is not True
                or not item.get("tags", {}).get("egakumi-ingress-generation")):
            raise ValueError("The selected Gateway requires enabled ingress secrets")
    outputs["ingressSecrets"] = {"apimId": services["apim"], "enabled": True, "l7IngressEnabled": True,
                                "ownerTicketEnabled": ticket, "publicHostName": config["gateway"]["publicHostName"]}
    apim = _owned(config, transport, services["apim"], "2024-05-01", "svc")
    broker = outputs["brokerPlatform"]
    env = _owned(config, transport, broker["environmentId"], "2025-01-01", "svc")["properties"]
    sub = "/subscriptions/" + config["subscriptionId"]
    roles = {key: sub + "/providers/Microsoft.Authorization/roleDefinitions/" +
             _arm_guid(sub, stem, "credential-manager", key) for key in ROLE_NAMES}
    foundation = outputs["gatewayFoundation"]
    foundation.update(
        resourceGroup=config["resourceGroupNames"]["svc"], identityResourceGroup=config["resourceGroupNames"]["id"],
        apimName=names["apim"], apimId=services["apim"], apimPrincipalId=apim["identity"]["principalId"],
        apimVaultName=names["apimVault"], vaultName=names["keyVault"], credentialManagerRoleIds=roles,
        brokerEnvironmentName=broker["environmentName"], brokerEnvironmentId=broker["environmentId"],
        brokerSubnetId=subnet_resource_id(config, "broker"), brokerEnvironmentDomain=env["defaultDomain"],
        brokerPrivateIp=env["staticIp"], sqlPrivateEndpointId=_prefix(config, "nw") + f"Microsoft.Network/privateEndpoints/pep-{stem}-sql",
        piiMasking={"database": receipt_database_name(stem), "container": "receipts",
                    "cosmosEndpoint": f"https://{receipt_account_name(stem)}.documents.azure.com:443/",
                    "languageEndpoint": "https://" + names[LANGUAGE_ACCOUNT_KEY] + ".cognitiveservices.azure.com"})
    if config["gateway"].get("piiRelayEnabled") is True:
        from .pii_platform import verify_pii_platform
        outputs["piiPlatform"] = verify_pii_platform(config, transport)
    if "relay" in config["network"]["subnetPrefixes"]:
        identifier = _prefix(config, "svc") + f"Microsoft.App/managedEnvironments/cae-{stem}-audit"
        props = _owned(config, transport, identifier, "2025-01-01", "svc")["properties"]
        vnet = props["vnetConfiguration"]
        if (vnet.get("internal") is not True or props.get("publicNetworkAccess") not in (None, "Disabled")
                or str(vnet.get("infrastructureSubnetId")).casefold() != subnet_resource_id(config, "relay").casefold()):
            raise ValueError("The private audit environment differs from the selected relay subnet")
        host = "aud." + props["defaultDomain"]
        outputs["gatewayPlan"] = {"auditBackendHost": host, "auditBackendIp": props["staticIp"]}
        outputs["payloadAuditBootstrap"] = {"plan": {"backendHost": host, "staticIp": props["staticIp"]}}


def public_gateway(config, transport):
    """共用する公開入口の所属と現在の HTTPS リスナーを照合する。"""
    from .portal_gateway import gateway_id, NETWORK_API

    host = config["gateway"]["publicHostName"]
    gateway = _owned(config, transport, gateway_id(config), NETWORK_API, "nw")
    listeners = [row["properties"] for row in gateway["properties"]["httpListeners"]
                 if row.get("name") == "listener-https"]
    if len(listeners) != 1 or listeners[0].get("hostName") != host or listeners[0].get("protocol") != "Https":
        raise ValueError("The selected public HTTPS listener differs from the current configuration")
    return gateway


def application_state(config, transport, component):
    """共有基盤の参照を解決し、当該アプリが使う現在のIDを取得する。書き込みはしない。"""
    from .portal_gateway import NETWORK_API
    from .registry_naming import registry_name

    if component not in ("portal", "gateway"):
        raise ValueError("Select a Gateway or Portal deployment")
    state = base_state(config)
    outputs = state["outputs"]
    stem = config["resourceStem"]
    svc = _prefix(config, "svc")
    public_gateway(config, transport)
    host = config["gateway"]["publicHostName"]
    outputs["endpoints"]["public"] = "https://" + host
    outputs["gateway"] = {"publicUrl": "https://" + host}
    env = "cae-" + stem
    outputs["brokerPlatform"] = {"environmentName": env + "-broker",
                                 "environmentId": svc + "Microsoft.App/managedEnvironments/" + env + "-broker"}
    app = f"ca-{stem}-portal"
    outputs["portal"] = {"applicationId": svc + "Microsoft.App/containerApps/" + app,
                         "applicationName": app, "environmentName": env}
    if component == "portal":
        selected = outputs["portal"]
        alias, server = "portal", "sharedSqlServer"
        identities = {"authIdentity": "portal-auth", "apiAuthIdentity": "portal-api-auth",
                      "runtimeIdentity": "portal-pull", "schemaIdentity": "portal-schema"}
        pip = _prefix(config, "nw") + "Microsoft.Network/publicIPAddresses/pip-afw-" + stem
        selected["expectedEgressIp"] = _owned(config, transport, pip, NETWORK_API, "nw")["properties"]["ipAddress"]
    else:
        selected = outputs["gatewayFoundation"] = {}
        alias, server = "credentials", "sqlServer"
        identities = {"credentialOidcIdentity": "credential-oidc", "graphOboIdentity": "graph-obo",
                      "runtimeIdentity": "credential-broker", "schemaIdentity": "credential-schema",
                      "reconcileIdentity": "credential-reconcile"}
        _gateway(config, transport, state)
    selected.update({key: _identity(config, transport, purpose) for key, purpose in identities.items()})
    selected["registryName"] = registry_name(stem)
    selected["registryServer"] = selected["registryName"] + ".azurecr.io"
    selected[server] = f"sql-{stem}.database.windows.net"
    selected[server + "Id"] = svc + "Microsoft.Sql/servers/sql-" + stem
    selected["databaseName"] = f"sqldb-{stem}-{alias}"
    selected["databaseId"] = selected[server + "Id"] + "/databases/" + selected["databaseName"]
    _maintenance(config, transport, state)
    return state
