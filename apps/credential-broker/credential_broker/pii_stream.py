"""Responses の検査要求を断片単位で読み、全件成功後に座標だけを返す。"""
import asyncio
import codecs
import json
from tempfile import SpooledTemporaryFile
from time import monotonic

from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from .pii_reuse import InspectionBudget, PiiUnavailable


# 4800 UTF-16 単位をすべて JSON の Unicode エスケープにしても1文書は収まる。
BLOCK_BYTES = 32 * 1024
BATCH_DOCUMENTS = 64


def unique_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return value


def inspect_to_spool(backend, spool, caller, docs, position, deadline, budget):
    rows = backend.inspect_batch(caller, docs, start=position, deadline=deadline, budget=budget)
    for row in rows:
        if position:
            spool.write(b",")
        spool.write(json.dumps(row, separators=(",", ":")).encode("ascii"))
        position += 1
    return position


async def blocks(chunks, deadline):
    """ASGI のチャンク境界と UTF-8 の文字境界を独立に扱う。"""
    decoder = codecs.getincrementaldecoder("utf-8")()
    buf = bytearray()
    iterator = aiter(chunks)
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise PiiUnavailable()
        try:
            async with asyncio.timeout(remaining):
                chunk = await anext(iterator)
        except StopAsyncIteration:
            yield decoder.decode(buf, final=True)
            return
        except TimeoutError:
            raise PiiUnavailable() from None
        offset = 0
        while offset < len(chunk):
            size = min(len(chunk) - offset, BLOCK_BYTES - len(buf))
            buf.extend(memoryview(chunk)[offset:offset + size])
            offset += size
            if len(buf) == BLOCK_BYTES:
                yield decoder.decode(buf)
                buf.clear()


class JsonInput:
    """JSON 値の解析は標準デコーダーに任せ、前後の構文と1文書の読込量を制御する。"""

    def __init__(self, chunks):
        self.chunks = aiter(chunks)
        self.decoder = json.JSONDecoder(object_pairs_hook=unique_fields)
        self.text = ""
        self.pos = 0

    async def peek(self):
        while True:
            while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
                self.pos += 1
            if self.pos < len(self.text):
                return self.text[self.pos]
            self.text = await anext(self.chunks, "")
            self.pos = 0
            if not self.text:
                return ""

    async def expect(self, expected):
        if await self.peek() != expected:
            raise ValueError("Invalid PII envelope")
        self.pos += 1

    async def value(self):
        await self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.text, self.pos)
            except json.JSONDecodeError:
                tail = self.text[self.pos:]
                if len(tail) > BLOCK_BYTES:
                    raise ValueError("Invalid PII document") from None
                chunk = await anext(self.chunks, "")
                if not chunk:
                    raise ValueError("Incomplete PII envelope") from None
                self.text, self.pos = tail + chunk, 0
            else:
                if end - self.pos > BLOCK_BYTES:
                    raise ValueError("Invalid PII document")
                self.pos = end
                return value


class SpanResponse(StreamingResponse):
    def __init__(self, spool):
        self.spool = spool
        super().__init__(iter(lambda: spool.read(BLOCK_BYTES), b""), media_type="application/json")

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.spool.close()


async def mask_response_stream(chunks, backend, deadline):
    reader = JsonInput(blocks(chunks, deadline))
    await reader.expect("{")
    header = {}
    for _ in range(2):
        key = await reader.value()
        if key not in ("schemaVersion", "callerId") or key in header:
            raise ValueError("Invalid PII envelope")
        await reader.expect(":")
        header[key] = await reader.value()
        await reader.expect(",")
    caller = header["callerId"]
    backend.validate_caller(header["schemaVersion"], caller)
    if await reader.value() != "documents":
        raise ValueError("Missing PII documents")
    await reader.expect(":")
    await reader.expect("[")

    # 完了前に部分結果を送信しない。一時領域には ordinal とマスク座標だけを置く。
    # 大きな応答はメモリーから一時ファイルへ移し、失敗時・返却完了時に必ず閉じる。
    spool = SpooledTemporaryFile(max_size=512 * 1024)
    try:
        spool.write(b'{"schemaVersion":1,"documents":[')
        budget = InspectionBudget()
        position = 0
        if await reader.peek() != "]":
            while True:
                docs = []
                while len(docs) < BATCH_DOCUMENTS:
                    docs.append(await reader.value())
                    if await reader.peek() == "]":
                        break
                    await reader.expect(",")
                    if await reader.peek() == "]":
                        raise ValueError("Missing PII document")
                if monotonic() >= deadline:
                    raise PiiUnavailable()
                position = await run_in_threadpool(inspect_to_spool, backend, spool, caller, docs,
                                                   position, deadline, budget)
                if await reader.peek() == "]":
                    break
        await reader.expect("]")
        await reader.expect("}")
        if await reader.peek():
            raise ValueError("Trailing PII input")
        if monotonic() >= deadline:
            raise PiiUnavailable()
        spool.write(b"]}")
        spool.seek(0)
        return SpanResponse(spool)
    except BaseException:
        spool.close()
        raise
