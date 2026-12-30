"""検査した専用 API の接続先だけを ETag 付きで切り替える。"""
import time

from ..arm_response import DeploymentError, require_success
from .pii_routing import SOCKET, _Apim, _verify_socket_identity
from .responses_endpoint import _CLOSED, _PATH, _pii_host


def _target(apim, *, polling=False):
    api = apim.id + "/apis/" + SOCKET
    path = api + "?api-version=2025-09-01-preview"
    response = apim.transport.request("GET", path)
    body = require_success(response, "Read Responses WebSocket API", allowed=(200,))
    props = body.get("properties") or {}
    if (str(body.get("id")).casefold() != api.casefold()
            or str(body.get("type")).casefold() != "microsoft.apimanagement/service/apis"):
        raise ValueError("Check the dedicated Responses API ownership and readiness")
    status = props.get("provisioningState", "Succeeded")
    if polling and status in ("Accepted", "Updating", "InProgress"):
        return path, None, None
    if status != "Succeeded":
        raise ValueError("The dedicated Responses API is not ready")
    _verify_socket_identity(apim, props)
    etag = next((v for k, v in response.get("headers", {}).items() if k.lower() == "etag"), None)
    return path, props["serviceUrl"], etag


def switch_socket(config, transport, *, open_host=None, execute=False, sleep=time.sleep):
    """停止は推論・PII の稼働に依存しない。転送を開く前には呼出側で全経路を照合する。"""
    apim = _Apim(config, transport)
    path, current, etag = _target(apim)
    desired = _CLOSED
    if open_host is not None:
        desired = "wss://" + open_host + "/" + _PATH
        _pii_host(config, desired, "wss", "/" + _PATH)
        if current != _CLOSED:
            raise ValueError("Responses WebSocket is no longer in standby")
    elif current == _CLOSED:
        return
    else:
        _pii_host(config, current, "wss", "/" + _PATH)
    if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
        raise ValueError("Cannot safely update the dedicated WebSocket API without its ETag")
    if not execute:
        return
    result = transport.request("PATCH", path, {"properties": {"serviceUrl": desired}},
                               headers={"If-Match": etag})
    require_success(result, "Switch Responses WebSocket", allowed=(200, 201, 202, 204))
    # 受付後は照合だけを繰り返し、別の変更を上書きしない。
    for attempt in range(30):
        _, observed, _ = _target(apim, polling=True)
        if observed == desired:
            return
        if observed is not None and observed != current:
            raise DeploymentError("Responses WebSocket target changed unexpectedly")
        if attempt < 29:
            sleep(2)
    raise DeploymentError("Check pending Responses WebSocket changes before retrying")
