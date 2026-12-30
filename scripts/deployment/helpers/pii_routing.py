"""PII 専用 ACA と Responses WebSocket の切替時に現行 APIM を読み取る。"""
import base64
import json
import re
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from . import apim_authentication as auth
from .apim_api_settings import _source_settings, validate_api_settings_inheritance
from .apim_audit import render_audit_policy
from .apim_browser_exception import render_browser_exception_fragment
from .apim_common_authentication import AUTHENTICATION_FRAGMENT_IDS
from .apim_ingress import render_trusted_ingress_fragment
from .apim_naming import apim_name
from .current_foundation import _owned, _prefix
from .ingress import _native_service_properties
from .key_vault_naming import apim_vault_name
from .paths import REPOSITORY
from .released_apis import RELEASED_PRODUCT_ID


GATEWAY = REPOSITORY / "apps/api-gateway"
SOCKET = "core-responses-ws"
EMPLOYEES = "core-responses-relay-users"
HTTP_API = "openai-inference-v1"
PII_KEY = "core-pii-ingress-key"
OPEN_POLICY = ("<policies><inbound><base /></inbound><backend><base /></backend>"
               "<outbound><base /></outbound><on-error><base /></on-error></policies>")


def _xml(value):
    if not isinstance(value, str) or any(mark in value.upper() for mark in ("<!DOCTYPE", "<!ENTITY")):
        raise ValueError("Unsafe or absent APIM policy")
    try:
        return ET.fromstring(value)
    except ET.ParseError:
        raise ValueError("Invalid APIM policy") from None


class _Apim:
    def __init__(self, config, transport):
        self.transport = transport
        self.id = _prefix(config, "svc") + "Microsoft.ApiManagement/service/" + apim_name(config)
        service = _owned(config, transport, self.id, "2024-05-01", "svc")
        _native_service_properties(service, self.id, apim_name(config) + ".azure-api.net")
        identity = service.get("identity") or {}
        if (not identity.get("principalId")
                or "SystemAssigned" not in {item.strip() for item in str(identity.get("type")).split(",")}):
            raise ValueError("The selected APIM requires its system identity for Key Vault")

    def read(self, suffix, *, optional=False, collection=False):
        raw = suffix.endswith("/policies/policy") or suffix.startswith("/policyFragments/")
        resource = self.id + suffix
        path = resource + "?api-version=2025-09-01-preview" + ("&format=rawxml" if raw else "")
        result = self.transport.request("GET", path, headers={"Accept": "application/json"} if raw else None)
        if optional and result.get("statusCode") == 404:
            return None
        body = result.get("body")
        if result.get("statusCode") != 200 or not isinstance(body, dict):
            raise ValueError("Required APIM dependency is unavailable: " + suffix)
        if collection:
            if (body.get("nextLink") or not isinstance(body.get("value"), list)
                    or not all(isinstance(row, dict) for row in body["value"])):
                raise ValueError("Incomplete APIM inventory: " + suffix)
            return body["value"]
        props = body.get("properties")
        if (not (raw and "id" not in body) and str(body.get("id")).casefold() != resource.casefold()
                or suffix == "/apis/" + SOCKET and str(body.get("type")).casefold() != "microsoft.apimanagement/service/apis"
                or not isinstance(props, dict) or props.get("provisioningState", "Succeeded") != "Succeeded"):
            raise ValueError("APIM dependency is unready or refers to another resource: " + suffix)
        if raw:
            _xml(props.get("value"))
            return props["value"]
        return props

    def members(self, suffix, kind):
        names = set()
        for row in self.read(suffix, collection=True):
            rid = str(row.get("id", ""))
            name = rid.rsplit("/", 1)[-1]
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name) or name in names
                    or rid not in (self.id + "/" + kind + "/" + name, self.id + suffix + "/" + name)):
                raise ValueError("Ambiguous API or Product membership")
            names.add(name)
        return names


def _verify_relay(apim, config, host, required):
    backend = apim.read("/backends/core-pii-relay", optional=not required)
    if backend is not None:
        tls = backend.get("tls") or {}
        if (backend.get("protocol") != "http" or backend.get("url") != "https://" + host
                or not isinstance(tls, dict) or tls.get("validateCertificateChain") is not True
                or tls.get("validateCertificateName") is not True
                or any(backend.get(field) for field in ("credentials", "proxy", "resourceId", "pool"))):
            raise ValueError("The existing PII backend differs from the selected private relay")
    _verify_key(apim, config, PII_KEY, required)


def _verify_key(apim, config, name, required):
    key = apim.read("/namedValues/" + name, optional=not required)
    if key is not None:
        kv = key.get("keyVault") or {}
        secret = f"https://{apim_vault_name(config['resourceStem'])}.vault.azure.net/secrets/{name}"
        if (key.get("displayName") != name or key.get("secret") is not True
                or not isinstance(kv, dict) or kv.get("secretIdentifier") != secret
                or kv.get("identityClientId") is not None
                or required and str((kv.get("lastStatus") or {}).get("code")).lower() != "success"):
            raise ValueError("Check the APIM ingress Key Vault reference and refresh status: " + name)


def _handshake(host, flags):
    """Bicep と同じ公開テンプレートから実際のポリシーを照合する。"""
    def source(path):
        return (GATEWAY / "policies" / path).read_text(encoding="utf-8")

    def expression(value):
        return escape("\n".join(line for line in value.split("\n") if not line.strip().startswith("//")),
                      {'"': "&quot;"})

    directory = GATEWAY / "responses-internal"
    metadata = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
    raw = "websocket\n" + "\n".join(json.dumps(metadata[k], separators=(",", ":")) for k in ("audit", "control"))
    pii = source("fragments/request/core-pii-masking/core-pii-masking.cs")
    control = source("snippets/request/pii-relay/control.xml").replace(
        "__PII_RELAY_CONTROL_CSHARP__", expression(pii.split("// BEGIN control")[1].split("// END control")[0]))
    retry = source("snippets/quota/rate-limit-error/rate-limit-error.xml")
    retry = retry.replace("<fragment>", "").replace("</fragment>", "").replace(
        "__RATE_LIMIT_ERROR_RETRY_AFTER_CSHARP__", expression(source("snippets/quota/rate-limit-error/rate-limit-error.cs")))
    retry = retry.replace("__GATEWAY_TELEMETRY_XML__", '<include-fragment fragment-id="core-gateway-telemetry" />')
    policy = (directory / "handshake.xml").read_text(encoding="utf-8")
    return (policy.replace("__API_SETTINGS_BASE64__", base64.b64encode(raw.encode()).decode())
            .replace("__PII_CONTROL_XML__", control).replace("__RATE_LIMIT_ERROR_XML__", retry)
            .replace("__PII_HOST__", host).replace("__ENTRA_ENABLED__", json.dumps(flags["entraEnabled"]))
            .replace("__KEY_ENABLED__", json.dumps(flags["released"])))


def _verify_authentication(apim, config, entra, handshake):
    common = auth.common_authentication_settings(config)
    if common["core-subscription-key-header"].lower() != "api-key":
        raise ValueError("Responses WebSocket requires the standard subscription header")
    _verify_key(apim, config, "core-l7-ingress-secret", True)
    mode = apim.read("/namedValues/core-l7-ingress-enabled")
    auth.validate_common_named_value({"properties": mode}, "core-l7-ingress-enabled", "true")
    if mode["value"] != "true":
        raise ValueError("APIM must require the App Gateway ingress proof")
    for key, expected in common.items():
        auth.validate_common_named_value({"properties": apim.read("/namedValues/" + key)}, key, expected)
    for key, expected in auth.entra_authentication_named_values(entra).items():
        auth.validate_entra_named_value({"properties": apim.read("/namedValues/" + key)}, key, expected)
    names = AUTHENTICATION_FRAGMENT_IDS if entra["enabled"] else (auth.COMMON_AUTHENTICATION_ID,)
    fragments = {name: apim.read("/policyFragments/" + name) for name in names}
    auth.validate_common_authentication_policy(apim.read("/policies/policy"), entra=entra, fragments=fragments)
    dependencies = {
        auth.TRUSTED_INGRESS_ID: render_trusted_ingress_fragment(),
        auth.BROWSER_EXCEPTION_ID: render_browser_exception_fragment(config["gateway"]["authentication"].get("credentialLogin")),
    }
    for name in sorted({node.get("fragment-id") for node in _xml(handshake).iter("include-fragment")}):
        path, = (GATEWAY / "policies/fragments").glob(f"*/{name}/{name}.xml")
        dependencies[name] = render_audit_policy(path.read_text(encoding="utf-8"))
    for name, expected in dependencies.items():
        actual = apim.read("/policyFragments/" + name)
        if auth._structure(_xml(expected)) != auth._structure(_xml(actual)):
            raise ValueError("Reconcile the current APIM policy fragment before enabling Responses: " + name)


def _matches_api_type(props, expected):
    """APIM の型の別名を扱い、両方が返る場合は一致を要求する。"""
    kind = props.get("type", props.get("apiType", "http"))
    return kind == expected and props.get("apiType", kind) == kind


def _verify_http(apim, flags):
    """通常 API の権限と、PII 中継への REST 切替が揃ってから WS を開く。"""
    api = "/apis/" + HTTP_API
    props = apim.read(api)
    operation = api + "/operations/responses-create"
    op = apim.read(operation)
    if (props.get("path") != "models/openai/v1" or not _matches_api_type(props, "http")
            or props.get("subscriptionRequired") is not True
            or (props.get("subscriptionKeyParameterNames") or {}).get("header") != "api-key"
            or op.get("method") != "POST" or op.get("urlTemplate") != "/responses"):
        raise ValueError("Publish the canonical Responses HTTP API first")
    policy = _xml(apim.read(api + "/policies/policy"))
    endpoint = _xml(apim.read(operation + "/policies/policy"))
    branches = policy.findall("./inbound/choose/when/set-backend-service[@backend-id='core-pii-relay']/..")
    if (not validate_api_settings_inheritance(policy) or len(branches) != 1
            or branches[0].find("""rewrite-uri[@template='@("/internal/pii/" + context.Operation.Id)'][@copy-unmatched-params='false']""") is None
            or branches[0].find("set-variable[@name='gatewayPiiRelaySelected'][@value='@(true)']") is None
            or [node.tag for node in endpoint.findall("./inbound/*")] != ["base"]):
        raise ValueError("Publish the PII relay for Responses HTTP before enabling WebSocket")
    settings = _source_settings(policy.find("./inbound/set-variable[@name='gatewayApiSettingsSource']"))
    control = json.loads(settings["control"])
    if (settings["apiType"] != "http" or control.get("piiMaskingOperations", {}).get("responses-create") != "responses"):
        raise ValueError("Check the Responses HTTP masking profile")
    members = apim.members(api + "/products", "products")
    if ((auth.ENTRA_OPEN_PRODUCT_ID in members) != flags["entraEnabled"]
            or (RELEASED_PRODUCT_ID in members) != flags["released"]):
        raise ValueError("Reconcile Responses HTTP Product membership before enabling WebSocket")
    if flags["released"]:
        product = apim.read("/products/" + RELEASED_PRODUCT_ID)
        if product.get("subscriptionRequired") is not True or product.get("displayName") != "Released APIs":
            raise ValueError("Unexpected ownership of the Released APIs Product")
        inherited = apim.read("/products/" + RELEASED_PRODUCT_ID + "/policies/policy", optional=True)
        if inherited:
            inbound = _xml(inherited).find("inbound")
            if inbound is None or not len(inbound) or inbound[0].tag != "base":
                raise ValueError("The Released APIs Product must inherit common authentication first")
    if flags["entraEnabled"]:
        product = apim.read("/products/" + auth.ENTRA_OPEN_PRODUCT_ID)
        policy = apim.read("/products/" + auth.ENTRA_OPEN_PRODUCT_ID + "/policies/policy")
        if (product.get("subscriptionRequired") is not False or product.get("description") != "core-owned-entra-model-users-v1"
                or auth._structure(_xml(policy)) != auth._structure(_xml(OPEN_POLICY))):
            raise ValueError("Unexpected ownership of the employee Product")


def _verify_socket_identity(apim, props):
    api = "/apis/" + SOCKET
    keys = props.get("subscriptionKeyParameterNames") or {}
    if (props.get("displayName") != "Internal Responses WebSocket" or not _matches_api_type(props, "websocket")
            or props.get("apiRevision") != "1" or props.get("apiVersionSetId") or props.get("apiVersion")
            or props.get("protocols") != ["wss"] or props.get("path") != "internal/responses-ws"
            or props.get("subscriptionRequired") is not True or keys.get("header") != "api-key"
            or keys.get("query") != "subscription-key" or keys.get("bearer") not in (None, "disabled")
            or apim.read(api + "/policies/policy", optional=True) is not None):
        raise ValueError("Check the dedicated Responses WebSocket API and destination")
    revisions = apim.read(api + "/revisions", collection=True)
    if (len(revisions) != 1 or revisions[0].get("apiRevision") != "1"
            or revisions[0].get("isCurrent") is not True or revisions[0].get("isOnline") is not True
            or revisions[0].get("apiId") != "/apis/" + SOCKET + ";rev=1"):
        raise ValueError("The dedicated Responses API must have one active revision")


def _verify_handshake(previous, expected):
    actual = _xml(previous)
    if not validate_api_settings_inheritance(actual):
        raise ValueError("Missing Responses WebSocket metadata")
    # ARM の JSON オブジェクトでキー順だけが変化しても同じ設定として扱う。
    node = actual.find("./inbound/set-variable[@name='gatewayApiSettingsSource']")
    metadata = _source_settings(node)
    wanted = json.loads((GATEWAY / "responses-internal/settings.json").read_text(encoding="utf-8"))
    if metadata["apiType"] != "websocket" or any(json.loads(metadata[key]) != wanted[key] for key in wanted):
        raise ValueError("Unexpected Responses WebSocket metadata")
    node.set("value", _xml(expected[0]).find("./inbound/set-variable[@name='gatewayApiSettingsSource']").get("value"))
    if all(auth._structure(actual) != auth._structure(_xml(item)) for item in expected):
        raise ValueError("The Responses handshake differs from the managed policy")


def _verify_socket(apim, host, flags, handshake, after, closed_required):
    api = "/apis/" + SOCKET
    product = "/products/" + EMPLOYEES
    employees = apim.read(product, optional=not after or not flags["entraEnabled"])
    member = False
    if employees is not None:
        if (employees.get("displayName") != "Internal Responses relay"
                or employees.get("description") != "core-owned-responses-relay-v1"
                or employees.get("subscriptionRequired") is not False or employees.get("state") != "notPublished"):
            raise ValueError("Conflicting Responses employee Product")
        linked = apim.members(product + "/apis", "apis")
        existing = apim.read(product + "/policies/policy", optional=not after and not linked)
        if linked - {SOCKET} or existing and auth._structure(_xml(existing)) != auth._structure(_xml(OPEN_POLICY)):
            raise ValueError("The dedicated Responses Product has incompatible members or inheritance")
        member = SOCKET in linked
    props = apim.read(api, optional=not after)
    if props is None:
        if member:
            raise ValueError("A missing Responses API still has a Product association")
        return
    expected_url = "wss://" + host + "/internal/responses-ws"
    closed = props.get("serviceUrl") == "wss://disabled.invalid/internal/responses-ws"
    _verify_socket_identity(apim, props)
    if (closed_required and not closed
            or not closed_required and (not closed or after) and props.get("serviceUrl") != expected_url):
        raise ValueError("Check the dedicated Responses WebSocket destination")
    current = apim.members(api + "/products", "products")
    wanted = ({EMPLOYEES} if flags["entraEnabled"] else set()) | ({RELEASED_PRODUCT_ID} if flags["released"] else set())
    if member != (EMPLOYEES in current) or current - wanted or after and current != wanted:
        raise ValueError("Reconcile the dedicated Responses Product associations before switching traffic")
    previous = apim.read(api + "/operations/onHandshake/policies/policy", optional=closed and not after and not current)
    if previous is not None:
        prior_flags = {"entraEnabled": member, "released": RELEASED_PRODUCT_ID in current}
        expected = [handshake]
        if not after and prior_flags != flags:
            expected.append(_handshake(host, prior_flags))
        _verify_handshake(previous, expected)


def verify_routing(config, transport, platform, *, provision_socket: bool, after: bool, closed_required=False) -> dict:
    """既存の参照を守り、配備後は準備中の状態や権限不足を許容しない。書込みは行わない。"""
    gateway = config["gateway"]
    host = platform.get("backendHost")
    name = "ca-" + config["resourceStem"] + "-pii"
    if (platform.get("appName") != name
            or not isinstance(host, str) or host != name + "." + str(platform.get("defaultDomain"))
            or not re.fullmatch(r"(?:[a-z0-9-]{1,63}\.)+azurecontainerapps\.io", host)):
        raise ValueError("Verify the selected PII platform before preparing APIM")
    apim = _Apim(config, transport)
    _verify_relay(apim, config, host, required=after or provision_socket)
    # 接続設定を先に用意し、別途 Gateway と監査中継を切り替える。
    # REST の準備では WebSocket の API と Product のどちらにも触れない。
    if not provision_socket:
        return {"entraEnabled": False, "released": False}
    selected = [api for api in config.get("apiDefinitions", []) if api.get("name") == HTTP_API]
    entra = auth.entra_authentication_settings(config)
    flags = {"entraEnabled": entra["enabled"] and HTTP_API in entra["apiNames"],
             "released": len(selected) == 1 and selected[0].get("released") is True}
    if (gateway.get("piiRelayEnabled") is not True or len(selected) != 1
            or not any(flags.values()) or selected[0].get("subscriptionKeyHeader") != "api-key"
            or not any(op.get("name") == "responses-create" and op.get("method") == "POST"
                       and op.get("urlTemplate") == "/responses" and op.get("piiMasking") == "responses"
                       for op in selected[0].get("operations", []))):
        raise ValueError("Select a published Responses API with a supported WebSocket authentication mode")
    limits = entra.get("userLimits") or {}
    if limits.get("tokensPerMinute") is not None or limits.get("tokenQuota") is not None:
        raise ValueError("Explicit token limits require the Responses HTTP route")
    handshake = _handshake(host, flags)
    _verify_authentication(apim, config, entra, handshake)
    _verify_http(apim, flags)
    _verify_socket(apim, host, flags, handshake, after, closed_required)
    return flags
