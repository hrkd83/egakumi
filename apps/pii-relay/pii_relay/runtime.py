"""内部要求の認証、検査と Foundry 接続の境界。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import hmac
import os
import re
from time import monotonic, time

import httpx
from azure.identity.aio import ManagedIdentityCredential
from websockets.asyncio.client import connect

from .masking import MaskError, _check_subject, create_backend, mask_payload
from .pii_language import COGNITIVE_SCOPE
from .requests import Rejected, encode, parse, rest

MIB = 1024 * 1024
MAX_BODY = 500 * MIB
MAX_EVENT = 32 * MIB
ROUTES = {
    "responses-create": ("responses", "language", "/openai/v1/responses"),
    "chat-completions": ("chat", "language", "/openai/v1/chat/completions"),
    "image-generate": ("prompt", "creative", "/openai/v1/images/generations?api-version=preview"),
    "flux2-flex-generate": ("prompt", "flux", "/providers/blackforestlabs/v1/flux-2-flex?api-version=preview"),
    "flux2-pro-generate": ("prompt", "flux", "/providers/blackforestlabs/v1/flux-2-pro?api-version=preview"),
}


@dataclass(frozen=True)
class Authorization:
    subject: str
    mask: bool
    deadline: float

    def validate(self):
        if monotonic() >= self.deadline:
            raise Rejected(401, "authorization_expired")


def authenticate(request, key):
    def header(name):
        values = request.headers.getlist("x-core-pii-" + name)
        if len(values) != 1 or not values[0].isascii():
            raise Rejected(403, "access_denied")
        return values[0]

    if request.url.query or not hmac.compare_digest(key, header("key")):
        raise Rejected(403, "access_denied")
    subject, mask, expires = header("caller"), header("mask"), header("expires")
    if mask not in ("true", "false") or not re.fullmatch(r"[0-9]{1,11}", expires):
        raise Rejected(403, "access_denied")
    try:
        _check_subject(subject)
    except MaskError:
        raise Rejected(403, "access_denied") from None
    result = Authorization(subject, mask == "true", monotonic() + min(3600, int(expires) - time()))
    result.validate()
    return result


def origin(name):
    value = os.environ[name].rstrip("/")
    suffix = "services.ai.azure.com" if name == "PII_FLUX_ORIGIN" else "openai.azure.com"
    if not value.startswith("https://") or not re.fullmatch(
            r"[a-z0-9][a-z0-9-]{0,62}\." + re.escape(suffix), value.removeprefix("https://")):
        raise ValueError("Invalid Foundry origin")
    return value


class FixedConnection(connect):
    def process_redirect(self, exc):
        # 接続時の認証ヘッダーを別の場所へ転送しない。
        return exc


class Runtime:
    def __init__(self, key, backend, credential, client, origins, socket_factory=FixedConnection):
        self.key = key
        self.backend = backend
        self.credential = credential
        self.client = client
        self.origins = origins
        self.socket_factory = socket_factory
        self.processing = 0
        self.receiving = 0
        self.pending = set()

    async def headers(self, websocket=False):
        # Microsoft の WebSocket 手順と既存 REST の audience を使い分ける。
        scope = "https://ai.azure.com/.default" if websocket else COGNITIVE_SCOPE
        token = await self.credential.get_token(scope)
        return {"Authorization": "Bearer " + token.token}

    def connect(self, headers):
        url = self.origins["language"].replace("https://", "wss://") + ROUTES["responses-create"][2]
        return self.socket_factory(url, additional_headers=headers, proxy=None, compression=None,
                                   max_size=MAX_EVENT, max_queue=2, open_timeout=15, close_timeout=3)

    def _prepare(self, raw, auth, profile, state, deadline):
        auth.validate()
        body = parse(raw)
        if state is None:
            rest(body, profile)
            event, response_id, images = None, None, 0
        else:
            event, response_id = body.get("type"), body.get("response_id")
            images = state.prepare(body)
        if auth.mask and event not in ("response.cancel", "response.interrupt"):
            try:
                body = mask_payload(body, profile, auth.subject, self.backend, deadline=deadline)
            except MaskError as error:
                raise Rejected(error.status_code, "pii_inspection_failed") from None
        return encode(body), event, response_id, images

    async def process(self, raw, auth, profile, state=None):
        # 待機中の接続は数えず、処理中の入力バイト数を制限。切断後の実行中の検査も含む。
        size = max(64 * 1024, len(raw.encode()) if isinstance(raw, str) else len(raw))
        if state is not None and size > MAX_EVENT:
            raise Rejected(413, "event_too_large")
        if self.receiving + self.processing + size > MAX_BODY:
            raise Rejected(503, "relay_busy")
        deadline = min(monotonic() + 180, auth.deadline)
        task = asyncio.create_task(asyncio.to_thread(
            self._prepare, raw, auth, profile, replace(state) if state is not None else None, deadline))
        self.processing += size
        self.pending.add(task)

        def done(t):
            self.processing -= size
            self.pending.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(done)
        try:
            async with asyncio.timeout(max(0, deadline - monotonic())):
                return await asyncio.shield(task)
        except TimeoutError:
            raise Rejected(503, "inspection_timeout") from None


@asynccontextmanager
async def resources():
    key = os.environ["PII_INGRESS_KEY"]
    if not re.fullmatch(r"[\x21-\x7e]{32,256}", key) or key == os.environ.get("PII_RECEIPT_KEY"):
        raise ValueError("Invalid PII ingress key")
    origins = {name: origin(f"PII_{name.upper()}_ORIGIN") for name in ("language", "creative", "flux")}
    async with ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"], retry_total=0) as token, \
            httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(240, connect=10)) as http:
        runtime = Runtime(key, create_backend(), token, http, origins)
        try:
            yield runtime
        finally:
            await asyncio.gather(*runtime.pending, return_exceptions=True)
            await asyncio.to_thread(runtime.backend.close)
