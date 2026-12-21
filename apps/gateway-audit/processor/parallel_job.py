"""Manual development check. Capture remains the complete, immutable source."""

import sys

sys.dont_write_bytecode = True

import base64
import gzip
import hmac
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import UUID

# python -I deliberately omits the script directory. Use only the installed files.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from capture_request import MissingChunks, read_request
from history_store import HistoryStore, verify_policy
from index_archive import (
    AzureArchive, BlobStream, CAPTURE_PATH, Checkpoint, MAX_RECONCILE_FILES, READ_SIZE,
    acquire_checkpoint, audit_envelope, event_timestamp, required_name, run,
)
from request_history import RequestHistory, _pack
from response_items import UnsupportedRequest


MAX_TERMINALS = 4096
MAX_BUFFER = 48 * 1024 * 1024
STATE = "capture-history-checkpoint.json"
BLOB_SUFFIX = "blob.core.windows.net"


def receipt_name(source):
    return source.removesuffix(".avro") + ".receipt"


@contextmanager
def keep_lease(lease):
    # One page with many references may take longer than the 60 s checkpoint lease.
    stop = Event()

    def renew():
        while not stop.wait(20):
            lease.renew()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(renew)
        try:
            yield
        finally:
            stop.set()
            pending.result()


def eligible(event, start):
    return (event.get("direction") == "request" and event["kind"] == "terminal"
            and event.get("operationId") == "responses-create" and event.get("codexClient") is True
            and event.get("complete") is True and event.get("mediaType") == "json"
            and datetime.fromisoformat(event_timestamp(event.get("observedAt"))) >= start)


class ParallelArchive(AzureArchive):
    """Use independent receipts and scan cursors. Never write to Capture or the main index."""

    def __init__(self, archive, prefix, reader, history, start):
        self.archive, self.prefix, self.reader = archive, prefix, reader
        self.history, self.index, self.start = history, history.store.container, start

    def _events(self, source):
        with BlobStream(source.download_blob(max_concurrency=1).chunks()) as stream:
            for record in self.reader(stream):
                try:
                    event = audit_envelope(record)
                except (AttributeError, ValueError, OverflowError, RecursionError):
                    # The record is in WORM even when the schema is unsupported.
                    event = None
                yield event

    def missing_indexes(self, prefix, entries):
        # A previous upload may have completed despite an unsuccessful readback.
        names = {item.name for item in self.index.list_blobs(name_starts_with=prefix)}
        for entry in entries:
            name = receipt_name(entry.name)
            if name not in names:
                yield entry
                continue
            raw = self.history.store.get(name, entry.creation_time + self.history.retention)
            signature = hmac.digest(self.history.key, b"receipt\0" + raw[32:], "sha256")
            if not hmac.compare_digest(raw[:32], signature):
                raise ValueError("invalid history receipt signature")
            receipt = json.loads(gzip.decompress(raw[32:]))
            if receipt["source"] != entry.name or receipt["created"] != entry.creation_time.isoformat():
                raise ValueError("history receipt does not match Capture")

    def _prior(self, source_name, audit_id, first):
        # The relay uses auditId as the partition key. A request may cross a Capture
        # window. Read earlier blobs on that partition only when the local set has gaps.
        partition = "/" + source_name.rsplit("/", 1)[1]
        stamp = datetime.strptime(source_name[len(self.prefix):][:19], "%Y/%m/%d/%H/%M/%S").replace(tzinfo=UTC)
        remaining = MAX_RECONCILE_FILES - 1
        sequences = {e["sequence"] for e in first if e["kind"] == "chunk" and type(e.get("sequence")) is int}
        expected = next(e.get("sequence") for e in first if e["kind"] == "terminal")
        if type(expected) is not int or expected <= len(sequences):
            return
        for offset in range(4):
            hour = stamp - timedelta(hours=offset)
            if hour.replace(minute=59, second=59) < self.start:
                break
            prefix = self.prefix + hour.strftime("%Y/%m/%d/%H/")
            names = (name for name in self.archive.list_blob_names(name_starts_with=prefix)
                     if self.start.strftime("%Y/%m/%d/%H/%M") <= name[len(self.prefix):]
                     and name < source_name and name.endswith(partition)
                     and CAPTURE_PATH.fullmatch(name[len(self.prefix):]))
            for name in sorted(names, reverse=True):
                if not remaining:
                    return
                remaining -= 1
                for event in self._events(self.archive.get_blob_client(name)):
                    if event and event["auditId"] == audit_id and event.get("direction") == "request":
                        if event["kind"] == "chunk" and type(event.get("sequence")) is int:
                            sequences.add(event["sequence"])
                        yield event
                if len(sequences) >= expected:
                    return

    def _convert(self, entry, source, outcomes):
        from itertools import chain

        # Bound memory independently of the total number of captured SSE events.
        events = {identifier: [] for identifier in outcomes}
        size = 0
        for event in self._events(source):
            if event and event["auditId"] in events and event.get("direction") == "request":
                size += len(json.dumps(event)) + 1024
                if size > MAX_BUFFER:
                    return  # Keep the whole batch in the verified Capture archive.
                events[event["auditId"]].append(event)
        for identifier, local in events.items():
            try:
                related = chain(local, self._prior(entry.name, identifier, local))
                body = read_request(related, identifier)
            except MissingChunks:
                # Do not suppress replay while Event Hubs can still backfill.
                if entry.creation_time + timedelta(days=7) > datetime.now(UTC):
                    outcomes[identifier] = "pending"
                continue
            except ValueError:
                continue
            try:
                self.history.save(identifier, entry.creation_time, body)
            except UnsupportedRequest:
                continue
            if self.history.restore(identifier, entry.creation_time) != body:
                raise RuntimeError("history readback failed")
            outcomes[identifier] = "history"

    def index_blob(self, entry):
        relative = entry.name.removeprefix(self.prefix)
        if not entry.name.startswith(self.prefix) or not CAPTURE_PATH.fullmatch(relative):
            raise ValueError("unexpected Capture name")
        if relative[:16] < self.start.strftime("%Y/%m/%d/%H/%M"):
            return {"beforeStart": 1}
        source = self.archive.get_blob_client(entry.name)
        until = entry.creation_time + self.history.retention
        if until <= datetime.now(UTC):
            raise ValueError("unconfirmed expired Capture")
        # The source container's retention was verified before this scan. A readable
        # BlockBlob is already the full WORM fallback for every direction and kind.
        if entry.blob_type != "BlockBlob":
            raise ValueError("unexpected Capture type")
        outcomes = {}
        invalid = 0
        overflow = False
        for event in self._events(source):
            try:
                if event is None:
                    invalid += 1
                elif eligible(event, self.start):
                    if len(outcomes) >= MAX_TERMINALS:
                        overflow = True
                    else:
                        outcomes[event["auditId"]] = "capture"
            except (ValueError, OverflowError):
                invalid += 1

        if outcomes and not overflow:
            self._convert(entry, source, outcomes)
        converted = sum(value == "history" for value in outcomes.values())
        pending = sum(value == "pending" for value in outcomes.values())
        result = {"historyVerified": converted, "captureFallback": len(outcomes) - converted - pending,
                  "captureConfirmed": 1, "historyPending": pending, "invalidAuditRecord": invalid,
                  "historyBudgetExceeded": int(overflow)}
        if pending:
            return result
        receipt = {"source": entry.name, "created": entry.creation_time.isoformat(),
                   "requests": outcomes, "original": "capture", "counts": result}
        data = _pack(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("ascii"))
        signature = hmac.digest(self.history.key, b"receipt\0" + data, "sha256")
        self.history.store.put(receipt_name(entry.name), signature + data, until)
        return result


def settings():
    storage_id = os.environ["AUDIT_STORAGE_ID"]
    account = storage_id.rsplit("/", 1)[-1]
    url = os.environ["AUDIT_STORAGE_ACCOUNT_URL"]
    containers = tuple(required_name("AUDIT_" + kind + "_CONTAINER")
                       for kind in ("ARCHIVE", "HISTORY", "CHECKPOINT"))
    if (not re.fullmatch(r"[a-z0-9]{3,24}", account)
            or url != f"https://{account}.{BLOB_SUFFIX}/"
            or containers != ("gateway-audit-payload", "gateway-audit-history", "gateway-audit-state")
            or os.environ["AUDIT_RETENTION_DAYS"] != "21" or os.environ["AUDIT_REPLAY_DAYS"] != "7"):
        raise ValueError("invalid development history target")
    start = datetime.strptime(os.environ["AUDIT_START_UTC"], "%Y-%m-%dT%H:%M:00Z").replace(tzinfo=UTC)
    key = base64.b64decode(os.environ["AUDIT_HISTORY_KEY"], validate=True)
    if len(key) != 32:
        raise ValueError("invalid history key")
    prefix = required_name("AUDIT_CAPTURE_NAMESPACE") + "/" + required_name("AUDIT_EVENT_HUB_NAME") + "/"
    return storage_id, url, containers, start, key, prefix


def execute():
    from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import BlobServiceClient
    from fastavro import reader

    storage_id, url, (archive, history, state), start, key, prefix = settings()
    managed_id = UUID(os.environ["AUDIT_AZURE_CLIENT_ID"])
    with ManagedIdentityCredential(client_id=str(managed_id)) as credential:
        verify_policy(credential, storage_id, archive, 21, allow_unlocked=True)
        days = verify_policy(credential, storage_id, history, 22, allow_unlocked=True)
        with BlobServiceClient(url, credential=credential, max_single_get_size=READ_SIZE,
                               max_chunk_get_size=READ_SIZE, connection_timeout=5, read_timeout=20,
                               retry_total=2) as storage:
            checkpoint = storage.get_blob_client(container=state, blob=STATE)
            try:
                lease = acquire_checkpoint(checkpoint, ResourceExistsError, ResourceNotFoundError)
            except HttpResponseError as error:
                if error.status_code == 409 and error.error_code == "LeaseAlreadyPresent":
                    return {"status": "overlap"}
                raise
            try:
                store = HistoryStore(storage.get_container_client(history), days, ResourceExistsError)
                boundary = "/".join((storage_id.lower(), archive, history, prefix))
                requests = RequestHistory(store, key, boundary, 21)
                sources = ParallelArchive(storage.get_container_client(archive), prefix, reader, requests, start)
                with keep_lease(lease):
                    result = run(sources, Checkpoint(checkpoint, lease), 7, 6000, 240, 2, start_at=start)
                result["historyLagSeconds"] = result.pop("primaryLagSeconds")
                return result
            finally:
                lease.release()


def main():
    logging.disable(logging.CRITICAL)
    try:
        result = execute()
    except Exception:
        # No cursor is advanced past an unconfirmed page. A manual retry resumes it.
        print('{"historyUnconfirmed":1}', file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
