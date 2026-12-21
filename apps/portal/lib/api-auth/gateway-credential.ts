import "server-only";

import { Kysely, sql } from "kysely";
import { getAuthDatabase } from "../auth-database.ts";
import { activeSession } from "./store.ts";
import type { ApiAuthSession } from "./session.ts";
import { subscriptionKeySchema, type TryAuthentication } from "./try-credential.ts";
import { apiTokenSchema } from "./oauth.ts";
import { ApiAuthenticationError } from "./settings.ts";
import { getPortalApiAuthentication, type PortalBearer } from "./service.ts";

export { ApiAuthenticationError };

/** Microsoftが検証したPortalの本人です。 */
export type GatewayActor = { sessionId?: string; tenantId: string; objectId: string };

/** サーバー内で確定した一方の認証方式です。反射防止のため送信値を保持します。 */
export type GatewayCredential = {
  value: string; headers: { Authorization: string }; bearer: PortalBearer;
} | {
  value: string; headers: Record<string, string>; bearer?: undefined; session?: ApiAuthSession;
};

/** 配備で指定された購読ヘッダーが認証・転送制御・内部メタデータを上書きしないようにします。 */
export function gatewayKeyHeader(configured = process.env.PORTAL_GATEWAY_KEY_HEADER ?? "api-key"): string {
  const name = configured.toLowerCase();
  if (!/^[a-z0-9-]{1,128}$/.test(name) ||
      /^(?:authorization|proxy-authorization|host|cookie|origin|referer|accept|content-type|content-length|connection|upgrade|transfer-encoding|user-agent|forwarded|mcp-session-id|mcp-protocol-version)$/.test(name) ||
      /^(?:x-core-|x-portal-|x-forwarded-|sec-|x-ms-|x-appgw-|x-pii-)/.test(name) ||
      (name.startsWith("x-gateway-") && name !== "x-gateway-key")) {
    throw new ApiAuthenticationError("ApiAuthenticationUnavailable", 503);
  }
  return name;
}

/** 公開サンプルのヘッダーから資格情報を除き、今回選択した方式を一つだけ設定します。 */
export function gatewayExecutionHeaders(example: HeadersInit, credential: GatewayCredential): Headers {
  const headers = new Headers(example);
  headers.delete("api-key");
  headers.delete("x-gateway-key");
  headers.delete("ocp-apim-subscription-key");
  headers.delete("Authorization");
  for (const [name, value] of Object.entries(credential.headers)) headers.set(name, value);
  return headers;
}

/** 本人確認済みの要求から指定方式だけを解決します。購読キーを拒否された場合もBearerへ切り替えません。 */
export async function resolveGatewayCredential(request: Request, actor: GatewayActor, origin: string,
  resolveBearer?: () => Promise<PortalBearer>, authentication: TryAuthentication = "bearer", keyHeader?: string): Promise<GatewayCredential> {
  const key = request.headers.get("api-key");
  if (request.headers.has("authorization") || request.headers.has("ocp-apim-subscription-key") || request.headers.has("x-gateway-key") ||
      (authentication === "bearer" && key !== null)) {
    throw new ApiAuthenticationError("ApiAuthorizationInvalid", 400);
  }
  if (authentication === "subscription") {
    const parsed = subscriptionKeySchema.safeParse(key);
    if (!parsed.success || !actor.sessionId || !actor.tenantId || !actor.objectId) {
      throw new ApiAuthenticationError("ApiAuthorizationInvalid", 400);
    }
    const url = new URL(origin);
    if (url.protocol !== "https:" || url.origin !== origin) throw new ApiAuthenticationError("ApiAuthenticationUnavailable", 503);
    const session = { sessionId: actor.sessionId, tenantId: actor.tenantId, objectId: actor.objectId };
    return { value: parsed.data, headers: { [gatewayKeyHeader(keyHeader)]: parsed.data }, session };
  }
  if (authentication !== "bearer") throw new ApiAuthenticationError("ApiAuthorizationInvalid", 400);
  let bearer: PortalBearer;
  try { bearer = resolveBearer ? await resolveBearer() : await readGatewayBearer(request, actor, origin); }
  catch (error) {
    if (error instanceof ApiAuthenticationError) throw error;
    throw new ApiAuthenticationError("ApiAuthenticationUnavailable", 503);
  }
  if (!apiTokenSchema.shape.access.safeParse(bearer.value).success ||
      bearer.binding.objectId !== actor.objectId || bearer.binding.tenantId !== actor.tenantId) {
    throw new ApiAuthenticationError("ApiAuthenticationRequired", 401);
  }
  return { value: bearer.value, headers: { Authorization: `Bearer ${bearer.value}` }, bearer };
}

/** Bearerを送る直前に、既存のHTTP認可と同じPortal sessionと固定宛先を確認します。 */
export async function readGatewayBearer(request: Request, actor: GatewayActor, origin: string): Promise<PortalBearer> {
  const service = getPortalApiAuthentication();
  if (origin !== service.settings.gatewayOrigin) throw new ApiAuthenticationError("ApiAuthenticationUnavailable", 503);
  const { requireApiAuthSession } = await import("./session.ts");
  const session = await requireApiAuthSession(request.headers);
  if (session.tenantId !== actor.tenantId || session.objectId !== actor.objectId) {
    throw new ApiAuthenticationError("ApiAuthenticationRequired", 401);
  }
  return service.bearer(session);
}

let database: Kysely<Record<string, unknown>> | undefined;

/** 購読キーの試用中もPortalのログアウトと期限切れを反映します。API用のOAuth接続は要求しません。 */
async function stillAuthorized(credential: GatewayCredential): Promise<boolean> {
  if (credential.bearer) return getPortalApiAuthentication().stillAuthorized(credential.bearer);
  if (!credential.session) return false;
  database ??= new Kysely({ dialect: getAuthDatabase().dialect });
  const { rows } = await sql`SELECT 1 AS authorized WHERE EXISTS(${activeSession(credential.session)})`.execute(database);
  return rows.length === 1;
}

/** 長時間の操作では資格情報の期限と共有SQLの失効を監視します。 */
export function watchGatewayCredential(credential: GatewayCredential, lifetime: AbortSignal): AbortSignal {
  const bearer = credential.bearer;
  const ended = new AbortController();
  const signal = AbortSignal.any(bearer
    ? [lifetime, ended.signal, AbortSignal.timeout(Math.max(0, bearer.expiresAt - Date.now()))]
    : [lifetime, ended.signal]);
  let timer: ReturnType<typeof setTimeout> | undefined;
  function stop() { clearTimeout(timer); }
  async function check() {
    let timeout: ReturnType<typeof setTimeout> | undefined;
    try {
      const authorized = await Promise.race([
        stillAuthorized(credential),
        new Promise<boolean>((resolve) => { timeout = setTimeout(() => resolve(false), 2_000); }),
      ]);
      if (!authorized) ended.abort();
    } catch { ended.abort(); }
    finally { clearTimeout(timeout); }
    if (!signal.aborted) timer = setTimeout(check, 5_000);
  }
  signal.addEventListener("abort", stop, { once: true });
  if (!signal.aborted) timer = setTimeout(check, 5_000);
  return signal;
}

/** 複数要求を含む操作では、後続要求の前にも本人と失効を確認します。 */
export async function assertGatewayCredential(credential: GatewayCredential): Promise<void> {
  if (!await stillAuthorized(credential)) {
    throw new ApiAuthenticationError("ApiAuthenticationRequired", 401);
  }
}

/** APIの再接続や運用障害を呼出し元の固定応答に区別します。 */
export function apiAuthenticationFailure(error: unknown): { code: "InvalidRequest" | "ApiAuthenticationRequired" | "ApiAuthenticationBusy" | "ApiAuthenticationUnavailable"; status: number } | undefined {
  if (!(error instanceof ApiAuthenticationError)) return undefined;
  if (error.status === 400) return { code: "InvalidRequest", status: 400 };
  if (error.status === 401) return { code: "ApiAuthenticationRequired", status: 401 };
  if (error.status === 409) return { code: "ApiAuthenticationBusy", status: 409 };
  return { code: "ApiAuthenticationUnavailable", status: 503 };
}
