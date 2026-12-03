"""Private Container Apps Job entry point for Firewall TLS inspection PKI."""
from __future__ import annotations

import sys
sys.dont_write_bytecode = True

import base64
from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from firewall_ca_shared import (
    AzureHttp, AzureRequestError, BlobState, SharedStateConflict, SharedStateError, SLOT_NAMES,
    STORAGE_AUDIENCE, VAULT_ORIGIN_PATTERN, authorization, certificate_entry, new_state,
    rehearsal_interval, rehearsal_is_current, renewal_reason, request_with_diagnostics, validate_state,
)
from firewall_ca_apply import apply_candidate, require_live_active_policy

VAULT_AUDIENCE = "https://vault.azure.net"
VAULT_API = "2025-07-01"
ROOT_KEY = "firewall-inspection-root-ca"
_VERSION = re.compile(r"[a-f0-9]{32}")
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ISSUANCE_PHASES = {"create-requested", "pending-confirmed", "signed", "merge-requested"}


class _VaultResponseError(AzureRequestError):
    """Azure returned a definite Key Vault response, rather than an unknown write outcome."""


class _VaultWriteNotSent(SharedStateError):
    """Local authorization failed before sending a Vault mutation."""


class _IncompleteCertificateAlias(SharedStateError):
    """The latest alias has a versioned certificate ID but no published certificate or PFX."""


def managed_identity_token(audience):
    if audience.rstrip("/") not in {VAULT_AUDIENCE, STORAGE_AUDIENCE.rstrip("/"),
                                    "https://management.azure.com"}:
        raise SharedStateError("Unexpected managed identity audience")
    endpoint = os.environ["IDENTITY_ENDPOINT"]
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "http" or not _local_identity_host(parsed.hostname)
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise SharedStateError("Unexpected Container Apps managed identity endpoint")
    client_id = os.environ["AZURE_CLIENT_ID"]
    if not _GUID.fullmatch(client_id):
        raise SharedStateError("A dedicated managed identity is required")
    query = urlencode({"resource": audience, "api-version": "2019-08-01", "client_id": client_id})
    code, headers, data = request_with_diagnostics(
        AzureHttp(), "identity-token", "GET", endpoint + "?" + query,
        headers={"X-IDENTITY-HEADER": os.environ["IDENTITY_HEADER"]},
    )
    if code != 200:
        raise AzureRequestError("identity-token", status=code, headers=headers)
    token = json.loads(data)["access_token"]
    authorization(token)
    return token


def _local_identity_host(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def der(value):
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def standard_base64(value):
    return base64.b64encode(der(value)).decode("ascii")


def certificate_digest(value):
    return sha256(der(value)).hexdigest()


def _subject(kind):
    return "Firewall Inspection Root CA" if kind == "root" else f"Firewall Inspection CA {kind.upper()}"


class Vault:
    def __init__(self, origin, token):
        if not isinstance(origin, str) or not VAULT_ORIGIN_PATTERN.fullmatch(origin):
            raise SharedStateError("Invalid dedicated CA vault endpoint")
        self.origin = origin
        self.token = token
        self.http = AzureHttp()

    def request(self, method, path, body=None, *, missing=False, expected=(200, 201, 202), pending_id=None):
        collection = "key" if path.startswith("keys/") else "certificate"
        action = ("pending-read" if path.endswith("/pending") else "read") if method == "GET" else (
            "merge" if path.endswith("/merge") else "create"
        )
        operation = f"vault-{collection}-{action}"
        query = {"api-version": VAULT_API}
        if pending_id is not None:
            if method != "GET" or not path.endswith("/pending") or not _REQUEST_ID.fullmatch(pending_id):
                raise SharedStateError("Provide an exact Key Vault certificate operation identifier")
            query["request_id"] = pending_id
        try:
            headers = authorization(self.token(VAULT_AUDIENCE))
        except (SharedStateError, KeyError, TypeError, ValueError) as error:
            if method != "POST":
                raise
            raise _VaultWriteNotSent("The dedicated CA vault write could not acquire authorization") from error
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, response_headers, response = request_with_diagnostics(
            self.http, operation, method, f"{self.origin}/{path}?{urlencode(query)}", headers=headers, body=payload,
        )
        if status == 404 and missing:
            return None
        if status not in expected:
            raise _VaultResponseError(operation, status=status, headers=response_headers)
        content = json.loads(response)
        if not isinstance(content, dict):
            raise SharedStateError("Unexpected Key Vault response")
        return content

    def version(self, uri, collection, name):
        origin = f"{self.origin}/{collection}/{name}/"
        if not isinstance(uri, str) or not uri.startswith(origin) or not _VERSION.fullmatch(uri[len(origin):]):
            raise SharedStateError("Key Vault returned an unexpected versioned CA identifier")
        return uri[len(origin):]

    def certificate(self, slot, *, version=None, missing=False):
        name = SLOT_NAMES[slot]
        path = f"certificates/{name}" + (f"/{version}" if version else "")
        info = self.request("GET", path, missing=missing)
        if info is None:
            return None
        selected = self.version(info.get("id"), "certificates", name)
        if version is None and "sid" not in info and info.get("cer") in (None, ""):
            raise _IncompleteCertificateAlias("The latest Key Vault certificate does not have a published PFX yet")
        secret_version = self.version(info.get("sid"), "secrets", name)
        attributes = info.get("attributes")
        if (selected != secret_version or (version and selected != version)
                or not isinstance(info.get("cer"), str) or not info["cer"]
                or not isinstance(attributes, dict) or attributes.get("enabled") is not True):
            raise SharedStateError("Key Vault certificate and PFX version do not match")
        return info

    def pinned_certificate(self, entry):
        entry = certificate_entry(entry, self.origin)
        version = self.version(entry["secretId"], "secrets", SLOT_NAMES[entry["slot"]])
        info = self.certificate(entry["slot"], version=version)
        if _entry(entry["slot"], info) != entry:
            raise SharedStateError("The certificate fingerprint differs from the control record")
        return info


def _entry(slot, info):
    return {"slot": slot, "secretId": info["sid"], "certificateSha256": certificate_digest(info["cer"])}


def _crypto(mode, payload, token=None):
    script = Path(__file__).with_name("firewall_ca_crypto.ps1")
    if not script.exists():
        script = Path(__file__).resolve().parents[1] / "setup" / script.name
    environment = {key: value for key, value in os.environ.items()
                   if key not in {"IDENTITY_HEADER", "EGAKUMI_FIREWALL_CA_VAULT_TOKEN"}}
    if token is not None:
        environment["EGAKUMI_FIREWALL_CA_VAULT_TOKEN"] = token
    result = subprocess.run(
        ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script), mode],
        input=json.dumps(payload), text=True, capture_output=True, env=environment, timeout=90,
    )
    if result.returncode != 0:
        raise SharedStateError("Firewall CA cryptographic operation or profile verification failed")
    return json.loads(result.stdout)


def _signing_key(root, trust, *, create=False):
    key_uri = trust.get("rootKeyId")
    key_type = trust["rootKeyType"]
    version = root.version(key_uri, "keys", ROOT_KEY) if key_uri else None
    if not create and not version:
        raise SharedStateError("The initial root key version has not been pinned")
    bundle = root.request("GET", f"keys/{ROOT_KEY}" + (f"/{version}" if version else ""),
                          missing=create and not version)
    if bundle is None:
        bundle = root.request("POST", f"keys/{ROOT_KEY}/create", {
            "kty": key_type, "key_size": 4096, "key_ops": ["sign"],
            "attributes": {"enabled": True, "exportable": False},
        })
    key = bundle["key"]
    root.version(key["kid"], "keys", ROOT_KEY)
    if ((key_uri and key["kid"] != key_uri) or key["kty"] != key_type or set(key["key_ops"]) != {"sign"}
            or bundle["attributes"].get("enabled") is not True
            or bundle["attributes"].get("exportable", False) or bundle.get("release_policy")
            or len(der(key["n"])) != 512):
        raise SharedStateError("Invalid or exportable root signing key")
    return {"keyId": key["kid"], "modulus": key["n"], "exponent": key["e"]}


def _intermediate_policy(slot):
    return {
        "issuer": {"name": "Unknown"},
        "key_props": {"exportable": True, "kty": "RSA", "key_size": 4096, "reuse_key": False},
        "secret_props": {"contentType": "application/x-pkcs12"},
        "x509_props": {"subject": "CN=" + _subject(slot), "validity_months": 24},
    }


def _verify_slot_policy(vault, path, expected):
    actual = vault.request("GET", f"{path}/policy")
    for section, values in expected.items():
        if any(actual[section].get(name) != value for name, value in values.items()):
            raise SharedStateError("The intermediate issuance policy differs from the selected CA profile")


def _request_details(request, active):
    expected_slot = "a" if not active or active["slot"] == "b" else "b"
    fields = {"id", "slot", "activeSecretId"}
    if (not isinstance(request, dict) or set(request) not in (fields, fields | {"rehearsal"})
            or not isinstance(request["id"], str) or not _REQUEST_ID.fullmatch(request["id"])
            or request["slot"] != expected_slot
            or request["activeSecretId"] != (active["secretId"] if active else None)
            or ("rehearsal" in request and (not active or not isinstance(request["rehearsal"], dict)
                                          or not request["rehearsal"]))):
        raise SharedStateError("The renewal request does not select the inactive slot")
    return expected_slot


def _request_for(active, *, rehearsal=None):
    slot = "a" if not active or active["slot"] == "b" else "b"
    request = {"id": uuid4().hex, "slot": slot, "activeSecretId": active["secretId"] if active else None}
    return {**request, "rehearsal": rehearsal} if rehearsal else request


def _request_eligible(request, reason, trust, rehearsal):
    marker = request.get("rehearsal")
    if marker is None:
        return reason == "expiry"
    return reason in {"expiry", "rehearsal"} and rehearsal_is_current(trust, rehearsal, marker)


def schedule(state, requests, trust, vault, *, now, rehearsal=None):
    rehearsal_interval(trust, rehearsal)
    document = validate_state(state.read().document, trust)
    active = document["active"]
    if not active:
        raise SharedStateError("The active Firewall CA has not been confirmed")
    if any(document[key] for key in ("request", "candidate", "pending", "issuance")):
        return "renewal-in-progress"
    reason = renewal_reason(document, vault.pinned_certificate(active)["attributes"], trust,
                            rehearsal=rehearsal, now=now)
    if reason is None:
        return "not-due"
    request = _request_for(active, rehearsal=rehearsal if reason == "rehearsal" else None)
    try:
        requests.initialize(request)
    except SharedStateConflict:
        with requests.lease() as lease:
            current = lease.read()
            if (current.document.get("activeSecretId") == active["secretId"]
                    and current.document.get("id") != document.get("lastRequestId")
                    and _request_eligible(current.document, reason, trust, rehearsal)):
                return "renewal-queued"
            lease.replace(current, request)
    return "renewal-requested"


def check_root_expiry(public_root):
    # Allow time for root trust distribution, even when the current intermediate is healthy.
    result = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout",
                             "-checkend", str(485 * 24 * 60 * 60)],
                            input=der(public_root), capture_output=True, timeout=30)
    if result.returncode:
        print("Firewall CA root expires within 485 days or could not be parsed.")
    return result.returncode == 0


def _pending_operation(vault, path, operation, *, expected_id=None):
    if not isinstance(operation, dict):
        raise SharedStateError("The pinned Key Vault certificate operation could not be read")
    operation_id = operation.get("request_id")
    if (not isinstance(operation_id, str) or not _REQUEST_ID.fullmatch(operation_id)
            or (expected_id is not None and operation_id != expected_id)
            or operation.get("id") != f"{vault.origin}/{path}/pending"
            or operation.get("issuer", {}).get("name") != "Unknown"
            or operation.get("cancellation_requested", False) is not False):
        raise SharedStateError("Key Vault returned a different or canceled pending certificate operation")
    return operation_id


def _read_pending_csr(vault, path, issuance, *, phase, clock_sleep):
    operation_id = issuance["pendingId"]
    for poll in range(20):
        operation = vault.request("GET", f"{path}/pending", missing=True, pending_id=operation_id)
        _pending_operation(vault, path, operation, expected_id=operation_id)
        status = str(operation.get("status", "")).casefold()
        csr = operation.get("csr")
        if status == phase and isinstance(csr, str) and csr:
            encoded = standard_base64(csr)
            digest = sha256(der(encoded)).hexdigest()
            if issuance["csrSha256"] is not None and digest != issuance["csrSha256"]:
                raise SharedStateError("The exact Key Vault pending CSR changed")
            return encoded, digest
        if status not in {"inprogress", phase}:
            raise SharedStateError("The pinned certificate operation reached an unexpected status")
        if poll < 19:
            clock_sleep(3)
    raise SharedStateError("The pinned Key Vault certificate operation has not reached the expected status")


def _issuance_receipt(lease, snapshot, **details):
    issuance = {**(snapshot.document["issuance"] or {}), **details}
    return lease.replace(snapshot, {**snapshot.document, "issuance": issuance})


def _check_issuance(document, issuance, slot, expected_prior):
    if (not isinstance(issuance, dict) or issuance.get("requestId") != document["request"]["id"]
            or issuance.get("slot") != slot or issuance.get("priorSecretId") != expected_prior
            or issuance.get("phase") not in _ISSUANCE_PHASES):
        raise SharedStateError("The intermediate issuance journal does not match the request")
    phase = issuance["phase"]
    if phase == "create-requested":
        # A generic pending GET cannot establish who submitted a lost Create.
        raise SharedStateError("The Key Vault create response is unconfirmed; inspect its protected issuance record")
    if not isinstance(issuance.get("pendingId"), str) or not _REQUEST_ID.fullmatch(issuance["pendingId"]):
        raise SharedStateError("The issuance journal has no pinned Key Vault operation")
    digest = issuance.get("csrSha256")
    if ((digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)))
            or (phase in {"signed", "merge-requested"} and
                (not digest or not isinstance(issuance.get("publicCertificate"), str)
                 or not issuance["publicCertificate"]))):
        raise SharedStateError("The issuance journal has no exact signed CSR identity")


def _check_issuance_version(issuance, expected_prior, recent):
    recent_id = recent["sid"] if recent else None
    if recent_id != expected_prior and (
        issuance["phase"] != "merge-requested" or not recent
        or certificate_digest(recent["cer"]) != certificate_digest(issuance["publicCertificate"])
    ):
        raise SharedStateError("The inactive slot has an unrecognized certificate version")


def _inactive_certificate(vault, slot, prior, issuance, *, clock_sleep):
    try:
        return vault.certificate(slot, missing=True)
    except _IncompleteCertificateAlias:
        if issuance is None or issuance["phase"] not in {"pending-confirmed", "signed"}:
            raise
        path = f"certificates/{SLOT_NAMES[slot]}"
        _, digest = _read_pending_csr(vault, path, issuance, phase="inprogress", clock_sleep=clock_sleep)
        # The current alias must still refer to the journaled operation. The
        # request-ID lookup alone can also return an older operation.
        current = vault.request("GET", f"{path}/pending", missing=True)
        _pending_operation(vault, path, current, expected_id=issuance["pendingId"])
        csr = current.get("csr")
        if (str(current.get("status", "")).casefold() != "inprogress"
                or not isinstance(csr, str) or not csr or certificate_digest(csr) != digest):
            raise SharedStateError("The current pending CSR does not match its protected journal")
        return vault.pinned_certificate(prior) if prior is not None else None


def _check_inactive_version(vault, slot, expected, *, prior=None, issuance=None, clock_sleep=time.sleep):
    latest = _inactive_certificate(vault, slot, prior, issuance, clock_sleep=clock_sleep)
    if (latest["sid"] if latest else None) != expected:
        raise SharedStateError("The inactive slot changed before the selected Key Vault operation")


def _publish_slot(lease, snapshot, trust, root, vault, slot, *, verify_policy, clock_sleep):
    document = snapshot.document
    active = document["active"]
    path = f"certificates/{SLOT_NAMES[slot]}"
    profile = _intermediate_policy(slot)
    prior = document.get("slots", {}).get(slot)
    expected_prior = certificate_entry(prior, vault.origin)["secretId"] if prior else None
    issuance = document["issuance"]
    if issuance is not None:
        _check_issuance(document, issuance, slot, expected_prior)
    recent = _inactive_certificate(vault, slot, prior, issuance, clock_sleep=clock_sleep)
    if issuance is None:
        if (recent["sid"] if recent else None) != expected_prior:
            raise SharedStateError("Latest inactive certificate is not the recorded prior version")
        previous_op = vault.request("GET", f"{path}/pending", missing=True)
        previous_id = None
        if previous_op is not None:
            previous_id = _pending_operation(vault, path, previous_op)
            if not recent or str(previous_op.get("status", "")).casefold() != "completed":
                raise SharedStateError("The inactive slot already has an unowned pending certificate operation")
        if active:
            verify_policy(trust, active)
        _check_inactive_version(vault, slot, expected_prior)
        lease.verify_held()
        snapshot = _issuance_receipt(
            lease, snapshot, requestId=document["request"]["id"], slot=slot, priorSecretId=expected_prior,
            phase="create-requested", pendingId=None, csrSha256=None, publicCertificate=None, mergedSecretId=None,
        )
        try:
            operation = vault.request("POST", f"{path}/create", {"policy": profile}, expected=(202,))
        except (_VaultWriteNotSent, _VaultResponseError) as error:
            if isinstance(error, _VaultWriteNotSent) or error.status in {401, 403, 429}:
                lease.replace(snapshot, {**snapshot.document, "issuance": None})
            raise
        pending_id = _pending_operation(vault, path, operation)
        if pending_id == previous_id or str(operation.get("status", "")).casefold() != "inprogress":
            raise SharedStateError("Key Vault did not confirm a new pending certificate operation")
        csr = operation.get("csr")
        csr_sha = sha256(der(csr)).hexdigest() if isinstance(csr, str) and csr else None
        snapshot = _issuance_receipt(
            lease, snapshot, phase="pending-confirmed", pendingId=pending_id, csrSha256=csr_sha,
        )
        issuance = snapshot.document["issuance"]
        _check_issuance(snapshot.document, issuance, slot, expected_prior)
    _check_issuance_version(issuance, expected_prior, recent)
    if issuance["phase"] == "pending-confirmed":
        _, csr_sha = _read_pending_csr(vault, path, issuance, phase="inprogress", clock_sleep=clock_sleep)
        if issuance["csrSha256"] is None:
            snapshot = _issuance_receipt(lease, snapshot, csrSha256=csr_sha)
            issuance = snapshot.document["issuance"]
        _verify_slot_policy(vault, path, profile)
        key = _signing_key(root, trust)
        csr, _ = _read_pending_csr(vault, path, issuance, phase="inprogress", clock_sleep=clock_sleep)
        lease.verify_held()
        signed = standard_base64(_crypto("intermediate", {
            **key, "rootCertificate": trust["rootCaData"], "commonName": _subject(slot), "csr": csr,
        }, root.token(VAULT_AUDIENCE))["certificate"])
        snapshot = _issuance_receipt(lease, snapshot, phase="signed", publicCertificate=signed)
        issuance = snapshot.document["issuance"]
    signed = issuance["publicCertificate"]
    if issuance["phase"] == "signed":
        csr, _ = _read_pending_csr(vault, path, issuance, phase="inprogress", clock_sleep=clock_sleep)
        _crypto("verify", {"rootCertificate": trust["rootCaData"], "certificate": signed,
                           "commonName": _subject(slot), "csr": csr})
        _verify_slot_policy(vault, path, profile)
        if active:
            verify_policy(trust, active)
        _read_pending_csr(vault, path, issuance, phase="inprogress", clock_sleep=clock_sleep)
        _check_inactive_version(vault, slot, expected_prior, prior=prior, issuance=issuance,
                                clock_sleep=clock_sleep)
        lease.verify_held()
        snapshot = _issuance_receipt(lease, snapshot, phase="merge-requested")
        issuance = snapshot.document["issuance"]
        try:
            merged = vault.request("POST", f"{path}/pending/merge", {"x5c": [signed]}, expected=(201,))
        except (_VaultWriteNotSent, _VaultResponseError) as error:
            if isinstance(error, _VaultWriteNotSent) or error.status in {401, 403, 429}:
                _issuance_receipt(lease, snapshot, phase="signed")
            raise
        result = certificate_entry(_entry(slot, merged), vault.origin)
        if (result["certificateSha256"] != certificate_digest(signed)
                or result["secretId"] == expected_prior
                or merged.get("id") != result["secretId"].replace("/secrets/", "/certificates/")):
            raise SharedStateError("Key Vault did not return the exact signed certificate version")
        snapshot = _issuance_receipt(lease, snapshot, mergedSecretId=result["secretId"])
        issuance = snapshot.document["issuance"]

    # A Merge receipt is written before the POST. On resume, only inspect the
    # pinned completed operation and its published result, even if latest is stale.
    csr, _ = _read_pending_csr(vault, path, issuance, phase="completed", clock_sleep=clock_sleep)
    latest = vault.certificate(slot, missing=True)
    if not latest:
        raise SharedStateError("The pinned completed operation has no visible certificate yet")
    entry = certificate_entry(_entry(slot, latest), vault.origin)
    if (entry["certificateSha256"] != certificate_digest(signed) or entry["secretId"] == expected_prior
            or (issuance["mergedSecretId"] is not None and entry["secretId"] != issuance["mergedSecretId"])
            or (active and entry["certificateSha256"] == active["certificateSha256"])):
        raise SharedStateError("Latest certificate differs from the exact completed Key Vault operation")
    _crypto("verify", {"rootCertificate": trust["rootCaData"], "certificate": signed,
                       "commonName": _subject(slot), "csr": csr})
    return snapshot, entry


def issue(state, trust, root, vault, *, now, rehearsal=None, first_run=False, requests=None,
          verify_policy=None, clock_sleep=time.sleep):
    rehearsal_interval(trust, rehearsal)
    with state.lease() as lease:
        snapshot = lease.read()
        document = validate_state(snapshot.document, trust)
        active = document["active"]
        if document["candidate"] or document["pending"]:
            return False
        if first_run != (active is None):
            return False
        if active:
            request = document["request"]
            if not request:
                queued = requests.read(missing_ok=True)
                if (not queued or queued.document.get("id") == document.get("lastRequestId")
                        or queued.document.get("activeSecretId") != active["secretId"]):
                    return False
                request = queued.document
            _request_details(request, active)
            exact = vault.pinned_certificate(active)
            # Once a Key Vault operation is recorded, finish only that exact
            # issuance. A disabled rehearsal can no longer start a Create.
            if document["issuance"] is None:
                reason = renewal_reason(document, exact["attributes"], trust, rehearsal=rehearsal, now=now)
                if not _request_eligible(request, reason, trust, rehearsal):
                    if document["request"] and request.get("rehearsal") is not None:
                        lease.replace(snapshot, {**document, "request": None})
                    return False
            if not document["request"]:
                document = {**document, "request": request}
                snapshot = lease.replace(snapshot, document)
            verify_policy(trust, active)
            if _entry(active["slot"], vault.certificate(active["slot"])) != active:
                raise SharedStateError("Stop issuance because active slot latest differs from the deployed pin")
        if not document["request"]:
            return False
        slot = _request_details(document["request"], active)
        marker = document["request"].get("rehearsal")

        snapshot, entry = _publish_slot(lease, snapshot, trust, root, vault, slot,
                                        verify_policy=verify_policy, clock_sleep=clock_sleep)
        document = snapshot.document
        lease.replace(snapshot, {**document, "issuance": None, "request": None,
                                "slots": {**document.get("slots", {}), slot: entry},
                                "lastRequestId": document["request"]["id"],
                                "active": entry if first_run else active,
                                "candidate": None if first_run else entry,
                                "candidateRehearsal": marker})
        return True


def _bootstrap_ready(state, root, vault, *, clock_sleep):
    for attempt in range(30):
        try:
            snapshot = state.read(missing_ok=True)
            if snapshot is None:
                root.request("GET", f"keys/{ROOT_KEY}", missing=True, expected=(200,))
                vault.certificate("a", missing=True)
            return snapshot
        except AzureRequestError as error:
            if error.status not in {401, 403} or attempt == 29:
                raise
            clock_sleep(10)


def bootstrap(state, seed, root, vault, *, now, clock_sleep=time.sleep):
    snapshot = _bootstrap_ready(state, root, vault, clock_sleep=clock_sleep)
    if snapshot is None:
        key = _signing_key(root, seed, create=True)
        public_root = standard_base64(_crypto("root", {
            **key, "commonName": _subject("root"),
        }, root.token(VAULT_AUDIENCE))["certificate"])
        trust = {**seed, "rootCaData": public_root, "rootSha256": certificate_digest(public_root),
                 "rootKeyId": key["keyId"]}
        try:
            state.initialize({**new_state(trust), "request": _request_for(None)})
        except SharedStateConflict:
            pass
        snapshot = state.read()
    trust = snapshot.document.get("trust", {})
    if (any(trust.get(name) != value for name, value in seed.items())
            or certificate_digest(trust["rootCaData"]) != trust["rootSha256"]
            or set(trust) != {*seed, "rootCaData", "rootSha256", "rootKeyId"}):
        raise SharedStateError("The bootstrap control record has different selected ownership or root data")
    validate_state(snapshot.document, trust)
    issue(state, trust, root, vault, now=now, first_run=True, clock_sleep=clock_sleep)
    document = validate_state(state.read().document, trust)
    active = document["active"]
    if not active or active["slot"] != "a" or document["candidate"] or document["pending"]:
        raise SharedStateError("The initial Firewall CA in slot A was not confirmed")
    expected = vault.pinned_certificate(active)
    if _entry("a", vault.certificate("a")) != active:
        raise SharedStateError("The initial A slot was changed during bootstrap")
    key = _signing_key(root, trust)
    _crypto("verify", {"rootCertificate": trust["rootCaData"], "certificate": standard_base64(expected["cer"]),
                       "commonName": _subject("a"),
                       "rootKey": {parameter: key[parameter] for parameter in ("modulus", "exponent")}})
    return {"trust": trust, "active": active}


def publish_bootstrap_receipt(trust, nonce, result, *, http=None, token=managed_identity_token):
    resource_id = os.environ["EGAKUMI_CA_RECEIPT_ID"]
    scope = f"/subscriptions/{trust['subscriptionId']}/resourceGroups/rg-{trust['environmentName']}-{trust['productName']}-svc"
    expected = scope + "/providers/Microsoft.Resources/deployments/firewall-ca-initial-reference"
    if resource_id.casefold() != expected.casefold() or not _REQUEST_ID.fullmatch(nonce):
        raise SharedStateError("Unexpected initial Firewall CA ARM receipt scope")
    origin = "https://management.azure.com"
    url = f"{origin}{resource_id}?api-version=2022-09-01"
    transport = http or AzureHttp()
    headers = authorization(token(origin))
    status, response_headers, stored = request_with_diagnostics(
        transport, "bootstrap-receipt-read", "GET", url, headers=headers,
    )
    if status != 200:
        raise AzureRequestError("bootstrap-receipt-read", status=status, headers=response_headers)
    deployed = json.loads(stored)["properties"]
    previous = deployed["outputs"]["reference"]["value"]
    output = {"bootstrapNonce": nonce, **result}
    if deployed["provisioningState"] == "Succeeded" and previous == output:
        return
    if deployed["provisioningState"] != "Succeeded" or previous != {"bootstrapNonce": nonce}:
        raise SharedStateError("The selected initial Firewall CA ARM receipt has changed")
    body = {"properties": {"mode": "Incremental", "template": {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "resources": [],
        "outputs": {"reference": {"type": "object", "value": output}},
    }}}
    status, response_headers, _ = request_with_diagnostics(
        transport, "bootstrap-receipt-write", "PUT", url,
        headers={**headers, "Content-Type": "application/json"}, body=json.dumps(body).encode("utf-8"),
    )
    if status not in (200, 201, 202):
        raise AzureRequestError("bootstrap-receipt-write", status=status, headers=response_headers)


def main():
    mode, = sys.argv[1:]
    trust = json.loads(os.environ["EGAKUMI_CA_TRUST_JSON"])
    if trust.get("slotNames") != SLOT_NAMES:
        raise SharedStateError("Only the two fixed Firewall CA names are allowed")
    state = BlobState(os.environ["EGAKUMI_CA_STATE_URL"], token=lambda: managed_identity_token(STORAGE_AUDIENCE))
    vault = Vault(trust["certificateVaultUrl"], managed_identity_token)
    now = datetime.now(timezone.utc)
    if mode == "bootstrap":
        root = Vault(trust["rootVaultUrl"], managed_identity_token)
        output = bootstrap(state, trust, root, vault, now=now)
        publish_bootstrap_receipt(trust, os.environ["EGAKUMI_CA_BOOTSTRAP_NONCE"], output)
        print(json.dumps({"initialReceipt": "submitted"}))
    elif mode == "scheduler":
        rehearsal = json.loads(os.environ.get("EGAKUMI_CA_REHEARSAL_JSON", "{}"))
        requests = BlobState(os.environ["EGAKUMI_CA_REQUEST_URL"], token=lambda: managed_identity_token(STORAGE_AUDIENCE))
        root_healthy = check_root_expiry(trust["rootCaData"])
        outcome = schedule(state, requests, trust, vault, now=now, rehearsal=rehearsal)
        print(json.dumps({"renewalCheck": outcome}))
        if root_healthy:
            print(f"certificate-maintenance:firewall-ca-{outcome}")
    elif mode == "issuer":
        rehearsal = json.loads(os.environ.get("EGAKUMI_CA_REHEARSAL_JSON", "{}"))
        requests = BlobState(os.environ["EGAKUMI_CA_REQUEST_URL"], token=lambda: managed_identity_token(STORAGE_AUDIENCE))
        root = Vault(trust["rootVaultUrl"], managed_identity_token)
        issued = issue(state, trust, root, vault, now=now, requests=requests, rehearsal=rehearsal,
                       verify_policy=lambda pinned, active: require_live_active_policy(
                           pinned, active, token=managed_identity_token))
        print(json.dumps({"candidateIssued": issued}))
        if issued:
            print("certificate-maintenance:firewall-ca-candidate-issued")
    elif mode == "applier":
        rehearsal = json.loads(os.environ.get("EGAKUMI_CA_REHEARSAL_JSON", "{}"))
        probe = json.loads(os.environ.get("EGAKUMI_CA_PROBE_JSON", "null"))
        result = apply_candidate(state, trust, token=managed_identity_token, probe_target=probe, rehearsal=rehearsal)
        print(json.dumps(result))
        if result["status"] == "rotated":
            print("certificate-maintenance:firewall-ca-rotation-verified")
    else:
        raise SharedStateError("Unknown Firewall CA Job mode")


def run_worker():
    try:
        main()
    except SharedStateConflict:
        print("Firewall CA state is busy. A later execution will recheck it.")
    except (SharedStateError, ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as error:
        modes = ("bootstrap", "scheduler", "issuer", "applier")
        mode = sys.argv[1] if len(sys.argv) == 2 and sys.argv[1] in modes else "invalid"
        failure = error.__cause__ if isinstance(error, _VaultWriteNotSent) else error
        details = failure.diagnostics() if isinstance(failure, AzureRequestError) else {"operation": "job"}
        print("Firewall CA execution failed. " + json.dumps({"mode": mode, **details}), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run_worker())
