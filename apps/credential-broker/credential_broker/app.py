"""APIM専用の内部HTTP入口。検証済み主体は共有鍵の検証後に利用する。"""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import logging
import re
from time import monotonic
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .caller import UserCaller, storage_fields
from .cm import CmClient
from .codex_catalog import CatalogUnavailable, models_response
from .identity import OidcClient
from .obo import GraphOboClient, GraphOboError
from .pii_language import LanguageRejected
from .pii_stream import mask_response_stream, unique_fields
from .pii_reuse import INSPECTION_SECONDS, PiiDetectionError, PiiLimitError, PiiUnavailable, configure_pii_logging
from .service import BrokerError, BrokerService, COOKIE_NAME, browser_cookie
from .settings import Settings


def _accepts_html(request):
    for header in request.headers.getlist("accept"):
        for item in header.lower().split(","):
            media, *params = (part.strip() for part in item.split(";"))
            if media == "text/html" and not any(re.fullmatch(r"q\s*=\s*0(?:\.0*)?", p) for p in params):
                return True
    return False


def _identity_failure_page(error):
    """ブラウザーには固定の案内だけを返し、認証情報や例外の内容を埋め込まない。"""
    if error.code == "ConnectionBusy":
        title = "接続手続きが重なりました"
        guidance = ("先に開いた認証画面があれば、そちらで手続きを完了してください。"
                    "その画面がない場合は、少し待ってから元のアプリで新しく接続を開始してください。")
    elif error.status >= 500:
        title = "接続処理を完了できませんでした"
        guidance = "少し待ってから元のアプリで接続をやり直してください。繰り返し失敗する場合は管理者にお問い合わせください。"
    else:
        title = "サインインを完了できませんでした"
        guidance = "元のアプリに戻り、新しく接続を開始してください。"
    # Gateway の認証画面と同じ固定スタイルだけを許可する。
    return HTMLResponse(
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title><style>"
        "body{margin:0;background:#f5f7fa;color:#17212f;font:16px/1.7 system-ui,'Segoe UI',Meiryo,sans-serif}"
        "main{width:calc(100% - 96px);max-width:560px;margin:12vh auto;padding:32px;background:#fff;"
        "border:1px solid #dce2ea;border-radius:12px}h1{font-size:24px;margin:0 0 16px}p{margin:12px 0}.note{color:#536273}"
        f"</style></head><body><main><h1>{title}</h1><p>{guidance}</p>"
        '<p class="note">この画面は再読み込みせずに閉じてください。</p></main></body></html>',
        status_code=error.status,
        headers={"Content-Security-Policy": "default-src 'none'; style-src 'sha256-sW+Jn+uvubXbyJYiYspKM3vOMHTDi4pkHTN0TjRi4EU='; "
                 "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"})


def create_app(service=None, *, pii_backend=None):
    @asynccontextmanager
    async def lifespan(app):
        graph_obo = None
        oidc = None
        pii = pii_backend
        try:
            if service is None:
                from .store import SqlStore
                settings = Settings.from_environment()
                store = SqlStore.from_environment()
                store.ensure_ready()
                if settings.graph_obo:
                    graph_obo = GraphOboClient.from_settings(settings)
                oidc = OidcClient(settings.public_origin, managed_identity_client_id=settings.oidc_managed_identity_client_id)
                app.state.broker = BrokerService(settings, store, oidc, CmClient(settings), graph_obo=graph_obo)
                from .pii_backend import PiiBackend
                pii = PiiBackend.from_environment(settings)
            else:
                service.store.ensure_ready()
                app.state.broker = service
            app.state.pii = pii
            app.state.pii_capacity = asyncio.Semaphore(4)
        except Exception:
            # 起動失敗時も、SQL接続文字列や認証処理の詳細をログへ出しません。
            raise RuntimeError("Credential broker initialization failed") from None
        try:
            yield
        finally:
            if pii is not None and service is None:
                pii.close()
            if oidc is not None:
                oidc.close()
            if graph_obo is not None:
                graph_obo.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # HTTPライブラリの詳細ログへOAuth queryや内部資格情報を出しません。
    for name in ("httpx", "httpcore", "msal", "azure"):
        logging.getLogger(name).setLevel(logging.WARNING)
    configure_pii_logging()

    @app.middleware("http")
    async def boundary(request, call_next):
        request.state.request_id = str(uuid4())
        try:
            if request.url.path not in (
                "/health", "/health/gateway-caller-v1", "/health/pii-masking-v1", "/health/pii-masking-v2"
            ):
                values = [value.decode("latin-1") for key, value in request.scope["headers"] if key.lower() == b"x-core-broker-key"]
                if len(values) != 1:
                    raise BrokerError("BrokerAuthenticationRequired", 401)
                app.state.broker.authenticate(values[0])
            response = await call_next(request)
        except BrokerError as error:
            response = JSONResponse({"error": {"code": error.code}, "requestId": request.state.request_id}, status_code=error.status)
        except Exception:
            response = JSONResponse({"error": {"code": "ConnectionUnavailable"}, "requestId": request.state.request_id}, status_code=503)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if response.status_code == 429:
            response.headers["Retry-After"] = "60"
        return response

    @app.exception_handler(BrokerError)
    async def expected_error(request, error):
        return JSONResponse({"error": {"code": error.code}, "requestId": request.state.request_id}, status_code=error.status)

    def one_header(request, name, *, required=True):
        values = [value.decode("latin-1") for key, value in request.scope["headers"] if key.lower() == name.lower().encode()]
        if len(values) != 1 or (required and not values[0]):
            raise BrokerError("ConnectionNotAuthorized", 403)
        return values[0]

    def query_values(request):
        keys = list(request.query_params.keys())
        if any(len(request.query_params.getlist(key)) != 1 for key in keys):
            raise BrokerError("ConnectionNotAuthorized", 403)
        return dict(request.query_params)

    def trusted_caller(request):
        """ユーザーと購読のヘッダーを混在させず、別の型で返す。"""
        names = {key.lower() for key, _ in request.scope["headers"]}
        if b"x-core-caller-id" in names:
            if b"x-core-subscription-id" in names:
                raise BrokerError("ConnectionNotAuthorized", 403)
            try:
                return UserCaller.parse(one_header(request, "X-Core-Caller-Id"))
            except (TypeError, ValueError):
                raise BrokerError("ConnectionNotAuthorized", 403) from None
        return one_header(request, "X-Core-Subscription-Id")

    async def body(request, required, *, limit=32768):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > limit:
                if limit != 32768:
                    raise BrokerError("PiiInputTooLarge", 413)
                raise BrokerError("InvalidRequest", 400)
            raw.extend(chunk)
        try:
            import json
            value = json.loads(raw, object_pairs_hook=unique_fields)
        except (ValueError, UnicodeError):
            raise BrokerError("InvalidRequest", 400) from None
        if not isinstance(value, dict) or set(value) != set(required):
            raise BrokerError("InvalidRequest", 400)
        return value

    @app.get("/health")
    def health():
        if not app.state.broker.store.health():
            raise BrokerError()
        return {"status": "ok"}

    @app.get("/health/gateway-caller-v1")
    def gateway_caller_health():
        """検証済みユーザー主体を保存できるSQL版と列を毎回確認する。"""
        app.state.broker.store.ensure_ready()
        return {"status": "ok"}

    @app.get("/health/pii-masking-v1")
    @app.get("/health/pii-masking-v2")
    def pii_health():
        if app.state.pii is None:
            raise BrokerError("PiiMaskingUnavailable", 503)
        app.state.pii.ensure_ready()
        return {"status": "ok"}

    @app.get("/internal/codex/models")
    def codex_models(request: Request):
        # 共有鍵は boundary で照合済み。APIM が検証した主体の形式も確認する。
        try:
            storage_fields(trusted_caller(request))
        except ValueError:
            raise BrokerError("ConnectionNotAuthorized", 403) from None
        params = request.query_params
        if set(params) != {"client_version"} or len(params.getlist("client_version")) != 1:
            raise BrokerError("InvalidRequest", 400)
        try:
            return JSONResponse(models_response(params["client_version"]))
        except CatalogUnavailable:
            raise BrokerError("CatalogUnavailable", 503) from None
        except ValueError:
            raise BrokerError("InvalidRequest", 400) from None

    async def pii_slot():
        # 鍵は共通ミドルウェアで照合済み。満杯の場合に本文を読み込んで待機しない。
        if app.state.pii is None or app.state.pii_capacity.locked():
            raise BrokerError("PiiMaskingUnavailable", 503)
        async with app.state.pii_capacity:
            yield

    @app.post("/internal/pii/mask-spans")
    @app.post("/internal/pii/mask-response-spans")
    async def mask_spans(request: Request, _slot=Depends(pii_slot, scope="request")):
        # 座標を読み出す spool を閉じ、送信を終えるまで request スコープが枠を保持する。
        deadline = monotonic() + INSPECTION_SECONDS
        try:
            if request.url.path == "/internal/pii/mask-response-spans":
                return await mask_response_stream(request.stream(), app.state.pii, deadline)
            value = await body(request, ("schemaVersion", "callerId", "documents"), limit=8 * 1024 * 1024)
            return await run_in_threadpool(app.state.pii.mask_spans, value, deadline=deadline)
        except PiiLimitError:
            raise BrokerError("PiiInputTooLarge", 413) from None
        except LanguageRejected:
            raise BrokerError("PiiDocumentRejected", 422) from None
        except PiiUnavailable:
            raise BrokerError("PiiMaskingUnavailable", 503) from None
        except PiiDetectionError:
            raise BrokerError("InvalidPiiDetectionResult", 502) from None
        except ValueError:
            raise BrokerError("InvalidPiiInput", 400) from None

    @app.post("/v1/start")
    async def start(request: Request):
        value = await body(request, ("providerName",))
        return await run_in_threadpool(app.state.broker.start, value["providerName"], trusted_caller(request))

    @app.post("/v1/challenge")
    async def challenge(request: Request):
        value = await body(request, ("providerName", "connectionSession", "reason"))
        return await run_in_threadpool(app.state.broker.challenge, value["providerName"],
            trusted_caller(request), value["connectionSession"], value["reason"])

    @app.post("/v1/launch")
    async def launch(request: Request):
        value = await body(request, ("transactionId", "launch"))
        result, cookie = await run_in_threadpool(app.state.broker.launch, value["transactionId"], value["launch"], one_header(request, "Origin"))
        response = JSONResponse(result)
        response.set_cookie(COOKIE_NAME, cookie, max_age=app.state.broker.settings.transaction_ttl,
            httponly=True, secure=True, samesite="lax", path="/")
        return response

    @app.get("/v1/identity-callback")
    def identity_callback(request: Request):
        try:
            query = query_values(request)
            cookie = browser_cookie(one_header(request, "Cookie"))
            location = app.state.broker.identity_callback(query, cookie)
            return RedirectResponse(location, status_code=303)
        except Exception as error:
            if not _accepts_html(request):
                raise
            return _identity_failure_page(error if isinstance(error, BrokerError) else BrokerError())

    @app.get("/v1/status")
    def status(request: Request):
        query = query_values(request)
        if set(query) != {"transactionId"}:
            raise BrokerError("InvalidRequest", 400)
        return app.state.broker.status(query["transactionId"], one_header(request, "X-Core-Connection-Poll"),
            trusted_caller(request))

    @app.post("/v1/logout")
    async def logout(request: Request):
        value, sub = await session_body(request)
        return await run_in_threadpool(app.state.broker.logout, value["connectionSession"], sub)

    async def session_body(request, extra=()):
        sub = trusted_caller(request)
        field = "callerId" if isinstance(sub, UserCaller) else "subscriptionId"
        value = await body(request, ("connectionSession", field, *extra))
        expected = sub.caller_id if isinstance(sub, UserCaller) else sub
        if value[field] != expected:
            raise BrokerError("ConnectionNotAuthorized", 403)
        return value, sub

    @app.post("/v2/session/authorize")
    async def authorize(request: Request):
        value, sub = await session_body(request, ("profileName",))
        return await run_in_threadpool(app.state.broker.authorize, value["connectionSession"], sub, value["profileName"])

    @app.post("/v2/session/use")
    async def use(request: Request):
        value, sub = await session_body(request, ("profileName", "verifiedOwnerId", "apiId", "operationId"))
        return await run_in_threadpool(app.state.broker.use, value["connectionSession"], sub,
            value["profileName"], value["verifiedOwnerId"], value["apiId"], value["operationId"])

    @app.post("/v1/graph/obo")
    async def graph_obo_exchange(request: Request):
        caller = trusted_caller(request)
        if not isinstance(caller, UserCaller):
            raise BrokerError("ConnectionNotAuthorized", 403)
        if request.url.query:
            raise BrokerError("InvalidRequest", 400)
        value = await body(request, ("assertion",))
        try:
            token = await run_in_threadpool(app.state.broker.graph_token, value["assertion"], caller)
        except GraphOboError as error:
            codes = {401: "GraphReauthenticationRequired", 403: "GraphAccessDenied", 503: "GraphOboUnavailable"}
            result = {"error": {"code": codes[error.status]}, "requestId": request.state.request_id}
            if error.claims:
                result["claims"] = error.claims
            return JSONResponse(result, status_code=error.status)
        return {"accessToken": token}

    @app.post("/v2/session/commit")
    async def commit_rotation(request: Request):
        value, sub = await session_body(request, ("rotationId", "candidateSession", "fromGeneration"))
        return await run_in_threadpool(app.state.broker.commit_rotation, value["connectionSession"], sub,
            value["rotationId"], value["candidateSession"], value["fromGeneration"])

    @app.post("/v2/session/logout-all")
    async def logout_all(request: Request):
        value, sub = await session_body(request)
        return await run_in_threadpool(app.state.broker.logout_all, value["connectionSession"], sub)

    @app.post("/v2/session/disconnect")
    async def disconnect(request: Request):
        value, sub = await session_body(request)
        result = await run_in_threadpool(app.state.broker.disconnect, value["connectionSession"], sub)
        return JSONResponse(result, status_code=202 if result["status"] == "disconnect_pending" else 200)

    @app.post("/v2/connection/status")
    async def connection_status(request: Request):
        value, sub = await session_body(request, ("profileName",))
        return await run_in_threadpool(app.state.broker.connection_status, value["connectionSession"], sub, value["profileName"])

    @app.post("/v1/callback-context")
    async def callback_context(request: Request):
        value = await body(request, ("transactionId", "state", "cookie"))
        return await run_in_threadpool(app.state.broker.callback_context, value["transactionId"], value["state"], value["cookie"])

    @app.post("/v1/complete")
    async def complete(request: Request):
        value = await body(request, ("transactionId", "callbackTicket", "verifiedOwnerId"))
        return await run_in_threadpool(app.state.broker.complete, value["transactionId"], value["callbackTicket"], value["verifiedOwnerId"])

    return app


app = create_app()
