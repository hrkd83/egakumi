"""Exercise replay-safe inspection ordering and approval with synthetic JSONL only."""

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import binascii
import gzip
import io
import json
import re
import zlib
from contextlib import nullcontext


MAX_INPUT_LINE = 1024 * 1024
MAX_PENDING_BYTES = 16 * 1024 * 1024
MAX_PENDING_DIRECTIONS = 1024
MAX_SEQUENCE = 4096
MAX_COMPLETED_KEYS = 4096
MAX_ATTEMPTS = 3
RULE_VERSION = "egakumi-synthetic-v1"
AUDIT_ID = re.compile(r"[0-9a-f]{32}\Z")


class TransientInspectionError(Exception):
    pass


def idempotency_key(key):
    return "/".join((*key, RULE_VERSION))


def content_chunk(encoded, limit):
    if not isinstance(encoded, str) or not 0 < len(encoded) <= MAX_INPUT_LINE:
        raise ValueError("invalid inspection chunk")
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(encoded, validate=True))) as compressed:
        result = compressed.read(limit + 1)
    if not result or len(result) > limit:
        raise ValueError("inspection chunk exceeds its size limit")
    return result


class Inspection:
    def __init__(self, approvals, evaluate):
        self.approvals = approvals
        self.evaluate = evaluate
        self.pending = {}
        self.completed = {}
        self.buffered = 0

    def handle(self, record):
        if (not isinstance(record, dict) or type(record.get("schemaVersion")) is not int
                or record["schemaVersion"] != 1):
            return None
        audit_id = record.get("auditId")
        direction = record.get("direction")
        if not isinstance(audit_id, str) or not AUDIT_ID.fullmatch(audit_id) or direction not in ("request", "response"):
            return None
        if audit_id not in self.approvals:
            return None
        key = (audit_id, direction)
        if key in self.completed:
            return None
        sequence, kind = record.get("sequence"), record.get("kind")
        if type(sequence) is not int or not 0 <= sequence <= MAX_SEQUENCE or kind not in ("chunk", "terminal"):
            return self.finish(key, "not_inspected", "invalid_sequence")
        state = self.pending.get(key)
        if state is None:
            if len(self.pending) >= MAX_PENDING_DIRECTIONS:
                return self.finish(key, "not_inspected", "pending_capacity")
            state = self.pending[key] = {"chunks": {}, "terminal": None}
        chunks, terminal = state["chunks"], state["terminal"]
        if kind == "terminal":
            if record.get("complete") is not True:
                return self.finish(key, "not_inspected", "incomplete_capture")
            if sequence == 0:
                return self.finish(key, "not_inspected", "empty_body")
            if (terminal is not None and terminal != sequence) or any(ordinal >= sequence for ordinal in chunks):
                return self.finish(key, "not_inspected", "sequence_conflict")
            terminal = state["terminal"] = sequence
        else:
            if sequence == MAX_SEQUENCE or (terminal is not None and sequence >= terminal):
                return self.finish(key, "not_inspected", "sequence_conflict")
            duplicate = chunks.get(sequence)
            cache_budget = MAX_PENDING_BYTES - self.buffered
            try:
                chunk = content_chunk(record.get("bodyGzipBase64"), len(duplicate) if duplicate else cache_budget)
            except (ValueError, EOFError, OSError, binascii.Error, zlib.error):
                return self.finish(key, "not_inspected", "capture_or_capacity")
            if duplicate is not None:
                if duplicate != chunk:
                    return self.finish(key, "not_inspected", "sequence_conflict")
            else:
                chunks[sequence] = chunk
                self.buffered += len(chunk)
        if terminal is not None and len(chunks) == terminal:
            # The adapter receives ordered sanitized fragments after the capture has ended.
            for _ in range(MAX_ATTEMPTS):
                try:
                    decision = self.evaluate((chunks[ordinal] for ordinal in range(terminal)), idempotency_key(key))
                except TransientInspectionError:
                    continue
                except Exception:
                    return self.finish(key, "failed", "adapter_failure")
                if decision not in ("pass", "review"):
                    return self.finish(key, "failed", "invalid_adapter_result")
                return self.finish(key, decision, None)
            return self.finish(key, "failed", "retry_exhausted")
        return None

    def finish(self, key, decision, reason):
        state = self.pending.pop(key, None)
        if state:
            self.buffered -= sum(map(len, state["chunks"].values()))
        self.completed[key] = None
        if len(self.completed) > MAX_COMPLETED_KEYS:
            del self.completed[next(iter(self.completed))]
        audit_id, direction = key
        return {"auditId": audit_id, "direction": direction, "ruleVersion": RULE_VERSION,
                "idempotencyKey": idempotency_key(key), "decision": decision, "reason": reason}

    def finalize(self):
        for key in tuple(self.pending):
            yield self.finish(key, "not_inspected", "missing_capture_record")


def mock_evaluate(chunks, _key):
    """Recognize a synthetic test marker, including across fragment boundaries."""
    marker = b"EGAKUMI-FIXTURE-NEEDS-REVIEW"
    tail = b""
    for chunk in chunks:
        if marker in tail + chunk:
            return "review"
        tail = (tail + chunk)[1 - len(marker):]
    return "pass"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-audit-id", action="append", default=[])
    parser.add_argument("--events", help="Synthetic JSONL input. Defaults to stdin.")
    parameters = parser.parse_args(argv)
    approvals = set(parameters.approved_audit_id)
    if len(approvals) > MAX_PENDING_DIRECTIONS or not all(AUDIT_ID.fullmatch(audit_id) for audit_id in approvals):
        print("invalid synthetic approval input", file=sys.stderr)
        return 2
    try:
        evaluator = Inspection(approvals, mock_evaluate)
        with (open(parameters.events, "rb") if parameters.events else nullcontext(sys.stdin.buffer)) as events:
            while line := events.readline(MAX_INPUT_LINE + 1):
                if len(line) > MAX_INPUT_LINE:
                    raise ValueError("input limit")
                result = evaluator.handle(json.loads(line))
                if result:
                    print(json.dumps(result, separators=(",", ":")))
        for result in evaluator.finalize():
            print(json.dumps(result, separators=(",", ":")))
    except (ValueError, OSError, RecursionError):
        print("invalid synthetic inspection input", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
