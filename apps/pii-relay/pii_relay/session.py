"""接続に閉じた Responses の状態。本文・差分・応答履歴を保管しない。"""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic

from fastapi import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed

from .requests import Rejected, parse, responses


@dataclass
class Session:
    active: bool = False
    current: str | None = None
    previous: str | None = None
    images: int = 0
    interrupted: bool = False

    def prepare(self, body):
        event = body.get("type")
        if event == "response.create":
            if self.active:
                raise Rejected(400, "response_in_progress")
            prior = body.get("previous_response_id")
            if prior is not None and prior != self.previous:
                raise Rejected(400, "previous_response_not_found")
            model = body.get("model")
            if not isinstance(model, str) or not model.strip() or len(model) > 512:
                raise Rejected()
            if not isinstance(body.get("generate", True), bool):
                raise Rejected()
            if (any(body.get(k) is not None for k in ("conversation", "stream_id"))
                    or body.get("background") is not None and body["background"] is not False):
                raise Rejected(403, "persistent_state_not_allowed")
            body["store"] = False
            body.pop("stream", None)
            body.pop("background", None)
            return responses(body, self.images if prior else 0)

        if not self.current or body.get("response_id") != self.current or self.interrupted:
            raise Rejected()
        fields = {"type", "response_id"}
        if event == "response.inject":
            items = body.get("input")
            if (body.keys() != fields | {"input"} or not isinstance(items, list) or not items
                    or any(not isinstance(item, dict) or item.get("type") != "function_call_output"
                           for item in items)):
                raise Rejected()
            return responses(body, self.images)
        if event == "response.interrupt" and body.get("mode") == "discard_partial_items":
            fields.add("mode")
        elif event != "response.cancel":
            raise Rejected(400, "unsupported_event")
        if body.keys() != fields:
            raise Rejected()
        return self.images

    def commit(self, event, response_id, images):
        # 検査中に上流で生成が完了した場合は、別の生成へ追加入力を流さない。
        if event == "response.create":
            self.active, self.interrupted, self.previous = True, False, None
        elif self.current is None or self.current != response_id:
            raise Rejected(400, "response_already_completed")
        elif event != "response.inject":
            self.interrupted = True
        self.images = images

    def observe(self, data):
        kind = data.get("type")
        if not isinstance(kind, str):
            raise Rejected(502, "invalid_upstream_event")
        if kind in ("response.created", "response.completed"):
            response = data.get("response")
            rid = response.get("id") if isinstance(response, dict) else None
            if (not self.active or not isinstance(rid, str) or not rid.strip() or len(rid) > 512
                    or self.current and (kind == "response.created" or self.current != rid)):
                raise Rejected(502, "invalid_upstream_event")
            if kind == "response.created":
                self.current = rid
            else:
                if not self.interrupted and response.get("status", "completed") == "completed":
                    self.previous = rid
                self.active, self.current = False, None
        elif kind in ("error", "response.failed", "response.incomplete", "response.cancelled", "response.canceled"):
            self.active, self.current, self.previous, self.images = False, None, None, 0


async def relay(socket, upstream, auth, runtime):
    state = Session()

    async def to_foundry():
        while True:
            packet = await socket.receive()
            if packet["type"] == "websocket.disconnect":
                return
            raw = packet.get("text")
            if not isinstance(raw, str):
                raise Rejected(400, "text_required")
            data, event, response_id, images = await runtime.process(raw, auth, "responses", state)
            auth.validate()
            state.commit(event, response_id, images)
            await upstream.send(data, text=True)
            del packet, raw, data

    async def to_client():
        while True:
            raw = await upstream.recv()
            if not isinstance(raw, str):
                raise Rejected(502, "invalid_upstream_event")
            try:
                message = parse(raw)
            except Rejected:
                raise Rejected(502, "invalid_upstream_event") from None
            auth.validate()
            state.observe(message)
            await socket.send_text(raw)
            if message["type"] == "error":
                return
            del message, raw

    tasks = [asyncio.create_task(fn()) for fn in (to_foundry, to_client)]
    try:
        done, _ = await asyncio.wait(tasks, timeout=max(0, auth.deadline - monotonic()),
                                     return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise Rejected(400, "websocket_connection_limit_reached")
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve(socket, upstream, auth, runtime):
    auth.validate()
    await socket.accept()
    close = 1000
    try:
        await relay(socket, upstream, auth, runtime)
    except (WebSocketDisconnect, ConnectionClosed):
        close = 1011
    except Rejected as error:
        close = 1008
        detail = {"code": error.code, "message": error.code}
        if error.code == "previous_response_not_found":
            detail["param"] = "previous_response_id"
        with suppress(WebSocketDisconnect, RuntimeError):
            await socket.send_json({"type": "error", "status": error.status, "error": detail})
    except Exception:
        close = 1011
    finally:
        with suppress(WebSocketDisconnect, RuntimeError):
            await socket.close(code=close)
