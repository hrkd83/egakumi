"""Reassemble one sanitized request from selected Capture envelopes."""

import base64
import zlib

from index_archive import AUDIT_ID, audit_sequence


# BodyObservation emits at most 16 KiB per chunk. Bound both expansion and
# buffering for the optional conversion, leaving larger captures in Avro.
CHUNK_BYTES = 16 * 1024
MAX_CHUNKS = 4096
MAX_REQUEST_BYTES = 16 * 1024 * 1024


class MissingChunks(ValueError):
    """A preceding Capture may still be in flight."""


def _decode_chunk(value):
    if isinstance(value, str) and 0 < len(value) <= 2 * CHUNK_BYTES:
        try:
            stream = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
            chunk = stream.decompress(base64.b64decode(value, validate=True), CHUNK_BYTES + 1)
            if 0 < len(chunk) <= CHUNK_BYTES and stream.eof and not stream.unused_data:
                return chunk
        except (ValueError, zlib.error):
            pass
    raise ValueError("invalid or oversized audit chunk")


def read_request(envelopes, audit_id: str) -> bytes:
    """Read a single ID after trusted route selection, before parsing Responses.

    Select only eligible requests using the optional terminal hints. Responses, including SSE, remain in the source.
    """
    if not isinstance(audit_id, str) or not AUDIT_ID.fullmatch(audit_id):
        raise ValueError("invalid audit identifier")
    chunks = {}
    terminal = None
    size = 0
    for event in envelopes:
        if (not isinstance(event, dict) or type(event.get("schemaVersion")) is not int
                or event["schemaVersion"] != 1 or event.get("auditId") != audit_id
                or event.get("kind") not in ("chunk", "terminal")):
            raise ValueError("unexpected audit envelope")
        direction, sequence = audit_sequence(event)
        if direction == "response":
            continue
        if event.get("mediaType") != "json" or sequence > MAX_CHUNKS:
            raise ValueError("unsupported request capture")
        if event["kind"] == "terminal":
            # observedBytes counts the original upload, before sanitization.
            if (event.get("complete") is not True or event.get("reason") != "complete"
                    or type(event.get("observedBytes")) is not int or event["observedBytes"] <= 0
                    or type(event.get("capturedBytes")) is not int
                    or not 0 < event["capturedBytes"] <= MAX_REQUEST_BYTES
                    or sequence == 0 or (terminal is not None and terminal != event)):
                raise ValueError("incomplete or conflicting request terminal")
            terminal = event
            continue
        if sequence == MAX_CHUNKS:
            raise ValueError("too many request chunks")
        chunk = _decode_chunk(event.get("bodyGzipBase64"))
        if sequence in chunks:
            if chunks[sequence] != chunk:
                raise ValueError("conflicting request chunks")
            continue
        size += len(chunk)
        if size > MAX_REQUEST_BYTES:
            raise ValueError("request exceeds conversion budget")
        chunks[sequence] = chunk

    # Exhaust all sources before accepting a terminal. A late record may
    # conflict with an earlier replay or lie outside the advertised sequence.
    if terminal is not None and len(chunks) < terminal["sequence"]:
        raise MissingChunks("missing request chunks")
    if (terminal is None or size != terminal["capturedBytes"]
            or len(chunks) != terminal["sequence"] or max(chunks) >= terminal["sequence"]):
        raise ValueError("incomplete request capture")
    return b"".join(chunks[i] for i in range(len(chunks)))
