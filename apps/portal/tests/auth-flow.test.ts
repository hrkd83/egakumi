import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { test } from "node:test";
import { betterAuth } from "better-auth";
import { memoryAdapter } from "better-auth/adapters/memory";
import { generateKeyPair, SignJWT } from "jose";
import { createMicrosoftProfileResolver } from "../lib/auth-identity.ts";
import { createPortalAuthOptions } from "../lib/auth-options.ts";
import { withPortalLoginCallback } from "../lib/auth-initial-api.ts";
import type { InitialPortalApiAuthorization } from "../lib/api-auth/service.ts";
import type { ApiAuthSession } from "../lib/api-auth/session.ts";

/** 検証用レスポンスのCookieから、次のリクエストに送る値だけを作ります。 */
function responseCookies(response: Response): string {
  return response.headers.getSetCookie().map((cookie) => cookie.split(";", 1)[0]).join("; ");
}

test("初回のMicrosoftコード交換だけで、その応答が作ったPortalセッションへGatewayの認可を渡す", async (context) => {
  const tenantId = "11111111-1111-4111-8111-111111111111";
  const clientId = "22222222-2222-4222-8222-222222222222";
  const objectId = "33333333-3333-4333-8333-333333333333";
  const gatewayScope = "api://00000000-0000-0000-0000-000000000000/Gateway.Invoke";
  const baseURL = "https://portal.example.invalid";
  const database: Record<string, Record<string, unknown>[]> = {
    portalUser: [], portalAccount: [], portalSession: [], portalVerification: [],
  };
  const keys = await generateKeyPair("RS256");
  const saved: Array<{ session: ApiAuthSession; grant: InitialPortalApiAuthorization }> = [];
  const options = createPortalAuthOptions({
    baseURL, secret: "integration-test-only-32-character-secret", microsoftTenantId: tenantId,
    microsoftClientId: clientId, authIdentityClientId: randomUUID(),
  }, memoryAdapter(database), async () => "synthetic-portal-client-assertion", {
    scope: gatewayScope, verificationKey: async () => keys.publicKey,
    connect: async (session, grant) => { saved.push({ session, grant }); return true; },
  });
  const auth = betterAuth({ ...options, logger: { disabled: true } });
  const call = (request: Request) => withPortalLoginCallback(request, () => auth.handler(request));
  const microsoftResponses = new Map<string, { nonce: string; refresh?: string; scope: string }>();
  let exchanges = 0;
  const access = "synthetic-delegated-access-token";
  const refresh = "synthetic-delegated-refresh-token";
  context.mock.method(globalThis, "fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    assert.ok(request.url.endsWith("/oauth2/v2.0/token"));
    const form = new URLSearchParams(await request.text());
    assert.ok(form.get("code_verifier"));
    const fixture = microsoftResponses.get(form.get("code") ?? "");
    assert.ok(fixture);
    exchanges++;
    const idToken = await new SignJWT({ tid: tenantId, oid: objectId, nonce: fixture.nonce })
      .setProtectedHeader({ alg: "RS256" }).setIssuer("https://login.microsoftonline.com/" + tenantId + "/v2.0")
      .setAudience(clientId).setSubject("verified-test-user").setIssuedAt().setExpirationTime("5m").sign(keys.privateKey);
    return Response.json({
      access_token: access, refresh_token: fixture.refresh, id_token: idToken,
      token_type: "Bearer", expires_in: 3600, scope: fixture.scope,
    });
  });

  async function signIn(code: string, existingCookie = "", fixtures: { badNonce?: boolean; noRefresh?: boolean; wrongScope?: boolean } = {}) {
    const start = await call(new Request(baseURL + "/api/auth/sign-in/social", {
      method: "POST", headers: { "Content-Type": "application/json", Origin: baseURL, Cookie: existingCookie },
      body: JSON.stringify({ provider: "microsoft", callbackURL: "/ja/models", errorCallbackURL: "/ja/login?error=test" }),
    }));
    assert.equal(start.status, 200);
    const url = new URL((await start.json()).url);
    assert.equal(url.searchParams.get("client_id"), clientId);
    assert.deepEqual(url.searchParams.get("scope")?.split(" ").sort(), [gatewayScope, "email", "offline_access", "openid", "profile"]);
    const nonce = url.searchParams.get("nonce");
    assert.ok(nonce);
    microsoftResponses.set(code, { nonce: fixtures.badNonce ? "unrelated-nonce" : nonce,
      refresh: fixtures.noRefresh ? undefined : refresh, scope: fixtures.wrongScope ? "openid profile" : "Gateway.Invoke" });
    const query = new URLSearchParams({ code, state: url.searchParams.get("state") ?? "" });
    const cookie = [responseCookies(start), existingCookie].filter(Boolean).join("; ");
    const callbackURL = baseURL + "/api/auth/callback/microsoft?" + query.toString();
    const callback = () => call(new Request(callbackURL, { headers: { Cookie: cookie } }));
    return { response: await callback(), nonce, callback };
  }

  const first = await signIn("initial-portal-login");
  assert.equal(first.response.headers.get("location"), "/ja/models");
  assert.equal(exchanges, 1);
  assert.equal(database.portalSession.length, 1);
  assert.deepEqual(saved[0]?.session, { sessionId: database.portalSession[0].id, tenantId, objectId });
  assert.equal(saved[0]?.grant.access, access);
  assert.equal(saved[0]?.grant.refresh, refresh);
  assert.equal(saved[0]?.grant.nonceHash, createHash("sha256").update(first.nonce).digest("hex"));
  for (const credential of [access, refresh]) {
    assert.ok(!first.response.headers.getSetCookie().join(" ").includes(credential));
    assert.ok(!JSON.stringify(database).includes(credential));
  }
  await first.callback();
  assert.equal(exchanges, 1);
  assert.equal(saved.length, 1);

  const previousCookie = responseCookies(first.response);
  const next = await signIn("same-person-new-session", previousCookie);
  assert.equal(next.response.headers.get("location"), "/ja/models");
  assert.equal(saved.length, 2);
  assert.equal(saved[1].session.sessionId, database.portalSession[1].id);
  assert.notEqual(saved[1].session.sessionId, saved[0].session.sessionId);

  const unavailable = await signIn("missing-refresh", "", { noRefresh: true });
  assert.equal(unavailable.response.headers.get("location"), "/ja/models");
  const differentScope = await signIn("other-scope", "", { wrongScope: true });
  assert.equal(differentScope.response.headers.get("location"), "/ja/models");
  assert.equal(saved.length, 2);
  assert.equal(database.portalSession.length, 4);

  const rejected = await signIn("bad-nonce", previousCookie, { badNonce: true });
  assert.notEqual(rejected.response.headers.get("location"), "/ja/models");
  assert.equal(database.portalSession.length, 4);
  assert.equal(saved.length, 2);
});

for (const backendHttp of [false, true]) {
test(`認証開始・本人登録・再利用・ログアウトを${backendHttp ? "ACA HTTP後段" : "公開HTTPS"}で確認する`, async (context) => {
  const tenantId = "11111111-1111-4111-8111-111111111111";
  const clientId = "22222222-2222-4222-8222-222222222222";
  const objectId = "33333333-3333-4333-8333-333333333333";
  const baseURL = "https://portal.example.invalid";
  const requestOrigin = backendHttp ? "http://aca.internal.example.invalid" : baseURL;
  const clientAssertion = "synthetic-portal-client-assertion";
  const forwarded: Record<string, string> = backendHttp ? { "x-forwarded-proto": "http", "x-forwarded-host": "aca.internal.example.invalid" } : {};
  const database: Record<string, Record<string, unknown>[]> = {
    portalUser: [], portalAccount: [], portalSession: [], portalVerification: [],
  };
  const configuration = createPortalAuthOptions({
    baseURL, secret: "integration-test-only-32-character-secret", microsoftTenantId: tenantId,
    microsoftClientId: clientId, authIdentityClientId: randomUUID(),
  }, memoryAdapter(database), async () => clientAssertion);
  const auth = betterAuth({ ...configuration, logger: { disabled: true } });
  const provider = (await auth.$context).socialProviders.find((item) => item.id === "microsoft");
  assert.ok(provider);
  const keys = await generateKeyPair("RS256");
  const idToken = await new SignJWT({ tid: tenantId, oid: objectId, name: "Test User" })
    .setProtectedHeader({ alg: "RS256" }).setIssuer(`https://login.microsoftonline.com/${tenantId}/v2.0`)
    .setAudience(clientId).setSubject("test-subject").setIssuedAt().setExpirationTime("5m").sign(keys.privateKey);
  // EntraのHTTP境界だけを置き換え、クライアント認証を含むコード交換とセッションは本体を通します。
  let tokenRequests = 0;
  context.mock.method(globalThis, "fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    assert.equal(request.url, `https://login.microsoftonline.com/${tenantId}/oauth2/v2.0/token`);
    assert.equal(request.method, "POST");
    const form = new URLSearchParams(await request.text());
    assert.equal(form.get("grant_type"), "authorization_code");
    assert.equal(form.get("client_id"), clientId);
    assert.equal(form.get("client_assertion"), clientAssertion);
    assert.equal(form.get("client_assertion_type"), "urn:ietf:params:oauth:client-assertion-type:jwt-bearer");
    tokenRequests++;
    return Response.json({ access_token: "transient-test-token", id_token: idToken, scope: "openid profile email" });
  });
  provider.getUserInfo = createMicrosoftProfileResolver({ tenantId, clientId }, async () => keys.publicKey);

  const start = await auth.handler(new Request(`${requestOrigin}/api/auth/sign-in/social`, {
    method: "POST", headers: { "Content-Type": "application/json", Origin: baseURL, ...forwarded },
    body: JSON.stringify({ provider: "microsoft", callbackURL: "/ja/models", errorCallbackURL: "/ja/login?error=test" }),
  }));
  assert.equal(start.status, 200);
  const startData = await start.json() as { url: string };
  const loginURL = new URL(startData.url);
  assert.deepEqual(loginURL.searchParams.get("scope")?.split(" ").sort(), ["email", "openid", "profile"]);
  assert.equal(loginURL.searchParams.get("code_challenge_method"), "S256");
  assert.equal(loginURL.searchParams.get('redirect_uri'), `${baseURL}/api/auth/callback/microsoft`);
  const state = loginURL.searchParams.get("state");
  assert.ok(state);
  assert.equal(database.portalVerification.length, 1);

  const callbackURL = `${requestOrigin}/api/auth/callback/microsoft?code=test-code&state=${encodeURIComponent(state)}`;
  const callback = await auth.handler(new Request(callbackURL, { headers: { Cookie: responseCookies(start), ...forwarded } }));
  assert.equal(callback.status, 302);
  assert.equal(tokenRequests, 1);
  assert.equal(callback.headers.get("location"), "/ja/models");
  assert.equal(database.portalUser.length, 1);
  assert.equal(database.portalUser[0].entraTenantId, tenantId);
  assert.equal(database.portalUser[0].entraObjectId, objectId);
  assert.equal(database.portalAccount.length, 1);
  assert.equal(database.portalAccount[0].accountId, objectId);
  for (const key of ["accessToken", "refreshToken", "idToken"]) assert.equal(database.portalAccount[0][key], null);
  assert.ok(callback.headers.getSetCookie().some((cookie) => cookie.includes("HttpOnly") && cookie.includes("Secure")));

  const cookie = responseCookies(callback);
  const sessionRequest = () => new Request(`${requestOrigin}/api/auth/get-session`, { headers: { Cookie: cookie, ...forwarded } });
  const session = await auth.handler(sessionRequest());
  assert.equal(session.status, 200);
  const current = await session.json() as { user: { entraObjectId: string } };
  assert.equal(current.user.entraObjectId, objectId);

  // 同じコールバックを再使用しても、新規セッションや本人を増やせません。
  const sessionCount = database.portalSession.length;
  await auth.handler(new Request(callbackURL, { headers: { Cookie: responseCookies(start) } }));
  assert.equal(tokenRequests, 1);
  assert.equal(database.portalSession.length, sessionCount);
  assert.equal(database.portalUser.length, 1);

  const logout = await auth.handler(new Request(`${requestOrigin}/api/auth/sign-out`, {
    method: "POST", headers: { Cookie: cookie, Origin: baseURL, "Content-Type": "application/json", ...forwarded }, body: "{}",
  }));
  assert.equal(logout.status, 200);
  assert.equal(await (await auth.handler(sessionRequest())).json(), null);
});
}
