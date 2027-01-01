"""内部専用の推論 API。外部指定の URL、クエリ、資格情報は転送しない。"""

import asyncio
from contextlib import asynccontextmanager
from time import monotonic

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.websockets import WebSocketState

from .requests import Rejected
from .runtime import MAX_BODY, MIB, ROUTES, authenticate, resources
from .session import serve


def failure(status, code):
    error = {"code": code}
    if code == "RESPONSES_IMAGE_LIMIT_EXCEEDED":
        error.update(type="invalid_request_error", param="input",
                     message="More than 50 input images must be retained. Split the images across separate requests.")
    return JSONResponse({"error": error}, status_code=status, headers={"Cache-Control": "no-store"})


async def read_body(request, limit, runtime):
    headers = request.headers
    if (len(headers.getlist("content-type")) != 1 or
            headers["content-type"].split(";")[0].strip().lower() != "application/json" or
            len(headers.getlist("content-encoding")) > 1 or
            headers.get("content-encoding", "identity").lower() != "identity"):
        raise Rejected(415, "unsupported_input")
    buf = bytearray()
    try:
        async for chunk in request.stream():
            if len(buf) + len(chunk) > limit:
                raise Rejected(413, "request_too_large")
            if runtime.receiving + runtime.processing + len(chunk) > MAX_BODY:
                raise Rejected(503, "relay_busy")
            buf.extend(chunk)
            runtime.receiving += len(chunk)
        return buf
    finally:
        runtime.receiving -= len(buf)


class ForwardResponse(StreamingResponse):
    def __init__(self, upstream):
        self.upstream = upstream
        allowed = ("content-type", "retry-after", "retry-after-ms", "x-request-id", "x-ms-request-id",
                   "x-ratelimit-remaining-tokens", "x-ratelimit-remaining-requests")
        headers = {k: upstream.headers[k] for k in allowed if k in upstream.headers}
        headers["cache-control"] = "no-store"
        super().__init__(upstream.aiter_bytes(), status_code=upstream.status_code, headers=headers)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.upstream.aclose()


def create_app(factory=resources):
    @asynccontextmanager
    async def lifespan(app):
        async with factory() as runtime:
            app.state.runtime = runtime
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.get("/healthz")
    async def health():
        return {"ready": True}

    @app.post("/internal/pii/{operation}")
    async def inference(operation: str, request: Request):
        runtime = app.state.runtime
        try:
            auth = authenticate(request, runtime.key)
            if operation not in ROUTES:
                raise Rejected(404, "unknown_operation")
            profile, target, path = ROUTES[operation]
            limit = 4 * MIB if auth.mask and profile != "responses" else MAX_BODY
            async with asyncio.timeout(min(230, auth.deadline - monotonic())):
                raw = await read_body(request, limit, runtime)
                data, *_ = await runtime.process(raw, auth, profile)
                del raw
                headers = await runtime.headers()
                headers.update({"Content-Type": "application/json", "Accept-Encoding": "identity"})
                auth.validate()
                # 単独の Request を使い、共有クライアントに保存された Cookie を付けない。
                prepared = httpx.Request("POST", runtime.origins[target] + path, headers=headers, content=data)
                upstream = await runtime.client.send(prepared, stream=True)
                if upstream.is_redirect:
                    await upstream.aclose()
                    raise Rejected(502, "unexpected_redirect")
                return ForwardResponse(upstream)
        except Rejected as error:
            return failure(error.status, error.code)
        except TimeoutError:
            return failure(504, "relay_timeout")
        except Exception:
            return failure(502, "relay_unavailable")

    @app.websocket("/internal/responses-ws")
    async def responses_socket(socket: WebSocket):
        runtime = app.state.runtime
        try:
            auth = authenticate(socket, runtime.key)
            if socket.scope.get("subprotocols"):
                raise Rejected()
            async with runtime.connect(await runtime.headers(websocket=True)) as upstream:
                await serve(socket, upstream, auth, runtime)
        except Exception:
            if socket.application_state != WebSocketState.DISCONNECTED:
                await socket.close(code=1008)

    return app


app = create_app()
