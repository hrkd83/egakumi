"""Compare one approved request in memory. The caller owns authorization and storage."""

import re
from datetime import datetime, timedelta
from uuid import UUID

from capture_request import read_request
from index_archive import AUDIT_ID, MAX_RECONCILE_FILES, audit_envelope, audit_sequence


def _request_id(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        raise ValueError("invalid APIM request ID")
    parsed = UUID(value)
    if not parsed.int:
        raise ValueError("empty APIM request ID")
    return parsed


def compare_request(captures, history, *, audit_id, apim_request_id):
    """Read (Blob creation time, decoded Avro rows) pairs from the approved index.

    Correlate the response terminal before consulting the history store. Only
    the request is reconstructed. Verify response sequences and SSE separately.
    """
    if not isinstance(audit_id, str) or not AUDIT_ID.fullmatch(audit_id):
        raise ValueError("invalid audit ID")
    expected = _request_id(apim_request_id)
    terminal_created = None
    response_seen = False

    def requests():
        nonlocal terminal_created, response_seen
        for number, (created, rows) in enumerate(captures, 1):
            if number > MAX_RECONCILE_FILES:
                raise ValueError("too many Capture files")
            for row in rows:
                event = audit_envelope(row)
                if event["auditId"] != audit_id:
                    continue
                if event["kind"] == "connection":
                    raise ValueError("unexpected connection record")
                direction, _ = audit_sequence(event)
                if direction == "response":
                    if event["kind"] == "terminal":
                        if response_seen or _request_id(event.get("apimRequestId")) != expected:
                            raise ValueError("ambiguous or mismatched response terminal")
                        response_seen = True
                    continue
                if event["kind"] == "terminal":
                    if (terminal_created is not None or not isinstance(created, datetime)
                            or created.utcoffset() != timedelta(0)):
                        raise ValueError("ambiguous request terminal or invalid UTC creation time")
                    terminal_created = created
                yield event

    try:
        body = read_request(requests(), audit_id)
        if not response_seen or terminal_created is None:
            raise ValueError("missing terminal")
    except Exception:
        # A decoder or storage exception may contain a Blob URL or raw data.
        raise ValueError("Capture correlation could not be verified") from None
    try:
        restored = history.restore(audit_id, terminal_created)
    except Exception:
        raise ValueError("history could not be verified") from None
    if restored != body:
        raise ValueError("history differs from Capture")
    return {"responseIdMatched": True, "requestBytesMatched": True}
