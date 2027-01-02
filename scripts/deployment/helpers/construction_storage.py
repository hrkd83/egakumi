"""第18章の移管先を照合し、Blob の診断ログから今回の HTTPS 接続元だけを取得する。"""

from email.utils import formatdate
import json
import time
from uuid import UUID, uuid4

from ..arm_response import require_success
from .apim_naming import apim_instance_id
from .construction_services import MAINTENANCE, inspect_service, resource_id
from .construction_sql import public_ipv4
from .current_foundation import _owned
from .log_privacy import resource_ids, WORKSPACE_API


API = "?api-version=2023-05-01"
MARKER = "/blobServices/default/containers/construction-complete"
LOG_AUDIENCE = "https://api.loganalytics.azure.com"


def sealed(config, transport):
    """完了印はデータ用コンテナーの外に置く。増分配備やローカル記録の消失でも残す。"""
    identifier = resource_id(config, MAINTENANCE) + MARKER
    response = transport.request("GET", identifier + API)
    if response["statusCode"] == 404:
        # 親アカウントの欠落を未完了と誤認しない。
        _owned(config, transport, resource_id(config, MAINTENANCE), "2023-05-01", "maint")
        return False
    body = require_success(response, "Read completion marker", allowed=(200,))
    metadata = body["properties"].get("metadata") or {}
    if (body["id"].casefold() != identifier.casefold()
            or body["properties"].get("publicAccess") != "None"
            or metadata.get("stage") != "finalized"
            or "services" in config and metadata.get("instance") != apim_instance_id(config)):
        raise ValueError("Check the construction completion marker")
    return True


def require_sealed(config, transport):
    if not sealed(config, transport) or inspect_service(config, transport, MAINTENANCE, None) != "closed":
        raise ValueError("Complete the initial handoff before normal maintenance")
    _verify_endpoint(config, transport)


def _verify_endpoint(config, transport):
    """対象のPE以外に接続を承認したアカウントは移管・運用に利用しない。"""
    account = _owned(config, transport, resource_id(config, MAINTENANCE), "2023-05-01", "maint")
    connections = account["properties"].get("privateEndpointConnections")
    stem = config["resourceStem"]
    target = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/rg-{stem}-nw"
              f"/providers/Microsoft.Network/privateEndpoints/pep-{stem}-ops")
    if not isinstance(connections, list) or len(connections) != 1:
        raise ValueError("Check maintenance storage private endpoints")
    properties = connections[0]["properties"]
    if (properties["privateEndpoint"]["id"].casefold() != target.casefold()
            or properties["privateLinkServiceConnectionState"]["status"] != "Approved"):
        raise ValueError("Check the approved management private endpoint")


def seal(config, transport):
    if not sealed(config, transport):
        identifier = resource_id(config, MAINTENANCE) + MARKER
        properties = {"publicAccess": "None", "metadata": {"stage": "finalized", "instance": apim_instance_id(config)}}
        response = transport.request("PUT", identifier + API, body={"properties": properties},
                                     headers={"If-None-Match": "*"})
        require_success(response, "Record construction completion", allowed=(200, 201))
    require_sealed(config, transport)


def verify_store(config, transport):
    _verify_endpoint(config, transport)
    account = resource_id(config, MAINTENANCE)
    for suffix in ("/blobServices/default", "/blobServices/default/containers/maintenance"):
        identifier = account + suffix
        body = require_success(transport.request("GET", identifier + API), "Read maintenance storage", allowed=(200,))
        props = body["properties"]
        if body["id"].casefold() != identifier.casefold():
            raise ValueError("Check maintenance storage ownership")
        if suffix.endswith("default"):
            if (props.get("isVersioningEnabled") is not True or
                    any(props[key].get("enabled") is not True or props[key]["days"] < 30
                        for key in ("deleteRetentionPolicy", "containerDeleteRetentionPolicy"))):
                raise ValueError("Check versioning and retention")
        elif props.get("publicAccess") != "None":
            raise ValueError("Check anonymous container access")


def _auth(config, audience):
    from ..lifecycle import run
    from operations.firewall_ca_shared import authorization

    auth = run(["az", "account", "get-access-token", "--subscription", config["subscriptionId"],
                "--resource", audience, "-o", "json"])
    if (auth["subscription"].casefold() != config["subscriptionId"].casefold()
            or auth["tenant"].casefold() != config["tenantId"].casefold()):
        raise ValueError("Check the selected subscription and tenant")
    return authorization(auth["accessToken"])


def _probe(config):
    from operations.firewall_ca_shared import AzureHttp, STORAGE_API, STORAGE_AUDIENCE

    account = resource_id(config, MAINTENANCE).rsplit("/", 1)[1]
    url = "https://" + account + ".blob.core.windows.net/maintenance?restype=container&comp=list&maxresults=1"
    nonce = str(uuid4())
    headers = {**_auth(config, STORAGE_AUDIENCE), "x-ms-version": STORAGE_API,
               "x-ms-date": formatdate(usegmt=True), "x-ms-client-request-id": nonce}
    status, response, _ = AzureHttp(use_proxy=True).request("GET", url, headers=headers)
    if status == 200:
        return True, nonce
    if (status != 403 or response.get("x-ms-error-code") not in ("AuthorizationFailure", "PublicNetworkAccessDisabled")
            or not response.get("x-ms-request-id")):
        raise ValueError("Check Entra permissions and the Azure Storage path")
    return False, nonce


def observed_source(config, transport):
    """同一コンテナーへの今回の ListBlobs 要求に限定する。任意の直近イベントは使わない。"""
    from operations.firewall_ca_shared import AzureHttp

    allowed, nonce = _probe(config)
    if allowed:
        raise ValueError("Unexpected public access before initial handoff")
    workspace = _owned(config, transport, resource_ids(config)["workspace"], WORKSPACE_API, "monitor")
    customer = str(UUID(workspace["properties"]["customerId"]))
    url = f"https://api.loganalytics.azure.com/v1/workspaces/{customer}/query"
    headers = {**_auth(config, LOG_AUDIENCE), "Content-Type": "application/json"}
    account = resource_id(config, MAINTENANCE).rsplit("/", 1)[1]
    query = ("union isfuzzy=true StorageBlobLogs, (datatable(TimeGenerated:datetime, AccountName:string, "
             "ClientRequestId:string, OperationName:string, StatusCode:string, CallerIpAddress:string)[]) "
             "| where TimeGenerated > ago(20m) "
             f"| where AccountName == '{account}' and ClientRequestId == '{nonce}' "
             "| where OperationName == 'ListBlobs' and tostring(StatusCode) == '403' "
             "| distinct CallerIpAddress | take 2")
    http = AzureHttp(use_proxy=True)
    for attempt in range(41):
        status, _, payload = http.request("POST", url, headers=headers, body=json.dumps({"query": query}).encode())
        result = json.loads(payload) if status == 200 else {}
        if "error" in result or len(result.get("tables", [])) != 1:
            raise ValueError("Check permission to read the dedicated Blob diagnostic log")
        rows = result["tables"][0]["rows"]
        if rows:
            if len(rows) != 1 or len(rows[0]) != 1:
                raise ValueError("Ambiguous Blob source")
            host, separator, port = rows[0][0].partition(":")
            if separator and (not port.isdecimal() or not 0 < int(port) < 65536):
                raise ValueError("Unexpected Blob source format")
            return public_ipv4(host)
        if attempt < 40:
            time.sleep(15)
    raise ValueError("The selected Blob request is missing from the diagnostic log")


def wait_for_access(config, *, allowed):
    for attempt in range(31):
        if _probe(config)[0] == allowed:
            return
        if attempt < 30:
            time.sleep(5)
    raise ValueError("The Blob network change could not be confirmed")
