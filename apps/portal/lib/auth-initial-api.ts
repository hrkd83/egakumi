import "server-only";

import { AsyncLocalStorage } from "node:async_hooks";
import type { BetterAuthPlugin } from "better-auth";
import { createAuthMiddleware } from "better-auth/api";
import type { OAuth2Tokens } from "better-auth/oauth2";
import type { JWTVerifyGetKey } from "jose";
import { apiTokenSchema } from "./api-auth/oauth.ts";
import type { InitialPortalApiAuthorization } from "./api-auth/service.ts";
import type { ApiAuthSession } from "./api-auth/session.ts";
import { sha256 } from "./api-auth/settings.ts";

/** 初回ログインで許可するGatewayのスコープと、新規セッションへの保存処理です。 */
export type PortalInitialApiAuthentication = {
  scope: string;
  connect(session: ApiAuthSession, grant: InitialPortalApiAuthorization): Promise<boolean>;
  verificationKey?: JWTVerifyGetKey;
};

type VerifiedIdentity = { entraTenantId: string; entraObjectId: string };
type LoginCallback = {
  captured?: { identity: VerifiedIdentity; grant: InitialPortalApiAuthorization };
};

const callback = new AsyncLocalStorage<LoginCallback>();
const microsoftCallback = "/api/auth/callback/microsoft";

/** トークン交換結果の受け渡しは、実際のMicrosoftコールバックを処理するリクエスト内に限定します。 */
export function withPortalLoginCallback<T>(request: Request, handle: () => Promise<T>): Promise<T> {
  return request.method === "GET" && new URL(request.url).pathname === microsoftCallback
    ? callback.run({}, handle)
    : handle();
}

/** 検証済みIDトークンと同じ交換で得たGateway資格情報だけを、一度限り受け渡します。 */
export function captureInitialApiAuthorization(scope: string, identity: VerifiedIdentity,
  tokens: OAuth2Tokens & { expectedIdTokenNonce?: string }): void {
  const transaction = callback.getStore();
  const expiry = tokens.accessTokenExpiresAt;
  const nonce = tokens.expectedIdTokenNonce;
  const grant = apiTokenSchema.safeParse({ access: tokens.accessToken, refresh: tokens.refreshToken });
  const scopeName = scope.slice(scope.lastIndexOf("/") + 1);
  if (!transaction || transaction.captured || !nonce || !grant.success || tokens.tokenType?.toLowerCase() !== "bearer" ||
      !(expiry instanceof Date) || !Number.isFinite(expiry.getTime()) || expiry.getTime() <= Date.now() ||
      (tokens.scopes && !tokens.scopes.some((value) => value === scope || value === scopeName))) return;
  transaction.captured = { identity, grant: { ...grant.data, accessExpiresAt: expiry, nonceHash: sha256(nonce) } };
}

/** 初回の認可にnonceを結び付け、Better Authが発行した新しいSQLセッションに限りAPI接続を保存します。 */
export function portalInitialApiAuthentication(configuration: PortalInitialApiAuthentication): BetterAuthPlugin {
  return {
    id: "portal-initial-api-authentication",
    init(context) {
      const socialProviders = context.socialProviders.map((provider) => provider.id === "microsoft" ? {
        ...provider,
        requiresIdTokenNonce: true,
        async createAuthorizationURL(data) {
          if (!data.idTokenNonce) throw new Error("ENTRA_SIGN_IN_NONCE_REQUIRED");
          const url = await provider.createAuthorizationURL(data);
          // Better AuthのMicrosoftプロバイダーはstateのnonceを自動でURLに渡しません。
          url.searchParams.set("nonce", data.idTokenNonce);
          return url;
        },
      } satisfies typeof provider : provider);
      return { context: { socialProviders } };
    },
    hooks: {
      after: [{
        matcher: (context) => context.path === "/callback/:id" || context.path === "/callback/microsoft",
        handler: createAuthMiddleware(async (context) => {
          const transaction = callback.getStore();
          const captured = transaction?.captured;
          if (!transaction || !captured) return;
          delete transaction.captured;
          const login = context.context.newSession;
          const { entraTenantId, entraObjectId } = captured.identity;
          if (!login || login.session.userId !== login.user.id || login.user.entraTenantId !== entraTenantId ||
              login.user.entraObjectId !== entraObjectId) return;
          try {
            await configuration.connect({
              sessionId: login.session.id, tenantId: entraTenantId, objectId: entraObjectId,
            }, captured.grant);
          } catch {
            // API接続の保存ができなくても、成立したPortalセッションから再接続できます。
            console.warn("[portal-auth] initial-api-authorization-unavailable");
          }
        }),
      }],
    },
  };
}
