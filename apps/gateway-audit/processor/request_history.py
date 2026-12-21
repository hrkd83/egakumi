"""Exact, scoped Responses request storage. The Avro archive remains authoritative."""

import base64
import gzip
import hmac
import io
import json
import re
from datetime import UTC, datetime, timedelta

from capture_request import MAX_REQUEST_BYTES
from index_archive import AUDIT_ID
from response_items import split_input


MAX_ITEMS = 4096
MAX_MANIFEST = 32 * 1024 * 1024
DIGEST = re.compile(r"[a-f0-9]{64}\Z")


def _pack(data):
    stream = io.BytesIO()
    with gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as target:
        target.write(data)
    return stream.getvalue()


def _unpack(data, maximum):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as source:
        raw = source.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("history record exceeds its budget")
    return raw


class RequestHistory:
    """Each UTC day is a separate retention cohort within one archive boundary."""

    def __init__(self, store, key, scope, retention_days):
        if not isinstance(key, bytes) or len(key) != 32 or not scope or not 1 <= retention_days <= 36500:
            raise ValueError("invalid history settings")
        self.store = store
        self.retention = timedelta(days=retention_days)
        self.key = hmac.digest(key, f"history-v1\0{scope}\0{retention_days}".encode(), "sha256")

    def _cohort(self, audit_id, created):
        if (not isinstance(audit_id, str) or not AUDIT_ID.fullmatch(audit_id)
                or not isinstance(created, datetime) or created.utcoffset() != timedelta(0)):
            raise ValueError("invalid history coordinates")
        day = datetime.combine(created.date(), datetime.min.time(), UTC)
        root = "v1/" + day.strftime("%Y%m%d")
        # Even the last Capture of the day must retain every dependency for its full term.
        until = day + timedelta(days=1) + self.retention
        return root, until, hmac.digest(self.key, root.encode(), "sha256")

    def save(self, audit_id, created, body):
        root, until, key = self._cohort(audit_id, created)
        if not isinstance(body, bytes) or not 0 < len(body) <= MAX_REQUEST_BYTES:
            raise ValueError("invalid history body")
        gaps, items = split_input(body, max_items=MAX_ITEMS)
        refs, done = [], set()
        for item in items:
            ref = hmac.digest(key, b"item\0" + item, "sha256").hex()
            if ref not in done:
                self.store.put(f"{root}/items/{ref}.gz", _pack(item), until)
                done.add(ref)
            refs.append(ref)

        # Creation of this single immutable object is the commit point. The MAC covers
        # the original item digests and the exact order of all references and delimiters.
        payload = json.dumps({"v": 1, "id": audit_id, "refs": refs,
                              "gaps": [base64.b64encode(g).decode("ascii") for g in gaps]},
                             separators=(",", ":")).encode("ascii")
        signature = hmac.digest(key, b"manifest\0" + payload, "sha256")
        self.store.put(f"{root}/requests/{audit_id}.gz", _pack(signature + payload), until)
        return len(refs), len(done)

    def restore(self, audit_id, created):
        root, until, key = self._cohort(audit_id, created)
        packed = self.store.get(f"{root}/requests/{audit_id}.gz", until)
        frame = _unpack(packed, MAX_MANIFEST)
        signature, payload = frame[:32], frame[32:]
        if not hmac.compare_digest(signature, hmac.digest(key, b"manifest\0" + payload, "sha256")):
            raise ValueError("invalid manifest signature")
        data = json.loads(payload)
        refs, gaps = data["refs"], data["gaps"]
        if (data["v"] != 1 or data["id"] != audit_id or len(refs) > MAX_ITEMS
                or len(gaps) != len(refs) + 1):
            raise ValueError("invalid history manifest")
        output, cache = io.BytesIO(), {}

        def append(value):
            if output.tell() + len(value) > MAX_REQUEST_BYTES:
                raise ValueError("invalid restored length")
            output.write(value)

        for pos, ref in enumerate(refs):
            append(base64.b64decode(gaps[pos], validate=True))
            if not DIGEST.fullmatch(ref):
                raise ValueError("invalid item reference")
            if ref not in cache:
                item = _unpack(self.store.get(f"{root}/items/{ref}.gz", until), MAX_REQUEST_BYTES)
                if not hmac.compare_digest(ref, hmac.digest(key, b"item\0" + item, "sha256").hex()):
                    raise ValueError("invalid history content")
                cache[ref] = item
            append(cache[ref])
        append(base64.b64decode(gaps[-1], validate=True))
        return output.getvalue()
