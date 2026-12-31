"""Create an online request locator from Event Hubs Capture Avro block blobs."""

import sys

sys.dont_write_bytecode = True

import gzip
import io
import json
import logging
import os
import re
import stat
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID


PAGE_SIZE = 32
READ_SIZE = 4 * 1024 * 1024
MAX_RECORD_BODY = 1024 * 1024
MAX_CHECKPOINT_BYTES = 64 * 1024
MAX_AVRO_READ = 128 * 1024 * 1024
MAX_RECONCILE_CHUNKS = 262_144
MAX_RECONCILE_FILES = 128
MAX_RECONCILE_BYTES = 4 * 1024**3
INDEX_SUFFIX = ".jsonl.gz"
STATE_BLOB = "capture-index-checkpoint.json"
SETTLE_TIME = timedelta(minutes=5)
SCAN_ORIGIN = timedelta(hours=2)
REPLAY_SAFETY_DAYS = 7
LEASE_DURATION = 60
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,255}\Z")
AUDIT_ID = re.compile(r"[0-9a-f]{32}\Z")
CAPTURE_PATH = re.compile(r"\d{4}/\d{2}/\d{2}/\d{2}/\d{2}/\d{2}/\d+\.avro\Z")


def event_timestamp(value):
    if not isinstance(value, str) or not 20 <= len(value) <= 40:
        raise ValueError("invalid event timestamp")
    observed_at = datetime.fromisoformat(value)
    if observed_at.utcoffset() != timedelta(0):
        raise ValueError("invalid event timezone")
    return observed_at.isoformat(timespec="microseconds").replace("+00:00", "Z")


def audit_envelope(record):
    body = record.get("Body")
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_RECORD_BODY:
        raise ValueError("invalid Event Hubs Capture body")
    envelope = json.loads(body)
    if (not isinstance(envelope, dict) or type(envelope.get("schemaVersion")) is not int
            or envelope["schemaVersion"] != 1 or envelope.get("kind") not in ("chunk", "terminal", "connection")):
        raise ValueError("invalid audit envelope")
    audit_id = envelope.get("auditId")
    if not isinstance(audit_id, str) or not AUDIT_ID.fullmatch(audit_id):
        raise ValueError("invalid audit identifier")
    return envelope


def audit_sequence(envelope):
    direction, sequence = envelope.get("direction"), envelope.get("sequence")
    if direction not in ("request", "response") or type(sequence) is not int or sequence < 0:
        raise ValueError("invalid audit record sequence")
    return direction, sequence


def socket_turn(envelope):
    connection_id, turn = envelope.get("connectionId"), envelope["turnSequence"]
    if (not isinstance(connection_id, str) or not AUDIT_ID.fullmatch(connection_id) or connection_id == envelope["auditId"]
            or type(turn) is not int or not 0 <= turn < 2**63):
        raise ValueError("invalid Responses WebSocket turn")
    return connection_id, turn


def locator_rows(record, source_name):
    """Index Responses WebSocket turns by both their own ID and the handshake ID."""
    envelope = audit_envelope(record)
    if envelope["kind"] != "connection":
        audit_sequence(envelope)
    audit_id = envelope["auditId"]
    row = {"observedAt": event_timestamp(envelope.get("observedAt")), "auditId": audit_id, "blob": source_name}
    if envelope["kind"] == "connection" or "turnSequence" not in envelope:
        return (row,)
    connection_id, _ = socket_turn(envelope)
    return row, {**row, "auditId": connection_id}


def locator(record, source_name):
    """Return the original record's locator without its optional connection alias."""
    return locator_rows(record, source_name)[0]


@dataclass(frozen=True)
class Terminal:
    sequence: int
    complete: bool
    turn: tuple[str, int] | None
    turn_status: str | None = None
    capture_status: str | None = None


def audit_terminal(envelope, sequence):
    complete = envelope.get("complete")
    if sequence > MAX_RECONCILE_CHUNKS or type(complete) is not bool:
        raise ValueError("invalid audit terminal")
    turn = socket_turn(envelope) if "turnSequence" in envelope else None
    if "turnStatus" not in envelope and "captureStatus" not in envelope:
        return Terminal(sequence, complete, turn)
    # Never echo free-form fields from a Capture. Legacy terminals carry no turn outcome.
    status, capture = envelope.get("turnStatus"), envelope.get("captureStatus")
    if (turn is None or status not in ("ended", "interrupted", "unknown")
            or capture not in ("captured", "empty", "partial", "failed")
            or (capture == "captured" and sequence == 0) or (capture == "empty" and sequence != 0)
            or complete != (status == "ended" and capture in ("captured", "empty"))):
        raise ValueError("invalid Responses WebSocket terminal")
    return Terminal(sequence, complete, turn, status, capture)


@dataclass
class DirectionSequences:
    chunks: set[int]
    terminal: Terminal | None = None
    conflicting_terminal: bool = False
    invalid_terminal: bool = False
    invalid_records: int = 0

    def summary(self):
        missing = outside = contiguous = None
        terminal = None if self.conflicting_terminal or self.invalid_terminal else self.terminal
        if terminal is not None:
            expected = terminal.sequence
            outside = sum(sequence >= expected for sequence in self.chunks)
            missing = expected - (len(self.chunks) - outside)
            contiguous = missing == outside == self.invalid_records == 0
        return {
            "terminalSeen": self.terminal is not None or self.invalid_terminal,
            "terminalCaptureComplete": terminal.complete if terminal else None,
            "turnStatus": terminal.turn_status if terminal else None,
            "captureStatus": terminal.capture_status if terminal else None,
            "conflictingTerminal": self.conflicting_terminal and self.terminal is not None,
            "invalidRecords": self.invalid_records,
            "observedChunks": len(self.chunks),
            "missingChunks": missing,
            "outsideTerminal": outside,
            "chunksContiguous": contiguous,
            "sequenceComplete": terminal is not None and terminal.complete and contiguous,
        }


def reconcile_sequences(records, audit_id):
    """Check one audit ID against the union of explicitly selected Avro streams."""
    if not isinstance(audit_id, str) or not AUDIT_ID.fullmatch(audit_id):
        raise ValueError("invalid audit identifier")
    directions = {direction: DirectionSequences(set()) for direction in ("request", "response")}
    turn = None
    unattributed = 0
    for raw in records:
        try:
            envelope = audit_envelope(raw)
        except (AttributeError, ValueError, OverflowError, RecursionError):
            unattributed += 1
            continue
        if envelope["auditId"] != audit_id or envelope["kind"] == "connection":
            continue
        direction = envelope.get("direction")
        if direction not in ("request", "response"):
            unattributed += 1
            continue
        state = directions[direction]
        try:
            _, sequence = audit_sequence(envelope)
            if envelope["kind"] == "chunk":
                fragment = envelope.get("bodyGzipBase64")
                if (sequence >= MAX_RECONCILE_CHUNKS or not isinstance(fragment, str) or not fragment
                        or "turnStatus" in envelope or "captureStatus" in envelope):
                    raise ValueError("invalid audit chunk")
                state.chunks.add(sequence)
                continue
            terminal = audit_terminal(envelope, sequence)
        except ValueError:
            state.invalid_records += 1
            if envelope["kind"] == "terminal":
                state.invalid_terminal = True
            continue
        if state.terminal is not None and state.terminal != terminal:
            state.conflicting_terminal = True
        state.terminal = terminal
        # A partial request and a captured response may describe the same turn.
        identity = (terminal.turn, terminal.turn_status)
        if turn is not None and turn != identity:
            directions["request"].conflicting_terminal = directions["response"].conflicting_terminal = True
        turn = identity
    return {**{direction: state.summary() for direction, state in directions.items()}, "unattributedRecords": unattributed}


def reconcile_paths(values, repository):
    if not 1 <= len(values) <= MAX_RECONCILE_FILES:
        raise ValueError("invalid number of Capture files")
    paths = set()
    total_bytes = 0
    for value in values:
        path = Path(value).absolute()
        parts = path.relative_to(repository).parts
        if (len(parts) < 4 or parts[0] != ".local" or parts[2] != "evidence" or ".." in parts
                or path.suffix != ".avro" or path in paths):
            raise ValueError("invalid Capture evidence path")
        current = repository
        for part in parts[:-1]:
            current /= part
            attributes = current.lstat()
            if (not stat.S_ISDIR(attributes.st_mode) or attributes.st_uid != os.getuid()
                    or attributes.st_mode & 0o077):
                raise ValueError("unsafe Capture evidence directory")
        attributes = path.lstat()
        if (not stat.S_ISREG(attributes.st_mode) or attributes.st_uid != os.getuid() or attributes.st_nlink != 1
                or attributes.st_mode & 0o077 or not 0 < attributes.st_size <= MAX_AVRO_READ):
            raise ValueError("unsafe Capture evidence file")
        paths.add(path)
        total_bytes += attributes.st_size
    if total_bytes > MAX_RECONCILE_BYTES:
        raise ValueError("Capture evidence exceeds the selected range limit")
    return sorted(paths)


def reconcile_files(values, audit_id, repository):
    from fastavro import reader

    paths = reconcile_paths(values, repository)

    def records():
        for path in paths:
            with path.open("rb") as source, BlobStream(iter(lambda: source.read(READ_SIZE), b"")) as stream:
                yield from reader(stream)

    return reconcile_sequences(records(), audit_id)


class BlobStream(io.RawIOBase):
    """Read Avro incrementally from bounded Azure Blob download chunks."""

    def __init__(self, chunks):
        self._chunks = iter(chunks)
        self._remaining = memoryview(b"")

    def readable(self):
        return True

    def read(self, size=-1):
        if not 0 <= size <= MAX_AVRO_READ:
            raise ValueError("invalid Avro read size")
        return super().read(size)

    def readinto(self, target):
        target = memoryview(target).cast("B")
        count = 0
        while count < len(target):
            if not self._remaining:
                try:
                    self._remaining = memoryview(next(self._chunks))
                except StopIteration:
                    break
            copied = min(len(target) - count, len(self._remaining))
            target[count:count + copied] = self._remaining[:copied]
            self._remaining = self._remaining[copied:]
            count += copied
        return count


def write_index(records, source_name, destination):
    """Write gzip JSONL. Bound de-duplication memory per batch of records."""
    pending = {}
    indexed = invalid = 0

    def flush(target):
        for row in pending.values():
            target.write(json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n")
        count = len(pending)
        pending.clear()
        return count

    with gzip.GzipFile(fileobj=destination, mode="wb", mtime=0) as output:
        for record in records:
            try:
                rows = locator_rows(record, source_name)
            except (AttributeError, ValueError, OverflowError, RecursionError):
                invalid += 1
                continue
            for row in rows:
                existing = pending.get(row["auditId"])
                if existing is None or row["observedAt"] < existing["observedAt"]:
                    pending[row["auditId"]] = row
                if len(pending) >= 1024:
                    indexed += flush(output)
        indexed += flush(output)
    return indexed, invalid


@dataclass(frozen=True)
class Cursor:
    timestamp: datetime
    marker: str | None = None

    def next_bucket(self, step):
        return Cursor(self.timestamp + step)

    def encode(self):
        return {"at": self.timestamp.isoformat(), "marker": self.marker}

    @classmethod
    def decode(cls, value):
        marker = value["marker"]
        if marker is not None and (not isinstance(marker, str) or len(marker) > 8192):
            raise ValueError("invalid continuation marker")
        return cls(datetime.fromisoformat(event_timestamp(value["at"])), marker)


def floor(value, step):
    if step == timedelta(hours=1):
        return value.replace(minute=0, second=0, microsecond=0)
    return value.replace(second=0, microsecond=0)


def scan_prefix(capture_prefix, cursor, step):
    template = "%Y/%m/%d/%H/" if step == timedelta(hours=1) else "%Y/%m/%d/%H/%M/"
    return capture_prefix + cursor.timestamp.strftime(template)


def index_name(source_name):
    return source_name.removesuffix(".avro") + INDEX_SUFFIX


def unindexed(source_entries, index_entries):
    """Merge two Blob listings in key order without storing an entire bucket."""
    indexed = iter(index_entries)
    match = next(indexed, None)
    for entry in source_entries:
        desired = index_name(entry.name)
        while match is not None and match.name < desired:
            match = next(indexed, None)
        if match is None or match.name != desired:
            yield entry


class AzureArchive:
    def __init__(self, archive, index, prefix, exists_error, missing_error, content_settings, reader):
        self.archive = archive
        self.index = index
        self.prefix = prefix
        self.exists_error = exists_error
        self.missing_error = missing_error
        self.content_settings = content_settings
        self.reader = reader

    def list_page(self, prefix, marker, limit):
        pages = self.archive.list_blobs(name_starts_with=prefix, results_per_page=limit).by_page(continuation_token=marker)
        page = next(pages, None)
        entries = list(page) if page is not None else []
        return entries, pages.continuation_token

    def missing_indexes(self, prefix, entries):
        return unindexed(entries, self.index.list_blobs(name_starts_with=prefix))

    def index_blob(self, entry):
        source_name = entry.name
        if not CAPTURE_PATH.fullmatch(source_name.removeprefix(self.prefix)):
            return {"unexpectedBlob": 1}
        try:
            source = self.archive.get_blob_client(source_name)
            with BlobStream(source.download_blob(max_concurrency=1).chunks()) as stream:
                with tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024) as output:
                    indexed, invalid = write_index(self.reader(stream), source_name, output)
                    output.seek(0)
                    destination = self.index.get_blob_client(index_name(source_name))
                    destination.upload_blob(output, overwrite=False, content_settings=self.content_settings)
        except self.exists_error:
            return {"alreadyIndexed": 1}
        except self.missing_error as error:
            if error.error_code != "BlobNotFound":
                raise
            return {"missingCaptureBlob": 1}
        except (EOFError, ValueError, OverflowError):
            # A malformed source can be retried by the replay scan when the rest of the prefix progressed.
            return {"unreadableCaptureBlob": 1}
        return {"indexedBlob": 1, "locatorRows": indexed, "invalidAuditRecord": invalid}


def run_scan(archive, cursor, step, end, remaining, deadline, store, workers, counters):
    while cursor.timestamp < end and remaining > 0 and time.monotonic() < deadline:
        prefix = scan_prefix(archive.prefix, cursor, step)
        entries, marker = archive.list_page(prefix, cursor.marker, min(PAGE_SIZE, remaining))
        for outcome in workers.map(archive.index_blob, archive.missing_indexes(prefix, entries)):
            for field, count in outcome.items():
                counters[field] = counters.get(field, 0) + count
        counters["scannedCaptureBlobs"] = counters.get("scannedCaptureBlobs", 0) + len(entries)
        remaining -= len(entries)
        cursor = Cursor(cursor.timestamp, marker) if marker else cursor.next_bucket(step)
        store(cursor)
    return cursor, remaining


class Checkpoint:
    def __init__(self, blob, lease):
        self.blob = blob
        self.lease = lease
        self.renewed_at = self.saved_at = time.monotonic()
        payload = blob.download_blob(offset=0, length=MAX_CHECKPOINT_BYTES + 1).readall()
        if len(payload) > MAX_CHECKPOINT_BYTES:
            raise ValueError("capture index checkpoint exceeds its size limit")
        self.state = json.loads(payload)
        self.dirty = False
        if not isinstance(self.state, dict) or self.state.get("version") != 1:
            raise ValueError("invalid capture index state")

    def load(self, key, fallback, step):
        if key not in self.state:
            return Cursor(floor(fallback, step))
        cursor = Cursor.decode(self.state[key])
        if cursor.timestamp != floor(cursor.timestamp, step):
            raise ValueError("invalid checkpoint scan bucket")
        return cursor

    def save(self, key, cursor):
        self.state[key] = cursor.encode()
        self.dirty = True
        if time.monotonic() - self.saved_at >= 10:
            self.flush()

    def flush(self):
        if not self.dirty:
            return
        if time.monotonic() - self.renewed_at >= LEASE_DURATION / 3:
            self.lease.renew()
            self.renewed_at = time.monotonic()
        payload = json.dumps(self.state, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_CHECKPOINT_BYTES:
            raise ValueError("capture index checkpoint exceeds its size limit")
        self.blob.upload_blob(payload, overwrite=True, lease=self.lease)
        self.saved_at = time.monotonic()
        self.dirty = False


def run(archive, checkpoint, replay_days, max_files, run_seconds, concurrency, now=None, *, start_at=None):
    now = datetime.now(UTC) if now is None else now
    start = time.monotonic()
    result = {}
    minute = timedelta(minutes=1)
    hour = timedelta(hours=1)
    primary_end = floor(now - SETTLE_TIME, minute)
    replay_end = floor(primary_end, hour)
    # Capture can backfill shortly before its Event Hubs retention expires.
    # Keep that date reachable while the replay cursor completes a sweep.
    replay_floor = floor(now - timedelta(days=replay_days + REPLAY_SAFETY_DAYS), hour)
    if start_at is not None:
        replay_floor = max(replay_floor, floor(start_at, hour))
    primary = checkpoint.load("current", start_at if start_at is not None else now - SCAN_ORIGIN, minute)
    if start_at is not None and primary.timestamp < start_at:
        primary = Cursor(start_at)
    replay = checkpoint.load("replay", replay_floor, hour)
    if replay.timestamp < replay_floor or (replay.timestamp >= replay_end and not replay.marker):
        replay = Cursor(replay_floor)

    with ThreadPoolExecutor(max_workers=concurrency) as workers:
        primary, _ = run_scan(archive, primary, minute, primary_end, max_files * 2 // 3,
                              start + run_seconds * 2 / 3, lambda cursor: checkpoint.save("current", cursor), workers, result)
        replay, _ = run_scan(archive, replay, hour, replay_end, max_files // 3,
                             start + run_seconds, lambda cursor: checkpoint.save("replay", cursor), workers, result)
    checkpoint.flush()
    result["primaryLagSeconds"] = max(0, int((primary_end - primary.timestamp).total_seconds()))
    return result


def required_name(name):
    value = os.environ[name]
    if not NAME.fullmatch(value):
        raise ValueError("invalid audit storage resource name")
    return value


def bounded_int(name, default, low, high):
    value = int(os.environ.get(name, default))
    if not low <= value <= high:
        raise ValueError("audit job setting is out of range")
    return value


def acquire_checkpoint(blob, exists_error, missing_error):
    try:
        return blob.acquire_lease(LEASE_DURATION)
    except missing_error as error:
        if error.error_code != "BlobNotFound":
            raise
    try:
        blob.upload_blob(b'{"version":1}', overwrite=False)
    except exists_error:
        # Another scheduled execution created it while this one was starting.
        pass
    return blob.acquire_lease(LEASE_DURATION)


def worker():
    from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import BlobServiceClient, ContentSettings
    from fastavro import reader

    url = urlsplit(os.environ["AUDIT_STORAGE_ACCOUNT_URL"])
    if (url.scheme != "https" or not url.hostname or not NAME.fullmatch(url.hostname) or url.username is not None
            or url.port is not None or url.path not in ("", "/") or url.query or url.fragment):
        raise ValueError("invalid audit storage endpoint")
    prefix = required_name("AUDIT_CAPTURE_NAMESPACE") + "/" + required_name("AUDIT_EVENT_HUB_NAME") + "/"
    archive_name = required_name("AUDIT_ARCHIVE_CONTAINER")
    index_name_value = required_name("AUDIT_INDEX_CONTAINER")
    checkpoint_name = required_name("AUDIT_CHECKPOINT_CONTAINER")
    if len({archive_name, index_name_value, checkpoint_name}) != 3:
        raise ValueError("audit archive, index and checkpoint must have different containers")
    managed_id = UUID(os.environ["AUDIT_AZURE_CLIENT_ID"])
    if not managed_id.int:
        raise ValueError("invalid audit managed identity")
    replay_days = bounded_int("AUDIT_REPLAY_DAYS", 7, 1, 90)
    max_files = bounded_int("AUDIT_MAX_FILES", 6000, 3, 20_000)
    run_seconds = bounded_int("AUDIT_RUN_SECONDS", 240, 15, 270)
    concurrency = bounded_int("AUDIT_INDEX_THREADS", 8, 1, 16)
    with ManagedIdentityCredential(client_id=str(managed_id)) as credential:
        with BlobServiceClient(url.geturl(), credential=credential, max_single_get_size=READ_SIZE,
                               max_chunk_get_size=READ_SIZE, connection_timeout=5, read_timeout=20,
                               retry_total=2) as storage:
            checkpoint_blob = storage.get_blob_client(container=checkpoint_name, blob=STATE_BLOB)
            try:
                lease = acquire_checkpoint(checkpoint_blob, ResourceExistsError, ResourceNotFoundError)
            except HttpResponseError as error:
                if error.status_code == 409 and error.error_code == "LeaseAlreadyPresent":
                    return {"status": "overlap"}
                raise
            try:
                archive = AzureArchive(storage.get_container_client(archive_name), storage.get_container_client(index_name_value),
                                       prefix, ResourceExistsError, ResourceNotFoundError,
                                       ContentSettings(content_type="application/gzip"), reader)
                return run(archive, Checkpoint(checkpoint_blob, lease), replay_days, max_files, run_seconds, concurrency)
            finally:
                lease.release()


def main():
    arguments = sys.argv[1:]
    if arguments != ["run"] and not (len(arguments) >= 3 and arguments[0] == "reconcile"):
        print("usage: index_archive.py run | reconcile <auditId or -> <selectedCaptureAvro...>", file=sys.stderr)
        return 2
    # Library diagnostics can contain protected URLs and object names.
    logging.disable(logging.CRITICAL)
    try:
        if arguments[0] == "reconcile":
            audit_id = sys.stdin.readline(34).strip() if arguments[1] == "-" else arguments[1]
            result = reconcile_files(arguments[2:], audit_id, Path(__file__).resolve().parents[3])
        else:
            result = worker()
    except Exception:
        # Storage and parse errors can carry protected URLs, object names or data.
        error = "auditReconcileFailure" if arguments[0] == "reconcile" else "auditIndexFailure"
        print(json.dumps({error: 1}, separators=(",", ":")), file=sys.stderr)
        return 1
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
