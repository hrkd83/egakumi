"""Azure Blob coordination for the Firewall inspection CA control record."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from http.client import IncompleteRead
import base64
import hashlib
import json
import re
import socket
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


STORAGE_API = "2023-11-03"
STORAGE_AUDIENCE = "https://storage.azure.com/"
MAX_SHARED_BYTES = 128 * 1024
MAX_OBSERVATION_BYTES = 4 * 1024 * 1024
MAX_ERROR_BYTES = 4096
LEASE_SECONDS = 60
RENEW_SECONDS = 20
SLOT_NAMES = {"a": "firewall-inspection-ca-a", "b": "firewall-inspection-ca-b"}
RENEWAL_WINDOW_DAYS = 90
REHEARSAL_INTERVAL_DAYS = {"dev": 3, "stg": 7}
VAULT_ORIGIN_PATTERN = re.compile(re.escape("https://") + r"[a-z0-9][a-z0-9-]{1,22}[a-z0-9]\.vault\.azure\.net")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_BLOB_URL = re.compile(
    re.escape("https://") + r"[a-z0-9]{3,24}\.blob\.core\.windows\.net/"
    r"(?P<container>[a-z0-9][a-z0-9-]{1,61}[a-z0-9])/"
    r"(?P<blob>[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}(?:/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127})*)"
)
_ETAG = re.compile(r'"[A-Za-z0-9._:-]{1,127}"')
_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_AZURE_ERROR_CODES = frozenset({
    "AuthenticationFailed", "AuthorizationFailure", "AuthorizationPermissionMismatch",
    "AuthorizationServiceMismatch", "AuthorizationSourceIPMismatch", "AuthorizationResourceTypeMismatch",
    "AuthorizationFailed", "DenyAssignmentAuthorizationFailed", "LinkedAuthorizationFailed",
    "KeyBasedAuthenticationNotPermitted", "PublicNetworkAccessDisabled", "Forbidden", "ForbiddenByConnection",
    "ForbiddenByFirewall", "IpAuthorizationError", "InvalidAuthenticationInfo", "InvalidAuthenticationToken",
    "InvalidAudience", "InvalidHeaderValue", "InsufficientAccountPermissions",
    "NoAuthenticationInformation", "BlobNotFound", "ContainerNotFound", "ResourceNotFound",
    "LeaseAlreadyPresent", "LeaseIdMismatchWithBlobOperation", "ConditionNotMet", "ServerBusy",
    "TooManyRequests", "RequestDisallowedByPolicy", "InsufficientDelegatedPermissions",
})


def _azure_error_code(headers):
    candidate = (headers or {}).get("x-ms-error-code")
    return candidate if isinstance(candidate, str) and candidate in _AZURE_ERROR_CODES else None


def _error_headers(error):
    headers = {key.lower(): value for key, value in (error.headers or {}).items()}
    if _azure_error_code(headers):
        return headers
    if headers.get("content-type", "").partition(";")[0].strip().casefold() != "application/json":
        return headers
    try:
        payload = error.read(MAX_ERROR_BYTES + 1)
        if len(payload) > MAX_ERROR_BYTES:
            return headers
        detail = json.loads(payload).get("error", {})
        for entry in (detail.get("innererror"), detail.get("innerError"), detail):
            code = entry.get("code") if isinstance(entry, dict) else None
            if isinstance(code, str) and code in _AZURE_ERROR_CODES:
                return {**headers, "x-ms-error-code": code}
    except (OSError, IncompleteRead, ValueError, AttributeError):
        # The status is still useful when Azure did not return a usable error code.
        pass
    return headers


class SharedStateError(RuntimeError):
    """The shared control record or lease could not be verified."""


class SharedStateSizeError(SharedStateError):
    """A bounded response or serialized state exceeded its byte limit."""


class SharedStateConflict(SharedStateError):
    """An existing record, Blob lease, or stale ETag blocked an operation."""


class AzureRequestError(SharedStateError):
    """Keep only fields safe to emit from a failed Azure operation."""

    def __init__(self, operation, *, status=None, headers=None, transport=None):
        self.operation = operation
        self.status = status if type(status) is int and 100 <= status <= 599 else None
        self.azure_error_code = _azure_error_code(headers)
        self.transport = transport
        super().__init__(f"Azure operation failed (HTTP {self.status})" if self.status else "Azure operation failed")

    def diagnostics(self):
        fields = {"operation": self.operation, "httpStatus": self.status,
                  "azureErrorCode": self.azure_error_code, "transport": self.transport}
        return {key: value for key, value in fields.items() if value is not None}


class _AzureTransportError(SharedStateError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("The Azure request outcome could not be confirmed")


def request_with_diagnostics(http, operation, method, url, **options):
    try:
        return http.request(method, url, **options)
    except _AzureTransportError as error:
        raise AzureRequestError(operation, transport=error.reason) from None


@dataclass(frozen=True)
class Snapshot:
    document: dict
    etag: str


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class AzureHttp:
    """Return bounded server responses without forwarding authentication or emitting body data."""

    def __init__(self):
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def request(self, method, url, *, headers, body=None, timeout=25, limit=MAX_SHARED_BYTES):
        request = Request(url, method=method, headers=headers, data=body)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                payload = response.read(limit + 1)
                if len(payload) > limit:
                    raise SharedStateSizeError("The Azure response exceeds the control record size limit")
                return response.status, {key.lower(): value for key, value in response.headers.items()}, payload
        except HTTPError as error:
            try:
                return error.code, _error_headers(error), b""
            finally:
                error.close()
        except (OSError, URLError, IncompleteRead) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, socket.gaierror):
                kind = "dns"
            elif isinstance(reason, ssl.SSLError):
                kind = "tls"
            elif isinstance(reason, TimeoutError):
                kind = "timeout"
            else:
                kind = "io"
            raise _AzureTransportError(kind) from None


def authorization(token):
    if not isinstance(token, str) or len(token) > 32768 or not _TOKEN.fullmatch(token):
        raise SharedStateError("The selected identity did not provide a usable bearer token")
    return {"Authorization": "Bearer " + token}


def _etag(value):
    if not isinstance(value, str) or not _ETAG.fullmatch(value):
        raise SharedStateError("Blob Storage did not return a usable ETag")
    return value


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SharedStateError("The shared control record contains duplicate fields")
    return result


def _document(payload):
    try:
        data = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (ValueError, UnicodeError):
        raise SharedStateError("The shared control record is invalid JSON") from None
    if not isinstance(data, dict):
        raise SharedStateError("The shared control record must be a JSON object")
    return data


def _invalid_constant(_value):
    raise ValueError()


def certificate_entry(entry, vault_url):
    """Validate public metadata for exactly one versioned secret in a dedicated A/B slot."""
    if not isinstance(entry, dict) or set(entry) != {"slot", "secretId", "certificateSha256"}:
        raise SharedStateError("The Firewall CA certificate metadata has an invalid shape")
    slot = entry["slot"]
    secret_id = entry["secretId"]
    digest = entry["certificateSha256"]
    if (not isinstance(slot, str) or slot not in SLOT_NAMES or not isinstance(secret_id, str)
            or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
            or not isinstance(vault_url, str) or not VAULT_ORIGIN_PATTERN.fullmatch(vault_url.rstrip("/"))
            or not re.fullmatch(re.escape(f"{vault_url.rstrip('/')}/secrets/{SLOT_NAMES[slot]}/")
                                + r"[a-f0-9]{32}", secret_id)):
        raise SharedStateError("The Firewall CA certificate is not an exact, selected Key Vault slot version")
    return entry


def new_state(expected_trust):
    """Create the initial control record from independently selected bootstrap metadata."""
    return {"schema": 1, "trust": expected_trust, "active": None, "previous": None, "candidate": None,
            "candidateRehearsal": None, "pending": None, "request": None, "issuance": None}


ROOT_FIELDS = ("rootCaData", "rootKeyId", "rootSha256")
INTERMEDIATE_DAYS = 730
ROOT_RENEWAL_DAYS = INTERMEDIATE_DAYS + 180
ROOT_WARNING_DAYS = INTERMEDIATE_DAYS + 120
ROOT_CRITICAL_DAYS = INTERMEDIATE_DAYS + 60
ROOT_OVERLAP = timedelta(days=1)


def _root_pin(bootstrap, pin):
    """Only allow a new version of the same non-exportable signing key."""
    vault = bootstrap.get("rootVaultUrl")
    if (not isinstance(vault, str) or not VAULT_ORIGIN_PATTERN.fullmatch(vault)
            or not isinstance(pin, str) or not re.fullmatch(
                re.escape(vault + "/keys/firewall-inspection-root-ca/") + "[a-f0-9]{32}", pin)):
        raise SharedStateError("The root version does not belong to the configured signing key")


def root_metadata(bootstrap, metadata):
    if not isinstance(metadata, dict) or set(metadata) != set(ROOT_FIELDS):
        raise SharedStateError("Invalid public root metadata")
    _root_pin(bootstrap, metadata["rootKeyId"])
    try:
        der = base64.b64decode(metadata["rootCaData"], validate=True)
    except (TypeError, ValueError):
        raise SharedStateError("Invalid public root encoding") from None
    if (not der or len(der) > 16384 or base64.b64encode(der).decode() != metadata["rootCaData"]
            or hashlib.sha256(der).hexdigest() != metadata["rootSha256"]):
        raise SharedStateError("The root differs from the recorded fingerprint")
    return metadata


def effective_trust(document, bootstrap_trust):
    """Retain the initial ownership record. Only the active public root may change."""
    if document.get("trust") != bootstrap_trust:
        raise SharedStateError("The original trust record changed")
    if "activeRoot" not in document:
        return bootstrap_trust
    return {**bootstrap_trust, **root_metadata(bootstrap_trust, document["activeRoot"])}


def rotation_time(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        raise SharedStateError("Invalid root rotation timestamp") from None
    if result.utcoffset() != timedelta(0):
        raise SharedStateError("The root rotation timestamp must be in UTC")
    return result


def _check_rotation(document, bootstrap):
    current = effective_trust(document, bootstrap)
    rotation = document.get("rootRotation")
    if rotation is None:
        return
    if not document.get("active") or not isinstance(rotation, dict):
        raise SharedStateError("A root rotation needs an active CA")
    phase = rotation.get("phase")
    if phase not in ("creating", "key-created", "issued", "staged", "installing", "trusted",
                     "observing", "retiring", "reverting", "restored", "rollback"):
        raise SharedStateError("Unknown root rotation phase")
    started = rotation_time(rotation.get("startedAt"))
    switched = phase in ("observing", "retiring")
    fields = {"phase", "startedAt"}
    if phase != "creating":
        fields.add("keyId")
        _root_pin(bootstrap, rotation.get("keyId"))
        if not switched and rotation["keyId"] == current["rootKeyId"]:
            raise SharedStateError("Root renewal requires a fresh key version")
    if phase not in ("creating", "key-created"):
        fields.add("nextRoot")
        nxt = root_metadata(bootstrap, rotation.get("nextRoot"))
        if nxt["rootKeyId"] != rotation["keyId"]:
            raise SharedStateError("The new root was not issued for the recorded version")
        if switched:
            fields.update(("oldRoot", "switchedAt"))
            old = root_metadata(bootstrap, rotation.get("oldRoot"))
            if document.get("activeRoot") != nxt or rotation_time(rotation.get("switchedAt")) < started:
                raise SharedStateError("Root activation was not confirmed")
        else:
            old = current
        if old["rootKeyId"] == nxt["rootKeyId"] or old["rootSha256"] == nxt["rootSha256"]:
            raise SharedStateError("The two root generations must be different")
    if phase in ("installing", "retiring", "rollback"):
        fields.add("gatewayWrite")
        write = rotation.get("gatewayWrite")
        if (not isinstance(write, dict) or set(write) != {"before", "after"}
                or any(not isinstance(v, str) or not _DIGEST.fullmatch(v) for v in write.values())):
            raise SharedStateError("Invalid gateway update receipt")
    request = document.get("request")
    if (set(rotation) != fields or document.get("candidateRehearsal") is not None
            or (phase == "issued") != (request is not None)
            or (request is not None and (not request or "rehearsal" in request))
            or (phase in ("staged", "installing", "trusted")) != bool(document.get("candidate"))
            or (document.get("pending") is not None and (not document["pending"] or phase != "trusted"))
            or (document.get("issuance") is not None and (not document["issuance"] or phase != "issued"))):
        raise SharedStateError("The root transition and the intermediate state disagree")


def validate_state(document, expected_trust):
    """Bind shared metadata to bootstrap trust and check the two possible certificate slots."""
    if (not isinstance(document, dict) or type(document.get("schema")) is not int
            or document["schema"] != 1 or document.get("trust") != expected_trust
            or not isinstance(expected_trust, dict) or expected_trust.get("slotNames") != SLOT_NAMES
            or not {"active", "candidate", "pending", "request"} <= document.keys()):
        raise SharedStateError("The Firewall CA control record does not match bootstrap trust")
    vault_url = expected_trust.get("certificateVaultUrl")
    active, candidate = (certificate_entry(document[key], vault_url) if document[key] is not None else None
                         for key in ("active", "candidate"))
    if document.get("previous") is not None:
        previous = certificate_entry(document["previous"], vault_url)
        if not active or previous["slot"] == active["slot"]:
            raise SharedStateError("Firewall CA history does not identify the opposite slot")
    if active and candidate and (active["slot"] == candidate["slot"]
                                 or active["certificateSha256"] == candidate["certificateSha256"]):
        raise SharedStateError("The candidate must use the separate inactive Firewall CA slot")
    rehearsal = document.get("candidateRehearsal")
    if rehearsal is not None and (not candidate or rehearsal_interval(expected_trust, rehearsal) is None):
        raise SharedStateError("The Firewall CA rehearsal candidate has no associated certificate")
    if document["pending"] is not None and (not isinstance(document["pending"], dict) or not active or not candidate):
        raise SharedStateError("The pending Firewall CA operation has no verified slot pair")
    if document["request"] is not None and not isinstance(document["request"], dict):
        raise SharedStateError("The Firewall CA renewal request has an invalid shape")
    if document.get("issuance") is not None and not isinstance(document["issuance"], dict):
        raise SharedStateError("The Firewall CA issuance receipt has an invalid shape")
    _check_rotation(document, expected_trust)
    return document


def rehearsal_interval(trust, rehearsal):
    """Accept only the fixed rehearsal interval for the selected nonproduction environment."""
    if rehearsal is None or rehearsal == {}:
        return None
    profile = trust.get("capacityProfile")
    if (not isinstance(rehearsal, dict) or set(rehearsal) != {"intervalDays"}
            or not isinstance(profile, str) or profile not in REHEARSAL_INTERVAL_DAYS
            or profile != trust.get("environmentName")
            or type(rehearsal["intervalDays"]) is not int
            or rehearsal["intervalDays"] != REHEARSAL_INTERVAL_DAYS[profile]):
        raise SharedStateError("Firewall CA rehearsal requires the configured dev or stg interval")
    return rehearsal["intervalDays"]


def rehearsal_is_current(trust, configured, requested):
    return (rehearsal_interval(trust, configured) is not None and isinstance(requested, dict)
            and type(requested.get("intervalDays")) is int and requested == configured)


def _certificate_time(attributes, field):
    value = attributes.get(field)
    if type(value) is not int or value <= 0:
        raise SharedStateError("Key Vault did not return a valid certificate timestamp")
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OSError, OverflowError):
        raise SharedStateError("Key Vault did not return a valid certificate timestamp") from None


def renewal_reason(document, attributes, trust, *, rehearsal=None, now):
    """Return an independently observed expiry or rehearsal cause for a new rotation."""
    interval = rehearsal_interval(trust, rehearsal)
    expires = _certificate_time(attributes, "exp")
    if expires <= now + timedelta(days=RENEWAL_WINDOW_DAYS):
        return "expiry"
    if interval is None:
        return None
    created = _certificate_time(attributes, "created")
    last = document.get("lastRotation")
    baseline = created
    if last is not None:
        try:
            if (last["status"] not in {"rotated", "restored"}
                    or last["activeSecretId"] != document["active"]["secretId"]):
                raise ValueError()
            completed = datetime.fromisoformat(last["utc"].replace("Z", "+00:00"))
            if completed.utcoffset() != timedelta(0):
                raise ValueError()
        except (TypeError, KeyError, AttributeError, ValueError):
            raise SharedStateError("The rehearsal interval has no exact committed activation record") from None
        baseline = max(created, completed)
    if baseline > now:
        raise SharedStateError("The current certificate activation time is in the future")
    if now - baseline >= timedelta(days=interval):
        return "rehearsal"
    return None


def _encode(document, *, limit=None):
    if not isinstance(document, dict):
        raise SharedStateError("The shared control record must be a JSON object")
    try:
        payload = json.dumps(document, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    except (TypeError, ValueError):
        raise SharedStateError("The shared control record is not serializable") from None
    if len(payload) > (MAX_SHARED_BYTES if limit is None else limit):
        raise SharedStateSizeError("The shared control record exceeds the size limit")
    return payload


class BlobState:
    """Access one selected private control blob using a storage bearer token supplier."""

    def __init__(self, blob_url, *, token, transport=None):
        match = _BLOB_URL.fullmatch(blob_url) if isinstance(blob_url, str) else None
        if not match or "--" in match["container"] or not callable(token):
            raise SharedStateError("Select one explicit Azure Blob endpoint and storage token supplier")
        self._url = blob_url
        # Only the notification monitor keeps per-resource change history.
        # Queues, heartbeats and CA state retain their smaller bound.
        self._observation = (match["container"], match["blob"]) == ("notifications", "state.json")
        self._token = token
        self._transport = transport or AzureHttp()

    def _request(self, operation, method, *, body=None, headers=None, lease_action=False):
        url = self._url + "?comp=lease" if lease_action else self._url
        options = {"limit": MAX_OBSERVATION_BYTES} if self._observation and method == "GET" else {}
        return request_with_diagnostics(self._transport, operation, method, url, headers={
            **authorization(self._token()), "x-ms-version": STORAGE_API,
            "x-ms-date": formatdate(usegmt=True), **(headers or {}),
        }, body=body, **options)

    @staticmethod
    def _checked(operation, status, response, expected):
        if status in {409, 412}:
            raise SharedStateConflict("The shared control record or lease changed")
        if status != expected:
            raise AzureRequestError(operation, status=status, headers=response)

    def _read(self, lease_id=None, *, missing_ok=False):
        headers = {"x-ms-lease-id": lease_id} if lease_id else None
        status, response, payload = self._request("blob-read", "GET", headers=headers)
        if status == 404 and missing_ok:
            return None
        self._checked("blob-read", status, response, 200)
        return Snapshot(_document(payload), _etag(response.get("etag")))

    def read(self, *, missing_ok=False):
        """Read the durable record under no write authority."""
        return self._read(missing_ok=missing_ok)

    def _put(self, document, conditions):
        payload = _encode(document, limit=MAX_OBSERVATION_BYTES if self._observation else None)
        status, response, _ = self._request("blob-write", "PUT", body=payload, headers={
            "x-ms-blob-type": "BlockBlob", "Content-Type": "application/json", **conditions,
        })
        self._checked("blob-write", status, response, 201)
        return Snapshot(_document(payload), _etag(response.get("etag")))

    def initialize(self, document):
        """Create a bootstrap record once, including when multiple callers start concurrently."""
        return self._put(document, {"If-None-Match": "*"})

    @contextmanager
    def lease(self):
        """Obtain a renewable, exclusive lease. Never break another caller's lease."""
        owned = BlobLease(self)
        owned._acquire()
        try:
            yield owned
        finally:
            owned._close()


class BlobLease:
    def __init__(self, state):
        self._state = state
        self._id = str(uuid4())
        self._deadline = 0.0
        self._lost = False
        self._mutex = threading.Lock()
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._maintain, daemon=True)

    def _acquire(self):
        started = time.monotonic()
        status, response, _ = self._state._request("blob-lease-acquire", "PUT", lease_action=True, body=b"", headers={
            "x-ms-lease-action": "acquire", "x-ms-lease-duration": str(LEASE_SECONDS),
            "x-ms-proposed-lease-id": self._id,
        })
        self._state._checked("blob-lease-acquire", status, response, 201)
        if response.get("x-ms-lease-id", "").casefold() != self._id:
            raise SharedStateError("Blob Storage did not confirm the requested lease")
        self._deadline = started + LEASE_SECONDS
        self._thread.start()

    def _require_held(self):
        if self._closed.is_set() or self._lost or time.monotonic() >= self._deadline:
            raise SharedStateError("The shared Blob lease cannot be proven continuous")

    def _renew(self):
        with self._mutex:
            self._require_held()
            started = time.monotonic()
            try:
                status, response, _ = self._state._request("blob-lease-renew", "PUT", lease_action=True, body=b"", headers={
                    "x-ms-lease-action": "renew", "x-ms-lease-id": self._id,
                })
                self._state._checked("blob-lease-renew", status, response, 200)
                if (response.get("x-ms-lease-id", "").casefold() != self._id
                        or time.monotonic() >= self._deadline):
                    raise SharedStateError("The shared Blob lease renewal could not be proven continuous")
            except Exception:
                self._lost = True
                raise
            self._deadline = started + LEASE_SECONDS

    def _maintain(self):
        while not self._closed.wait(RENEW_SECONDS):
            try:
                self._renew()
            except Exception:
                return

    def _close(self):
        self._closed.set()
        self._thread.join()
        if self._lost or time.monotonic() >= self._deadline:
            return
        try:
            self._state._request("blob-lease-release", "PUT", lease_action=True, body=b"", headers={
                "x-ms-lease-action": "release", "x-ms-lease-id": self._id,
            })
        except SharedStateError:
            # The finite lease expires even if its release response was lost.
            pass

    def verify_held(self):
        """Renew with the service immediately before a separate Azure mutation."""
        self._renew()

    def read(self):
        with self._mutex:
            self._require_held()
        return self._state._read(self._id)

    def replace(self, snapshot, document):
        """Replace one observed version under both the lease ID and ETag."""
        with self._mutex:
            self._require_held()
        return self._state._put(document, {"If-Match": _etag(snapshot.etag), "x-ms-lease-id": self._id})
