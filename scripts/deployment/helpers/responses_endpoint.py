"""監査中継で転送を準備する前に、選択した APIM の内部パスの占有状況を確認する。"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlsplit

from . import pii_routing as routing

_API_VERSION = "2025-09-01-preview"
_PATH = "internal/responses-ws"
_CLOSED = "wss://disabled.invalid/" + _PATH


def _apis(apim):
    """別サービス・フィルター付き一覧に移動せず、同じ APIM の API を最後まで読む。"""
    collection = apim.id + "/apis"
    path = collection + "?api-version=" + _API_VERSION
    pages, ids = set(), set()
    expected = 0
    while True:
        if not isinstance(path, str) or any(ord(ch) <= 32 for ch in path):
            raise ValueError("Invalid APIM inventory continuation")
        url = urlsplit(path)
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        if (not (path.startswith("/") and not url.netloc
                 or url.scheme == "https" and url.netloc.lower() == "management.azure.com")
                or url.path.casefold() != collection.casefold() or url.fragment
                or query.get("api-version") != [_API_VERSION]
                or any(key.casefold() not in ("api-version", "$skip", "$top", "$skiptoken") for key in query)
                or url.query in pages or len(pages) >= 1000):
            raise ValueError("Unexpected APIM inventory continuation")
        pages.add(url.query)
        result = apim.transport.request("GET", path)
        body = result.get("body")
        if result.get("statusCode") != 200 or not isinstance(body, dict) or not isinstance(body.get("value"), list):
            raise ValueError("Cannot verify the complete APIM inventory")
        count = body.get("count", len(body["value"]))
        if type(count) is not int or count < len(body["value"]):
            raise ValueError("Invalid APIM inventory count")
        expected = max(expected, count)
        for item in body["value"]:
            rid = item.get("id") if isinstance(item, dict) else None
            props = item.get("properties") if isinstance(item, dict) else None
            name = rid.rsplit("/", 1)[-1] if isinstance(rid, str) else ""
            if (not name or rid.casefold() != (collection + "/" + name).casefold()
                    or name.casefold() in ids or item.get("name", name) != name
                    or str(item.get("type", "Microsoft.ApiManagement/service/apis")).casefold()
                    != "microsoft.apimanagement/service/apis" or not isinstance(props, dict)
                    or not isinstance(props.get("path"), str)):
                raise ValueError("Invalid or duplicate APIM API identity")
            ids.add(name.casefold())
            yield name, props
        path = body.get("nextLink")
        if path in (None, ""):
            if len(ids) < expected:
                raise ValueError("Incomplete APIM inventory")
            return


def _conflicting_path(path):
    # ルートと上位の API も、操作テンプレート次第で同じ Upgrade を処理し得る。
    normalized = unquote(path, errors="strict").casefold().strip("/")
    if (not normalized or any(ch.isspace() or ch in "%*?#\\{}" for ch in normalized)
            or any(part in ("", ".", "..") for part in normalized.split("/"))):
        return True
    return normalized == _PATH or _PATH.startswith(normalized + "/")


def _pii_host(config, url, protocol, suffix=""):
    name = re.escape("ca-" + config["resourceStem"] + "-pii")
    if not isinstance(url, str) or not re.fullmatch(
            protocol + r"://" + name + r"\.(?:[a-z0-9-]{1,63}\.)+azurecontainerapps\.io" + suffix, url):
        raise ValueError("Unexpected PII relay destination")
    return urlsplit(url).hostname


def responses_socket_open(config, transport):
    """未配備・閉鎖済みは False。開通中は呼出側で PII・認証・権限も照合する。"""
    apim = routing._Apim(config, transport)
    listed = None
    for name, props in _apis(apim):
        if name == routing.SOCKET:
            listed = props
        elif name.casefold() == routing.SOCKET or _conflicting_path(props["path"]):
            raise ValueError("Another API may handle the reserved Responses WebSocket path")
    api = "/apis/" + routing.SOCKET
    current = apim.read(api, optional=True)
    if current is None and listed is None:
        return False
    if (current is None or listed is None or listed["path"] != _PATH
            or "serviceUrl" in listed and listed["serviceUrl"] != current.get("serviceUrl")):
        raise ValueError("The dedicated API differs from the APIM inventory")
    routing._verify_socket_identity(apim, current)
    if current.get("serviceUrl") != _CLOSED:
        _pii_host(config, current.get("serviceUrl"), "wss", "/" + _PATH)
        return True
    # 閉鎖先でも未知のポリシーで転送先を上書きできないことを確認する。
    products = apim.members(api + "/products", "products")
    if products - {routing.EMPLOYEES, routing.RELEASED_PRODUCT_ID}:
        raise ValueError("Unexpected Product attached to the closed Responses API")
    previous = apim.read(api + "/operations/onHandshake/policies/policy", optional=True)
    if previous is None:
        if products:
            raise ValueError("The closed Responses API has Product access without a handshake")
    else:
        backend = apim.read("/backends/core-pii-relay")
        host = _pii_host(config, backend.get("url"), "https")
        routing._verify_handshake(previous, [
            routing._handshake(host, {"entraEnabled": entra, "released": key})
            for entra, key in ((True, True), (True, False), (False, True))
        ])
    return False
