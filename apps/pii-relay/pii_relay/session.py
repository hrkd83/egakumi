"""接続に閉じた Responses の状態。本文・差分・応答履歴を保管しない。"""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import logging
from time import monotonic

from fastapi import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed

from .requests import ImageCounts, ImageHistoryRefresh, Rejected, parse, responses


# Uvicorn の既存ハンドラーを使用。本文、応答 ID、切断理由の自由記述は記録しない。
logger = logging.getLogger(f"uvicorn.{__name__}")
_REJECTION_CODES = frozenset({
    "invalid_request", "text_required", "event_too_large", "response_in_progress",
    "previous_response_not_found", "persistent_state_not_allowed", "unsupported_event",
    "response_already_completed", "forbidden_tool", "forbidden_reference",
    "RESPONSES_IMAGE_LIMIT_EXCEEDED", "relay_busy", "inspection_timeout", "pii_inspection_failed",
})


def _disconnect(peer, code, close):
    if not isinstance(code, int) or not 1000 <= code <= 1015 or code == 1004:
        return f"{peer}_disconnected", "other", close
    reason = f"{peer}_closed" if code in (1000, 1001) else f"{peer}_disconnected"
    return reason, str(int(code)), close


def _rejection(code):
    if code in ("websocket_connection_limit_reached", "authorization_expired"):
        return "expired", code
    if code == "invalid_upstream_event":
        return "upstream_error", code
    return "rejected", code if isinstance(code, str) and code in _REJECTION_CODES else "other"


@dataclass
class Session:
    active: bool = False
    current: str | None = None
    previous: str | None = None
    images: ImageCounts = ImageCounts()
    stop_event: str | None = None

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
            return responses(body, self.images, can_refresh=True) if prior else responses(body)

        if not self.current or body.get("response_id") != self.current or self.stop_event is not None:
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
            self.active, self.stop_event, self.previous = True, None, None
        elif self.current is None or self.current != response_id:
            raise Rejected(400, "response_already_completed")
        elif event != "response.inject":
            self.stop_event = event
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
                # interrupt 後は上流が正常完了を明示した ID だけを引き継ぐ。cancel は常に破棄する。
                status = response.get("status", "completed" if self.stop_event is None else None)
                if self.stop_event != "response.cancel" and status == "completed":
                    self.previous = rid
                else:
                    self.previous, self.images = None, ImageCounts()
                self.active, self.current = False, None
        elif kind in ("error", "response.failed", "response.incomplete", "response.cancelled", "response.canceled"):
            self.active, self.current, self.previous, self.images = False, None, None, ImageCounts()


async def relay(socket, upstream, auth, runtime, connection):
    state = Session()

    async def to_foundry():
        while True:
            try:
                packet = await socket.receive()
            except OSError:
                return "client_error", "receive", 1011
            if packet["type"] == "websocket.disconnect":
                return _disconnect("client", packet.get("code"), 1000)
            raw = packet.get("text")
            if not isinstance(raw, str):
                raise Rejected(400, "text_required")
            # 停止中に別の推論は開始しない。処理中の入力検査と生成中の制御は維持する。
            if connection.get("stopping") and not state.active:
                return "shutdown", "idle", 1012
            connection["responding"] = True
            data, event, response_id, images = await runtime.process(raw, auth, "responses", state)
            auth.validate()
            state.commit(event, response_id, images)
            await upstream.send(data, text=True)
            del packet, raw, data

    async def to_client():
        while True:
            try:
                raw = await upstream.recv()
            except OSError:
                return "upstream_error", "receive", 1011
            if not isinstance(raw, str):
                raise Rejected(502, "invalid_upstream_event")
            try:
                message = parse(raw)
            except Rejected:
                raise Rejected(502, "invalid_upstream_event") from None
            auth.validate()
            state.observe(message)
            if message["type"] == "error":
                error = message.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                with suppress(WebSocketDisconnect, RuntimeError, OSError):
                    await socket.send_text(raw)
                if code not in ("previous_response_not_found", "websocket_connection_limit_reached"):
                    code = "other"
                return "upstream_error", code, 1000
            await socket.send_text(raw)
            if not state.active:
                connection["responding"] = False
                if connection.get("stopping"):
                    return "shutdown", "terminal", 1012
            del message, raw

    tasks = [asyncio.create_task(fn()) for fn in (to_foundry, to_client)]
    try:
        done, _ = await asyncio.wait(tasks, timeout=max(0, auth.deadline - monotonic()),
                                     return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise Rejected(400, "websocket_connection_limit_reached")
        # 同時に終了したときは例外を優先し、次に上流のエラーを採用する。
        results = [task.result() for task in tasks if task in done]
        return results[-1]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def serve(socket, upstream, auth, runtime):
    auth.validate()
    await socket.accept()
    connection = socket.scope.setdefault("state", {})
    close = 1000
    reason, detail = "relay_error", "other"
    try:
        # 認証期限に加え、停止通知時だけ終了期限を設定し、検査中の送信タスクも一緒に止める。
        async with asyncio.timeout(None) as deadline:
            connection["drain_deadline"] = deadline
            reason, detail, close = await relay(socket, upstream, auth, runtime, connection)
    except TimeoutError:
        if deadline.expired():
            reason, detail, close = "shutdown", "timeout", 1012
        else:
            close = 1011
    except WebSocketDisconnect as error:
        reason, detail, close = _disconnect("client", error.code, 1011)
    except ConnectionClosed as error:
        reason, detail, close = _disconnect("upstream", error.rcvd.code if error.rcvd else 1006, 1011)
    except Rejected as error:
        close = 1008
        reason, detail = _rejection(error.code)
        if isinstance(error, ImageHistoryRefresh):
            detail = "image_history_refresh"
        payload = {"code": error.code, "message": error.code}
        if error.code == "previous_response_not_found":
            payload["param"] = "previous_response_id"
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await socket.send_json({"type": "error", "status": error.status, "error": payload})
    except asyncio.CancelledError:
        reason, detail = "cancelled", "task"
        raise
    except Exception:
        close = 1011
    finally:
        connection.pop("drain_deadline", None)
        if connection.get("stopping") and reason == "client_disconnected" and detail == "1012":
            reason, detail = "shutdown", "idle"
        logger.info("PII Responses WebSocket closed reason=%s detail=%s", reason, detail)
        with suppress(WebSocketDisconnect, RuntimeError, OSError):
            await socket.close(code=close)
