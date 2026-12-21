"""Write-once Blob storage for audit history and its retention check."""

import json
import re
from contextlib import closing
from datetime import datetime, timedelta
from http.client import HTTPSConnection


MAX_BLOB_BYTES = 40 * 1024 * 1024
MAX_POLICY_BYTES = 64 * 1024
ARM_HOST = "management.azure.com"
STORAGE_ID = re.compile(
    r"/subscriptions/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    r"/resourceGroups/[a-z0-9_.()-]{1,90}(?<!\.)"
    r"/providers/Microsoft\.Storage/storageAccounts/[a-z0-9]{3,24}",
    re.ASCII | re.IGNORECASE,
)


def _days(value):
    if type(value) is not int or not 1 <= value <= 146_000:
        raise ValueError("invalid history retention period")
    return value


def verify_policy(credential, storage_id, container_name, minimum_days, *, allow_unlocked=False) -> int:
    """Check the destination's policy before opening the history store."""
    _days(minimum_days)
    if (not isinstance(storage_id, str) or not STORAGE_ID.fullmatch(storage_id)
            or not isinstance(container_name, str) or not 3 <= len(container_name) <= 63
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", container_name)):
        raise ValueError("invalid history storage scope")
    policy_id = f"{storage_id}/blobServices/default/containers/{container_name}/immutabilityPolicies/default"
    token = credential.get_token(f"https://{ARM_HOST}/.default")
    # A single HTTPS request to Azure Public. Never follow a redirect with the token.
    with closing(HTTPSConnection(ARM_HOST, timeout=10)) as connection:
        connection.request("GET", policy_id + "?api-version=2023-05-01",
                           headers={"Authorization": f"Bearer {token.token}", "Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("history policy unavailable")
            body = response.read(MAX_POLICY_BYTES + 1)
    if len(body) > MAX_POLICY_BYTES:
        raise ValueError("oversized history policy")
    try:
        policy = json.loads(body)
    except (ValueError, RecursionError):
        policy = None
    if (not isinstance(policy, dict) or not isinstance(policy.get("id"), str)
            or policy["id"].lower() != policy_id.lower() or not isinstance(policy.get("properties"), dict)):
        raise ValueError("invalid history policy resource")
    properties = policy["properties"]
    state = properties.get("state")
    days = _days(properties.get("immutabilityPeriodSinceCreationInDays"))
    if days < minimum_days or not (state == "Locked" or (allow_unlocked is True and state == "Unlocked")):
        raise ValueError("insufficient history retention")
    return days


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError("UTC history timestamp required")
    return value


class HistoryStore:
    def __init__(self, container, days, exists_error):
        self.container = container
        self.retention = timedelta(days=_days(days))
        self.exists_error = exists_error

    def _blob(self, name, until):
        _utc(until)
        if (not isinstance(name, str) or not 1 <= len(name) <= 1024
                or not re.fullmatch(r"[a-zA-Z0-9_./-]+", name)
                or any(part in ("", ".", "..") for part in name.split("/"))):
            raise ValueError("invalid history blob path")
        return self.container.get_blob_client(name)

    def put(self, name: str, value: bytes, until: datetime) -> None:
        if not isinstance(value, bytes) or len(value) > MAX_BLOB_BYTES:
            raise ValueError("invalid history payload")
        blob = self._blob(name, until)
        try:
            blob.upload_blob(value, blob_type="BlockBlob", overwrite=False)
        except self.exists_error:
            # A replay must meet the same retention and content checks as a new upload.
            pass
        if self.get(name, until) != value:
            raise ValueError("history content mismatch")

    def get(self, name: str, until: datetime) -> bytes:
        blob = self._blob(name, until)
        # Check creation time on the actual download, without a separate metadata read.
        stream = blob.download_blob(offset=0, length=MAX_BLOB_BYTES + 1, max_concurrency=1)
        created = _utc(stream.properties.creation_time)
        if stream.properties.blob_type != "BlockBlob" or until - created > self.retention:
            raise ValueError("insufficient history blob protection")
        if stream.size > MAX_BLOB_BYTES:
            raise ValueError("oversized history blob")
        data = stream.readall()
        if not isinstance(data, bytes) or len(data) != stream.size:
            raise ValueError("incomplete history blob")
        return data
