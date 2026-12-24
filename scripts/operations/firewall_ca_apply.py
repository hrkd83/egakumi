"""Activate the staged A/B Firewall CA under the shared environment lease."""
from __future__ import annotations

import base64
import copy
import hashlib
import http.client
from ipaddress import IPv4Address, IPv4Network
import json
import os
import re
import socket
import ssl
import subprocess
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

if __package__:
    from .firewall_ca_shared import (
        AzureHttp, SLOT_NAMES, SharedStateError, authorization, certificate_entry,
        rehearsal_is_current, renewal_reason, validate_state, effective_trust, rotation_time,
        ROOT_FIELDS, ROOT_OVERLAP, ROOT_RENEWAL_DAYS,
    )
else:
    from firewall_ca_shared import (
        AzureHttp, SLOT_NAMES, SharedStateError, authorization, certificate_entry,
        rehearsal_is_current, renewal_reason, validate_state, effective_trust, rotation_time,
        ROOT_FIELDS, ROOT_OVERLAP, ROOT_RENEWAL_DAYS,
    )


ARM_ORIGIN = "https://management.azure.com"
ARM_AUDIENCE = ARM_ORIGIN + "/"
VAULT_AUDIENCE = "https://vault.azure.net"
NETWORK_API = "2025-01-01"
MINIMUM_CA_DAYS = 365
PROPAGATION_SECONDS = 600
WAIT_SECONDS = 660
CERTIFICATE_NAME = "firewall-inspection-root"
PROBE_LIMIT = 65536
APPLY_PHASES = {"apply-requested", "candidate-observed", "restore-requested"}
_ARM_TAG = re.compile(r"[A-Za-z0-9._-]{1,100}")
_NETWORK_SCOPE = re.compile(
    r"/subscriptions/(?P<subscription>[a-fA-F0-9-]{36})/resourceGroups/"
    r"(?P<group>[A-Za-z0-9_().-]{1,90})", re.IGNORECASE,
)


class ApplyError(SharedStateError):
    """An owned Policy rotation could not be verified."""


class _PolicyWriteNotAccepted(ApplyError):
    """The Policy mutation was never sent or was explicitly rejected."""


def _utc_now():
    return datetime.now(timezone.utc)


def _json(data, name):
    try:
        value = json.loads(data) if data else None
    except (UnicodeError, ValueError):
        raise ApplyError(f"{name} returned invalid JSON") from None
    if not isinstance(value, dict):
        raise ApplyError(f"{name} did not return the expected metadata")
    return value


def _guid(text):
    return isinstance(text, str) and str(UUID(text)).casefold() == text.casefold()


def _same(value, expected):
    return isinstance(value, str) and value.casefold() == expected.casefold()


def _pin(policy):
    return policy["properties"]["transportSecurity"]["certificateAuthority"]["keyVaultSecretId"]


def _healthy_policy(policy):
    return policy["properties"].get("provisioningState") == "Succeeded"


def _etag(policy):
    value = policy.get("etag")
    if not isinstance(value, str) or not value or len(value) > 300 or any(ord(ch) < 32 for ch in value):
        raise ApplyError("The Firewall Policy has no usable concurrency token")
    return value


def _update_body(policy):
    # This API updates the Policy as a resource. Keep all other writable
    # configuration and leave child rule-group resources untouched.
    body = copy.deepcopy({key: value for key, value in policy.items()
                          if key not in {"id", "name", "type", "etag", "systemData"}})
    for key in ("provisioningState", "firewalls", "childPolicies", "ruleCollectionGroups", "size"):
        body["properties"].pop(key, None)
    identity = body["identity"]
    identity.pop("principalId", None)
    identity.pop("tenantId", None)
    identity["userAssignedIdentities"] = {resource_id: {} for resource_id in identity["userAssignedIdentities"]}
    return body


def _with_pin(body, secret_id):
    result = copy.deepcopy(body)
    authority = result["properties"]["transportSecurity"]["certificateAuthority"]
    authority.update(name=secret_id.split("/")[-2], keyVaultSecretId=secret_id)
    return result


def _rule_ids(policy):
    return sorted(rule["id"].casefold() for rule in policy["properties"].get("ruleCollectionGroups") or [])


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _policy_snapshot(policy, previous):
    return _fingerprint([_with_pin(_update_body(policy), previous), _rule_ids(policy)])


def _backends_snapshot(appgw_id, targets):
    return _fingerprint([appgw_id.casefold(), [[*pair, sorted(hosts)] for pair, hosts in sorted(targets.items())]])


def _expect_policy(policy, body, rules, etag):
    return (_healthy_policy(policy) and _etag(policy) == etag
            and _update_body(policy) == body and _rule_ids(policy) == rules)


def _policy(ctx, policy_id, firewall_id):
    policy = ctx.verify_resource(policy_id, NETWORK_API, "Microsoft.Network/firewallPolicies")
    firewall = ctx.verify_resource(firewall_id, NETWORK_API, "Microsoft.Network/azureFirewalls")
    properties = policy["properties"]
    firewall_properties = firewall["properties"]
    identity = policy["identity"]
    identities = identity["userAssignedIdentities"]
    attached = properties.get("firewalls") or []
    authority = properties["transportSecurity"]["certificateAuthority"]
    alias = authority.get("name")
    vault = ctx.trust["certificateVaultUrl"].rstrip("/")
    if alias not in SLOT_NAMES.values() or not re.fullmatch(
        re.escape(f"{vault}/secrets/{alias}/") + r"[a-f0-9]{32}", authority.get("keyVaultSecretId", ""),
    ):
        raise ApplyError("The live Firewall Policy certificate alias and versioned URI do not match")
    if (any((resource.get("tags") or {}).get(tag) != ctx.trust[key] for resource in (policy, firewall)
            for tag, key in (("azd-product", "productName"), ("azd-env-name", "environmentName")))
            or not all(_same(resource.get("location"), ctx.trust["location"]) for resource in (policy, firewall))
            or any(body.get("sku", {}).get("tier") != "Premium" for body in (properties, firewall_properties))
            or identity.get("type") != "UserAssigned"
            or len(identities) != 1 or not _same(next(iter(identities)), ctx.trust["firewallIdentityResourceId"])
            or len(attached) != 1 or not _same(attached[0].get("id"), firewall_id)
            or properties.get("childPolicies") or properties.get("basePolicy")
            or not _same(firewall_properties["firewallPolicy"].get("id"), policy_id)):
        raise ApplyError("The Firewall Policy, attached Firewall or inspection identity differs from the trusted target")
    rules = _rule_ids(policy)
    if len(set(rules)) != len(rules) or any(
        not re.fullmatch(re.escape(policy_id.casefold()) + r"/rulecollectiongroups/[a-z0-9_.-]+", rule)
        for rule in rules
    ):
        raise ApplyError("The Firewall Policy has an unexpected child rule group reference")
    return policy


def _write(ctx, resource_id, body):
    # Azure does not document an If-Match precondition here. Only the selected
    # Policy writer may mutate this resource, coordinated by the shared lease.
    status = ctx.request("PUT", resource_id, NETWORK_API, body=body)["statusCode"]
    if status in {401, 403, 429}:
        raise _PolicyWriteNotAccepted("Azure rejected the Firewall Policy update before accepting it")
    if status not in {200, 201, 202}:
        raise ApplyError("Azure did not accept the Firewall Policy update")


class _ApplyContext:
    def __init__(self, trust, token, http):
        policy = trust["policyId"]
        prefix, separator, stem = policy.partition("/providers/Microsoft.Network/firewallPolicies/afwp-")
        match = _NETWORK_SCOPE.fullmatch(prefix)
        sub = trust["subscriptionId"]
        if (not separator or match is None or not _guid(sub) or not _guid(trust["tenantId"])
                or not _same(match["subscription"], sub) or not _ARM_TAG.fullmatch(stem)
                or not all(_ARM_TAG.fullmatch(trust[key]) for key in ("productName", "environmentName", "location"))
                or type(trust["auditEnabled"]) is not bool):
            raise ApplyError("The Firewall CA target does not match one trusted deployment scope")
        network = prefix + "/providers/Microsoft.Network/"
        if (not _same(trust["firewallId"], network + "azureFirewalls/afw-" + stem)
                or not _same(trust["appGatewayId"], network + "applicationGateways/agw-" + stem)):
            raise ApplyError("The trusted Firewall and App Gateway must belong to the exact Policy scope")
        identity = trust["firewallIdentityResourceId"]
        identity_prefix, separator, identity_name = identity.partition(
            "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/"
        )
        identity_scope = _NETWORK_SCOPE.fullmatch(identity_prefix)
        if not (separator and identity_scope and _same(identity_scope["subscription"], sub)
                and _ARM_TAG.fullmatch(identity_name)):
            raise ApplyError("The inspection identity must be an exact resource in the selected subscription")
        self.trust = trust
        self.token = token
        self.http = http
        self.group = prefix
        self.ids = (policy, trust["firewallId"])
        self.appgw = trust["appGatewayId"]
        self.probe_target = None
        self.portal_target = None
        self.gateway_roots = {CERTIFICATE_NAME: trust["rootCaData"]}
        self.root = base64.b64decode(trust["rootCaData"], validate=True)
        if not _same(trust["rootSha256"], hashlib.sha256(self.root).hexdigest()):
            raise ApplyError("The public root differs from the immutable trust fingerprint")
        root_context = self.ssl_context()
        if root_context.get_ca_certs(binary_form=True) != [self.root]:
            raise ApplyError("The selected trust must contain one public root CA")

    def ssl_context(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cadata=self.root)
        return context

    def _arm(self, method, uri, body=None, *, timeout=25, if_match=None):
        try:
            request_headers = {**authorization(self.token(ARM_AUDIENCE)), "Content-Type": "application/json"}
            if if_match is not None:
                if (method != "PUT" or uri != f"{ARM_ORIGIN}{self.appgw}?api-version={NETWORK_API}"
                        or if_match.strip(' W/"') in ("", "*") or "," in if_match):
                    raise _PolicyWriteNotAccepted("Invalid Gateway precondition")
                request_headers["If-Match"] = if_match
        except (SharedStateError, KeyError, TypeError, ValueError):
            if method != "PUT":
                raise
            raise _PolicyWriteNotAccepted("The Firewall Policy update could not acquire authorization") from None
        status, headers, payload = self.http.request(
            method, uri, headers=request_headers, body=None if body is None else json.dumps(body).encode(),
            timeout=timeout, limit=8 * 1024 * 1024,
        )
        # ARM can return a JSON scalar while a backend health operation is pending.
        result = _json(payload, "Azure Resource Manager") if payload and status < 300 and status != 202 else None
        return {"statusCode": status, "headers": headers, "body": result}

    def request(self, method, resource_id, api_version, body=None):
        permitted = (*self.ids, self.appgw, self.group) if method == "GET" else (
            self.ids[:1] if method == "PUT" else ()
        )
        target = next((value for value in permitted if _same(resource_id, value)), None)
        if target is None or api_version not in {NETWORK_API, "2024-03-01"}:
            raise ApplyError("An operation attempted to exceed the Firewall CA target scope")
        return self._arm(method, f"{ARM_ORIGIN}{target}?api-version={api_version}", body)

    def verify_resource(self, resource_id, api_version, expected_type, *, optional=False):
        group = self.request("GET", self.group, "2024-03-01")
        tags = (group.get("body") or {}).get("tags") or {}
        if (group["statusCode"] != 200 or not _same((group["body"] or {}).get("id"), self.group)
                or tags.get("module") != "nw"
                or any(tags.get(tag) != self.trust[key] for tag, key in
                       (("azd-product", "productName"), ("azd-env-name", "environmentName")))):
            raise ApplyError("The network resource group's ownership could not be verified")
        result = self.request("GET", resource_id, api_version)
        if optional and result["statusCode"] == 404:
            return None
        body = result["body"] or {}
        if (result["statusCode"] != 200 or not _same(body.get("id"), resource_id)
                or not _same(body.get("type"), expected_type)):
            raise ApplyError("The exact owned network resource could not be verified")
        return body

    def _poll_url(self, url):
        message = "App Gateway backend health returned an unsupported polling location"
        if not isinstance(url, str) or len(url) > 8192 or re.search(r"[^\x21-\x7e]|[\\#]", url):
            raise ApplyError(message)
        try:
            parsed = urlsplit(url)
            query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                              errors="strict", max_num_fields=24)
        except (UnicodeError, ValueError):
            raise ApplyError(message) from None
        sub = re.escape(self.trust["subscriptionId"])
        region = re.escape(self.trust["location"])
        pattern = rf"/subscriptions/{sub}/providers/Microsoft\.Network/locations/{region}/operationResults/[A-Za-z0-9-]+"
        keys = [key for key, _ in query]
        versions = [value for key, value in query if key == "api-version"]
        if (parsed.scheme != "https" or parsed.netloc != "management.azure.com"
                or not re.fullmatch(pattern, parsed.path, re.IGNORECASE)
                or len({key.casefold() for key in keys}) != len(keys)
                or any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key) for key in keys)
                or len(versions) != 1
                or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-preview)?", versions[0])):
            raise ApplyError(message)
        # The other fields are opaque to the caller and needed by the Azure operation result.
        return url

    def backend_health(self):
        result = self._arm("POST", f"{ARM_ORIGIN}{self.appgw}/backendhealth?api-version={NETWORK_API}",
                           timeout=15)
        if result["statusCode"] == 202:
            url = self._poll_url(result["headers"].get("location"))
            deadline = time.monotonic() + 45
            while result["statusCode"] == 202 and time.monotonic() < deadline:
                time.sleep(min(2, max(0, deadline - time.monotonic())))
                result = self._arm("GET", url, timeout=12)
        if result["statusCode"] in {401, 403}:
            raise ApplyError("The applier cannot read the selected App Gateway backend health")
        if result["statusCode"] != 200:
            return None
        return result["body"]

    def read_certificate(self, vault, path):
        status, _, body = self.http.request("GET", f"{vault}/{path}?api-version=7.5",
                                          headers=authorization(self.token(VAULT_AUDIENCE)), timeout=15)
        if status != 200:
            raise ApplyError("The certificate writer could not confirm public Key Vault metadata")
        return _json(body, "Key Vault")


def _backend_targets(ctx, appgw=None):
    if appgw is None:
        appgw = ctx.verify_resource(ctx.appgw, NETWORK_API, "Microsoft.Network/applicationGateways", optional=True)
    if appgw is None or appgw["properties"].get("provisioningState") in {"Creating", "Updating"}:
        return None
    properties = appgw["properties"]
    if properties.get("provisioningState") != "Succeeded":
        raise ApplyError("The owned App Gateway has an unresolved provisioning state")
    roots = properties["trustedRootCertificates"]
    if (len(roots) != len(ctx.gateway_roots)
            or {r["name"]: r["properties"]["data"] for r in roots} != ctx.gateway_roots):
        raise ApplyError("App Gateway trusts different certificate data")
    targets = {}
    for role in ("apim", "portal"):
        pool_id = f"{ctx.appgw}/backendAddressPools/bepool-{role}"
        setting_id = f"{ctx.appgw}/backendHttpSettingsCollection/behttp-{role}"
        pools = [pool for pool in properties["backendAddressPools"] if _same(pool.get("id"), pool_id)]
        settings = [setting["properties"] for setting in properties["backendHttpSettingsCollection"]
                    if _same(setting.get("id"), setting_id)]
        probe_id = f"{ctx.appgw}/probes/probe-{role}"
        probes = [probe["properties"] for probe in properties["probes"] if _same(probe.get("id"), probe_id)]
        if len(pools) != 1 or len(settings) != 1 or len(probes) != 1:
            raise ApplyError("An inspected backend does not have an unambiguous TLS configuration")
        setting, probe = settings[0], probes[0]
        root_ids = sorted(f"{ctx.appgw}/trustedRootCertificates/{name}".casefold() for name in ctx.gateway_roots)
        if role == "portal":
            path, status_codes = "/api/health", ["200"]
        elif ctx.trust["auditEnabled"]:
            path, status_codes = "/__egakumi_audit_health", ["200"]
        else:
            path, status_codes = "/status-0123456789abcdef", ["200-399"]
        if ((setting.get("protocol"), setting.get("port")) != ("Https", 443)
                or (probe.get("protocol"), probe.get("port"), probe.get("path")) != ("Https", 443, path)
                or probe.get("match", {}).get("statusCodes") != status_codes
                or not setting.get("hostName") or not _same(probe.get("host"), setting["hostName"])
                or setting.get("pickHostNameFromBackendAddress", False) is not False
                or not _same(setting.get("probe", {}).get("id"), probe_id)
                or sorted(item["id"].casefold() for item in setting.get("trustedRootCertificates", [])) != root_ids
                or any(setting.get(key, True) is not True for key in ("validateCertChainAndExpiry", "validateSNI"))):
            raise ApplyError("An inspected backend does not match the trusted HTTPS contract")
        addresses = pools[0]["properties"]["backendAddresses"]
        hosts = {address.get("ipAddress") or address.get("fqdn") for address in addresses}
        if not hosts or None in hosts or len(hosts) != len(addresses):
            raise ApplyError("An inspected backend does not have unambiguous addresses")
        target = ctx.probe_target if role == "apim" else ctx.portal_target
        if target is not None:
            hostname, ip, _, _ = target
            if hosts != {ip} or not _same(setting.get("hostName"), hostname):
                raise ApplyError("The configured probe no longer selects the exact App Gateway API backend")
        targets[(pool_id.casefold(), setting_id.casefold())] = hosts
    return targets


def _healthy_backends(report, targets):
    seen = {}
    for pool in (report or {}).get("backendAddressPools", []):
        pool_id = pool["backendAddressPool"]["id"].casefold()
        for setting in pool["backendHttpSettingsCollection"]:
            key = (pool_id, setting["backendHttpSettings"]["id"].casefold())
            if key in targets:
                if key in seen:
                    return False
                servers = setting["servers"]
                if any(server.get("health") not in {"Healthy", "Up"} for server in servers):
                    return False
                seen[key] = {server["address"] for server in servers}
    return seen == targets


def _certificate_bytes(metadata):
    encoded = metadata["cer"]
    return base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)


def _certificate_profile(root, certificate, slot):
    """Require the approved CA profile and a direct signature by the pinned trust root."""
    leaf = ssl.DER_cert_to_PEM_cert(certificate).encode("ascii")

    def openssl(arguments, descriptors=()):
        return subprocess.run(["openssl", *arguments], input=leaf, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=10, pass_fds=descriptors,
                              env={"PATH": os.defpath, "LC_ALL": "C"})

    details = openssl(["x509", "-noout", "-subject", "-nameopt", "RFC2253", "-text"])
    if (details.returncode or b"Public Key Algorithm: rsaEncryption" not in details.stdout
            or b"Public-Key: (4096 bit)" not in details.stdout
            or f"subject=CN=Firewall Inspection CA {slot.upper()}".encode() not in details.stdout.splitlines()
            or not re.search(rb"X509v3 Basic Constraints: critical\s+CA:TRUE, pathlen:1\b", details.stdout)
            or not re.search(rb"X509v3 Key Usage: critical\s+(?:[^\n]*, )?Certificate Sign\b", details.stdout)):
        raise ApplyError("The intermediate CA certificate does not match the permitted issuance profile")
    with os.fdopen(os.memfd_create("firewall-ca-root"), "w+b") as anchor:
        anchor.write(ssl.DER_cert_to_PEM_cert(root).encode("ascii"))
        anchor.flush()
        anchor.seek(0)
        fd = anchor.fileno()
        signature = openssl(["verify", "-no-CApath", "-no-CAstore", "-CAfile",
                             f"/proc/self/fd/{fd}", "-verify_depth", "0"], (fd,))
    if signature.returncode:
        raise ApplyError("The intermediate CA is not directly signed by the pinned root")


def _read_slot(ctx, entry, *, minimum_days=0):
    vault = ctx.trust["certificateVaultUrl"].rstrip("/")
    name, version = entry["secretId"].split("/")[-2:]
    certificate_path = f"certificates/{name}"
    metadata = ctx.read_certificate(vault, f"{certificate_path}/{version}")
    latest = ctx.read_certificate(vault, certificate_path)
    der = _certificate_bytes(metadata)
    if (any(not _same(value.get("id"), f"{vault}/{certificate_path}/{version}")
            or not _same(value.get("sid"), entry["secretId"]) for value in (metadata, latest))
            or hashlib.sha256(der).hexdigest() != entry["certificateSha256"]
            or _certificate_bytes(latest) != der):
        raise ApplyError("The exact certificate version or alias differs from the staged metadata")
    attrs = latest["attributes"]
    if any(type(attrs.get(field)) is not int for field in ("nbf", "exp")):
        raise ApplyError("The certificate validity period was not returned")
    start = datetime.fromtimestamp(attrs["nbf"], timezone.utc)
    expires = datetime.fromtimestamp(attrs["exp"], timezone.utc)
    now = _utc_now()
    if attrs.get("enabled") is not True or not start <= now < expires or expires - now < timedelta(days=minimum_days):
        raise ApplyError("A selected certificate version is unavailable or has insufficient validity")
    policy = latest.get("policy") or metadata.get("policy") or ctx.read_certificate(vault, f"{certificate_path}/policy")
    if (policy.get("key_props", {}).get("exportable") is not True
            or policy.get("secret_props", {}).get("contentType") != "application/x-pkcs12"):
        raise ApplyError("The certificate alias does not expose the expected exportable PFX policy")
    _certificate_profile(ctx.root, der, entry["slot"])
    return der, attrs


def _probe_address(probe_target, audit_enabled, *, portal=False):
    if probe_target is None:
        return None
    if (not isinstance(probe_target, dict)
            or not all(isinstance(probe_target.get(key), str) for key in ("url", "ip", "subnetPrefix"))):
        raise ApplyError("Provide a protected inspection probe target")
    url = probe_target["url"]
    try:
        ip = IPv4Address(probe_target["ip"])
        subnet = IPv4Network(probe_target["subnetPrefix"])
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ApplyError("Provide one exact HTTPS inspection probe and expected response") from None
    expected_body = probe_target.get("expectedBody")
    if expected_body is not None and not isinstance(expected_body, str):
        raise ApplyError("Provide an HTTPS probe URL and optional expected text body")
    expected = expected_body.encode() if expected_body is not None else None
    host = parsed.hostname
    path = "/__egakumi_audit_health" if audit_enabled else "/status-0123456789abcdef"
    if portal:
        path = "/api/health"
    if (parsed.scheme != "https" or not host or port not in (None, 443) or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])", host)
            or parsed.path != path or subnet.prefixlen == 0 or ip not in subnet
            or ip in (subnet.network_address, subnet.broadcast_address)
            or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
            or (expected is not None and len(expected) > PROBE_LIMIT)):
        raise ApplyError("Provide one exact HTTPS inspection probe and expected response")
    return host, str(ip), path, expected


def _verified_chain(sock):
    getter = getattr(sock, "get_verified_chain", None)
    if getter is None:
        getter = getattr(getattr(sock, "_sslobj", None), "get_verified_chain", None)
    if getter is None:
        return []
    chain = []
    for item in getter() or ():
        value = item if isinstance(item, (bytes, str)) else item.public_bytes()
        if isinstance(value, bytes) and value.startswith(b"-----BEGIN CERTIFICATE-----"):
            value = value.decode("ascii")
        chain.append(ssl.PEM_cert_to_DER_cert(value) if isinstance(value, str) else value)
    return chain


def _probe_peer(ctx, certificate, excluded, target):
    host, ip, path, expected = target
    connection = http.client.HTTPConnection(host, port=443, timeout=12)
    connection.auto_open = False
    try:
        # Input IP controls the next hop. Hostname is still validated in TLS and
        # sent as SNI and the HTTP Host. No DNS, proxy or redirect can bypass it.
        with socket.create_connection((ip, 443), timeout=12) as raw:
            with ctx.ssl_context().wrap_socket(raw, server_hostname=host) as sock:
                connection.sock = sock
                leaf = sock.getpeercert(binary_form=True)
                chain = _verified_chain(sock)
                if (len(chain) < 3 or chain[0] != leaf or chain[-1] != ctx.root
                        or certificate not in chain[1:-1] or excluded in chain[1:-1]):
                    return False
                connection.request("GET", path, headers={"Connection": "close", "Accept-Encoding": "identity",
                                                          "Cache-Control": "no-cache"})
                with connection.getresponse() as response:
                    if expected is None or response.status != 200:
                        return response.status == 200
                    received = response.read(len(expected) + 1)
                    return received == expected and response.length in (None, 0)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _wait_live(ctx, lease, targets, certificate, excluded, verify_peer, *, propagation=False):
    deadline = time.monotonic() + WAIT_SECONDS
    if propagation:
        time.sleep(PROPAGATION_SECONDS)
    while time.monotonic() < deadline:
        if verify_peer(ctx, certificate, excluded) and _healthy_backends(ctx.backend_health(), targets):
            lease.verify_held()
            return
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise ApplyError("The selected CA, Gateway and Portal could not all be proven healthy")


def _settle(ctx, lease, source, desired, rules):
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        observed = _policy(ctx, *ctx.ids)
        body = _update_body(observed)
        if _rule_ids(observed) != rules or body not in (source, desired):
            raise ApplyError("The owned Firewall Policy or its child rule groups changed independently")
        if _healthy_policy(observed) and body == desired:
            lease.verify_held()
            return observed
        if observed["properties"].get("provisioningState") == "Failed":
            raise ApplyError("The Firewall Policy did not settle successfully")
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise ApplyError("The Firewall Policy update is unresolved; inspect its shared receipt")


def _receipt(document, active, candidate, snapshot, backends):
    pending = document["pending"]
    if pending is None:
        return None
    if (pending.get("phase") not in APPLY_PHASES or pending.get("active") != active
            or pending.get("candidate") != candidate or pending.get("policySnapshot") != snapshot
            or pending.get("backendsSnapshot") != backends):
        raise ApplyError("The shared receipt no longer matches the exact pending switch")
    _etag({"etag": pending.get("baselineEtag")})
    if pending["phase"] != "apply-requested":
        _etag({"etag": pending.get("candidateEtag")})
    return pending


def _save_phase(lease, snapshot, pending, phase, **keys):
    receipt = {**pending, **keys, "phase": phase}
    return lease.replace(snapshot, {**snapshot.document, "pending": receipt})


def _finish(lease, snapshot, state):
    doc = snapshot.document
    changed = {"active": doc["candidate"], "previous": doc["active"]} if state == "rotated" else {}
    active = changed.get("active", doc["active"])
    rotation = doc.get("rootRotation")
    if rotation:
        if rotation["phase"] != "trusted":
            raise ApplyError("Root trust must have been verified before the Policy switch")
        if state == "rotated":
            old = effective_trust(doc, doc["trust"])
            changed.update(activeRoot=rotation["nextRoot"], rootRotation={
                **rotation, "phase": "observing", "switchedAt": _utc_now().isoformat(),
                "oldRoot": {field: old[field] for field in ROOT_FIELDS},
            })
        else:
            changed["rootRotation"] = {**rotation, "phase": "reverting"}
    lease.replace(snapshot, {**doc, **changed, "candidate": None, "candidateRehearsal": None,
                             "pending": None, "request": None,
                             "lastRotation": {"status": state, "utc": _utc_now().isoformat(),
                                              "activeSecretId": active["secretId"]}})
    return {"status": "root-observing" if rotation and state == "rotated" else state}


def _retire_rehearsal_candidate(ctx, lease, snapshot):
    doc = snapshot.document
    if doc["pending"] is not None:
        raise ApplyError("An accepted Firewall Policy change must be reconciled")
    policy = _policy(ctx, *ctx.ids)
    if not _healthy_policy(policy) or not _same(_pin(policy), doc["active"]["secretId"]):
        raise ApplyError("The inactive rehearsal candidate cannot be retired against the current Policy")
    # Keep the inactive slot's issued version in slots for future normal renewal.
    lease.replace(snapshot, {**doc, "candidate": None, "candidateRehearsal": None,
                             "pending": None, "request": None})
    return {"status": "rehearsal-inactive"}


def _restore(ctx, lease, snapshot, source, desired, rules, backends, old_der, new_der, verify_peer):
    pending = snapshot.document["pending"]
    old_slot = snapshot.document["active"]
    old_current, _ = _read_slot(ctx, old_slot)
    if (old_current != old_der or _backend_targets(ctx) != backends
            or not _expect_policy(_policy(ctx, *ctx.ids), desired, rules, pending["candidateEtag"])):
        raise ApplyError("The previous CA cannot be restored without changing an unexpected deployment")
    lease.verify_held()
    snapshot = _save_phase(lease, snapshot, pending, "restore-requested")
    try:
        _write(ctx, ctx.ids[0], source)
    except _PolicyWriteNotAccepted:
        lease.replace(snapshot, {**snapshot.document, "pending": pending})
        raise
    restored = _settle(ctx, lease, desired, source, rules)
    _wait_live(ctx, lease, backends, old_der, new_der, verify_peer, propagation=True)
    if (_backend_targets(ctx) != backends
            or not _expect_policy(_policy(ctx, *ctx.ids), source, rules, _etag(restored))):
        raise ApplyError("The restored CA changed before verification")
    return _finish(lease, snapshot, "restored")


def _run_apply(ctx, lease, snapshot, backends, verify_peer, *, rehearsal=None, next_ctx=None):
    doc = snapshot.document
    active, candidate = doc["active"], doc["candidate"]
    before = _policy(ctx, *ctx.ids)
    old_pin, new_pin = active["secretId"], candidate["secretId"]
    if not any(_same(_pin(before), pin) for pin in (old_pin, new_pin)):
        raise ApplyError("The live Firewall Policy references a different certificate slot")
    source = _with_pin(_update_body(before), old_pin)
    desired = _with_pin(source, new_pin)
    rules = _rule_ids(before)
    policy_snapshot = _policy_snapshot(before, old_pin)
    backend_snapshot = _backends_snapshot(ctx.appgw, backends)
    pending = _receipt(doc, active, candidate, policy_snapshot, backend_snapshot)
    old_der, attributes = _read_slot(ctx, active)
    marker = doc.get("candidateRehearsal")
    if pending is None and next_ctx is None:
        reason = renewal_reason(doc, attributes, ctx.trust, rehearsal=rehearsal, now=_utc_now())
        if reason is None or (marker is None and reason != "expiry"):
            return {"status": "renewal-not-due"}
    selected = next_ctx or ctx
    new_der, _ = _read_slot(selected, candidate, minimum_days=MINIMUM_CA_DAYS if pending is None else 0)
    if pending is None:
        if not _expect_policy(before, source, rules, _etag(before)):
            raise ApplyError("The live Policy does not match the committed active slot")
        if not _healthy_backends(ctx.backend_health(), backends):
            return {"status": "waiting-for-provision"}
        _wait_live(ctx, lease, backends, old_der, new_der, verify_peer)
        pending = {"active": active, "candidate": candidate, "policySnapshot": policy_snapshot,
                   "backendsSnapshot": backend_snapshot, "baselineEtag": _etag(before)}
        if (_backend_targets(ctx) != backends
                or not _expect_policy(_policy(ctx, *ctx.ids), source, rules, pending["baselineEtag"])):
            raise ApplyError("The deployment changed before the rotation request")
        lease.verify_held()
        snapshot = _save_phase(lease, snapshot, pending, "apply-requested")
        try:
            _write(ctx, ctx.ids[0], desired)
        except _PolicyWriteNotAccepted:
            lease.replace(snapshot, {**snapshot.document, "pending": None})
            raise
        pending = snapshot.document["pending"]
    if pending["phase"] == "restore-requested":
        if not _healthy_policy(before) or _update_body(before) != source:
            raise ApplyError("The restore result is uncertain and cannot be repeated automatically")
        _wait_live(ctx, lease, backends, old_der, new_der, verify_peer, propagation=True)
        if (_backend_targets(ctx) != backends
                or not _expect_policy(_policy(ctx, *ctx.ids), source, rules, _etag(before))):
            raise ApplyError("The recovered CA changed during verification")
        return _finish(lease, snapshot, "restored")
    already_observed = pending["phase"] == "candidate-observed"
    if not already_observed:
        updated = _settle(ctx, lease, source, desired, rules)
        snapshot = _save_phase(lease, snapshot, pending, "candidate-observed", candidateEtag=_etag(updated))
        pending = snapshot.document["pending"]
    elif not _expect_policy(before, desired, rules, pending["candidateEtag"]):
        raise ApplyError("The observed candidate changed while rotation was interrupted")
    try:
        _wait_live(selected, lease, backends, new_der, old_der, verify_peer, propagation=True)
    except ApplyError:
        return _restore(ctx, lease, snapshot, source, desired, rules, backends, old_der, new_der, verify_peer)
    actual_der, _ = _read_slot(selected, candidate)
    if (actual_der != new_der or _backend_targets(ctx) != backends
            or not _expect_policy(_policy(ctx, *ctx.ids), desired, rules, pending["candidateEtag"])):
        raise ApplyError("The chosen Policy or certificate changed before the shared record could be committed")
    return _finish(lease, snapshot, "rotated")


def _gateway_body(resource):
    """Preserve writable settings, including WAF bindings and rewrite rules, in memory only."""
    if __package__:
        from deployment.helpers.gateway_payload import writable_gateway
    else:
        from gateway_payload import writable_gateway
    body = writable_gateway(resource)
    identity = body["identity"]
    if identity["type"] != "UserAssigned" or len(identity["userAssignedIdentities"]) != 1:
        raise ApplyError("Unexpected Gateway certificate identity")
    props = body["properties"]
    for collection in props.values():
        if not isinstance(collection, list):
            continue
        for item in collection:
            if not isinstance(item, dict) or "properties" not in item:
                continue
            for key in ("id", "etag", "type"):
                item.pop(key, None)
    for cert in props["sslCertificates"]:
        if not cert["properties"].get("keyVaultSecretId"):
            raise ApplyError("Gateway TLS certificates must use Key Vault references")
    return body


def _owned_gateway(ctx):
    gw = ctx.verify_resource(ctx.appgw, NETWORK_API, "Microsoft.Network/applicationGateways")
    if (not _same(gw.get("location"), ctx.trust["location"])
            or any(gw.get("tags", {}).get(tag) != ctx.trust[key] for tag, key in
                   (("azd-product", "productName"), ("azd-env-name", "environmentName")))
            or len(gw["properties"]["backendHttpSettingsCollection"]) != 2):
        raise ApplyError("The Gateway ownership or backend configuration changed")
    _etag(gw)
    return gw


def _gateway_update(ctx, before, roots):
    desired = _gateway_body(before)
    props = desired["properties"]
    props["trustedRootCertificates"] = [
        {"name": name, "properties": {"data": data}} for name, data in roots.items()]
    for setting in props["backendHttpSettingsCollection"]:
        setting["properties"]["trustedRootCertificates"] = [
            {"id": f"{ctx.appgw}/trustedRootCertificates/{name}"} for name in roots]
    return desired


def _checked_today(requests, doc, current_time):
    switched = rotation_time(doc["rootRotation"]["switchedAt"])
    if current_time - switched < ROOT_OVERLAP or requests is None:
        return False
    record = requests.read(missing_ok=True)
    if record is None:
        return False
    check = record.document
    if (not isinstance(check, dict) or set(check) != {"rootCheck", "activeSecretId", "checkedAt"}
            or check.get("rootCheck") != doc["activeRoot"]["rootSha256"]
            or check.get("activeSecretId") != doc["active"]["secretId"]):
        return False
    checked = rotation_time(check.get("checkedAt"))
    jst = timezone(timedelta(hours=9))
    return (switched < checked <= current_time and current_time - checked <= timedelta(days=1)
            and checked.astimezone(jst).date() > switched.astimezone(jst).date())


def _change_roots(ctx, lease, snapshot, peer, before_roots, after_roots, phase):
    """Submit once. A later execution must observe the exact result, even after a lost response."""
    doc = snapshot.document
    rotation = doc["rootRotation"]
    receipt = rotation.get("gatewayWrite")
    gw = _owned_gateway(ctx)
    if gw["properties"]["provisioningState"] in ("Creating", "Updating"):
        return {"status": "root-waiting-for-gateway"}
    ctx.gateway_roots = after_roots if receipt else before_roots
    if receipt and _fingerprint(_gateway_body(gw)) != receipt["after"]:
        raise ApplyError("The Gateway update remains uncertain. Do not replay it")
    targets = _backend_targets(ctx, gw)
    policy = _policy(ctx, *ctx.ids)
    if not targets or not _healthy_policy(policy) or not _same(_pin(policy), doc["active"]["secretId"]):
        raise ApplyError("Root trust requires the confirmed active Firewall Policy")
    active, _ = _read_slot(ctx, doc["active"])
    _wait_live(ctx, lease, targets, active, b"", peer)
    observed = _owned_gateway(ctx)
    if (_etag(gw) != _etag(observed) or _gateway_body(gw) != _gateway_body(observed)
            or _backend_targets(ctx, observed) != targets or not _expect_policy(
                _policy(ctx, *ctx.ids), _update_body(policy), _rule_ids(policy), _etag(policy))):
        raise ApplyError("The Gateway or Firewall Policy changed during the chain checks")
    lease.verify_held()
    if receipt:
        updated = {**doc}
        if phase == "retiring":
            del updated["rootRotation"]
            updated["lastRootRotation"] = {"status": "completed", "utc": _utc_now().isoformat()}
            outcome = "completed"
        else:
            outcome = "trusted" if phase == "installing" else "restored"
            updated["rootRotation"] = {**rotation, "phase": outcome}
            del updated["rootRotation"]["gatewayWrite"]
        lease.replace(snapshot, updated)
        return {"status": "root-" + outcome}
    desired = _gateway_update(ctx, gw, after_roots)
    receipt = {"before": _fingerprint(_gateway_body(gw)), "after": _fingerprint(desired)}
    pending = {**rotation, "phase": phase, "gatewayWrite": receipt}
    saved = lease.replace(snapshot, {**doc, "rootRotation": pending})
    lease.verify_held()
    try:
        response = ctx._arm("PUT", f"{ARM_ORIGIN}{ctx.appgw}?api-version={NETWORK_API}", desired, if_match=_etag(gw))
        if response["statusCode"] in (401, 403, 412, 429):
            raise _PolicyWriteNotAccepted("The Gateway update was rejected")
    except _PolicyWriteNotAccepted:
        lease.replace(saved, doc)
        raise
    if response["statusCode"] not in (200, 201, 202):
        raise ApplyError("The Gateway update has no confirmed result")
    return {"status": "root-" + phase}


def _rotate_root(ctx, lease, snapshot, requests, peer, verify_root):
    doc = snapshot.document
    rotation = doc["rootRotation"]
    phase = rotation["phase"]
    if phase in ("creating", "key-created", "issued", "restored"):
        return {"status": "root-" + phase}
    if verify_root is None:
        raise ApplyError("The pinned root key must be independently confirmed")
    nxt = rotation["nextRoot"]
    old = rotation.get("oldRoot", ctx.trust)
    original = {CERTIFICATE_NAME: old["rootCaData"]}
    dual = {**original, CERTIFICATE_NAME + "-next": nxt["rootCaData"]}
    if phase in ("reverting", "rollback"):
        return _change_roots(ctx, lease, snapshot, peer, dual, original, "rollback")
    if phase in ("observing", "retiring"):
        if phase == "observing" and not _checked_today(requests, doc, _utc_now()):
            return {"status": "root-observing"}
        active, _ = _read_slot(ctx, doc["active"])
        verify_root(ctx.trust, active)
        return _change_roots(ctx, lease, snapshot, peer, dual, {CERTIFICATE_NAME: nxt["rootCaData"]}, "retiring")
    selected = _ApplyContext({**ctx.trust, **nxt}, ctx.token, ctx.http)
    selected.probe_target, selected.portal_target = ctx.probe_target, ctx.portal_target
    new_der, _ = _read_slot(selected, doc["candidate"], minimum_days=0 if doc["pending"] else MINIMUM_CA_DAYS)
    verify_root(selected.trust, new_der)
    if not doc["pending"]:
        expiry = datetime.fromtimestamp(ssl.cert_time_to_seconds(ctx.ssl_context().get_ca_certs()[0]["notAfter"]),
                                        timezone.utc)
        remaining = expiry - _utc_now()
        if not timedelta(0) < remaining <= timedelta(days=ROOT_RENEWAL_DAYS):
            raise ApplyError("Root rotation is outside the permitted renewal window")
    if phase in ("staged", "installing"):
        return _change_roots(ctx, lease, snapshot, peer, original, dual, "installing")
    ctx.gateway_roots = selected.gateway_roots = dual
    targets = _backend_targets(ctx, _owned_gateway(ctx))
    if targets is None:
        return {"status": "root-waiting-for-gateway"}
    return _run_apply(ctx, lease, snapshot, targets, peer, next_ctx=selected)


def require_live_active_policy(expected_trust, active, *, token, http=None):
    """Verify owned live alias and version from an independently selected control record."""
    try:
        certificate_entry(active, expected_trust["certificateVaultUrl"])
        ctx = _ApplyContext(expected_trust, token, http or AzureHttp())
        result = ctx.request("GET", ctx.ids[0], NETWORK_API)
        before = result["body"] or {}
        if (result["statusCode"] != 200 or not _same(before.get("id"), ctx.ids[0])
                or not _same(before.get("type"), "Microsoft.Network/firewallPolicies")):
            raise ApplyError("The exact active Firewall Policy could not be read")
        props = before["properties"]
        ca = props["transportSecurity"]["certificateAuthority"]
        attached = props.get("firewalls") or []
        identities = before.get("identity", {}).get("userAssignedIdentities") or {}
        if (not _healthy_policy(before) or not _same(_pin(before), active["secretId"])
                or ca.get("name") != SLOT_NAMES[active["slot"]]
                or len(attached) != 1 or not _same(attached[0].get("id"), ctx.ids[1])
                or props.get("childPolicies") or props.get("basePolicy")
                or before.get("identity", {}).get("type") != "UserAssigned"
                or len(identities) != 1 or not _same(next(iter(identities)), expected_trust["firewallIdentityResourceId"])
                or not _same(before.get("location"), expected_trust["location"])
                or any((before.get("tags") or {}).get(tag) != expected_trust[key] for tag, key in
                       (("azd-product", "productName"), ("azd-env-name", "environmentName")))):
            raise ApplyError("The live Policy does not select the active certificate slot")
    except SharedStateError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ApplyError("The active certificate could not be verified against the live Policy") from None


def apply_candidate(state, expected_trust, *, token, probe_target=None, rehearsal=None, http=None, verify_peer=None,
                    root_enabled=False, requests=None, verify_root=None):
    """Apply one staged candidate under the shared lease, without replaying unknown writes."""
    try:
        initial = validate_state(state.read().document, expected_trust)
        if initial["active"] is None or (initial["candidate"] is None and not initial.get("rootRotation")):
            return {"status": "idle"}
        target = _probe_address(probe_target, expected_trust["auditEnabled"])
        if verify_peer is None and target is None and initial.get("candidateRehearsal") is None:
            return {"status": "waiting-for-inspected-probe"}
        peer = verify_peer or (lambda context, selected, excluded: _probe_peer(context, selected, excluded, target))
        with state.lease() as lease:
            snapshot = lease.read()
            doc = validate_state(snapshot.document, expected_trust)
            if doc["active"] is None or (doc["candidate"] is None and not doc.get("rootRotation")):
                return {"status": "idle"}
            ctx = _ApplyContext(effective_trust(doc, expected_trust), token, http or AzureHttp())
            ctx.probe_target = target
            if doc.get("rootRotation"):
                if not root_enabled:
                    raise ApplyError("Root rotation is disabled while a transition is pending")
                ctx.portal_target = _probe_address((probe_target or {}).get("portal"), False, portal=True)
                if verify_peer is None:
                    if target is None or ctx.portal_target is None:
                        return {"status": "waiting-for-inspected-probe"}
                    def peer(context, selected, excluded):
                        return all(_probe_peer(context, selected, excluded, endpoint)
                                   for endpoint in (target, ctx.portal_target))
                return _rotate_root(ctx, lease, snapshot, requests, peer, verify_root)
            marker = doc.get("candidateRehearsal")
            if doc["pending"] is None and marker is not None and not rehearsal_is_current(
                expected_trust, rehearsal, marker,
            ):
                return _retire_rehearsal_candidate(ctx, lease, snapshot)
            if verify_peer is None and target is None:
                return {"status": "waiting-for-inspected-probe"}
            backends = _backend_targets(ctx)
            if backends is None:
                return {"status": "waiting-for-provision"}
            return _run_apply(ctx, lease, snapshot, backends, peer, rehearsal=rehearsal)
    except SharedStateError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        raise ApplyError("Firewall CA rotation stopped; inspect the shared receipt") from None
