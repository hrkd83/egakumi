import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { tryJsonRequest, type TryCredential } from "../../lib/api-auth/try-credential.ts";
import type { GatewayActor } from "../../lib/api-auth/gateway-credential.ts";

/** 購読キーを手入力した画面から固定のGatewayへの転送まで、既存の成功応答を使って確認します。 */
export async function checkSubscriptionTrial(
  url: string, input: object, actor: GatewayActor, upstream: typeof fetch,
  run: (request: Request, dependencies: {
    readSession: () => Promise<GatewayActor>;
    resolveBearer: () => Promise<never>;
    fetch: typeof fetch;
  }) => Promise<Response>,
  expectedCalls = 1,
) {
  const key = "synthetic-subscription-trial";
  const selection: TryCredential = { authentication: "subscription", subscriptionKey: key };
  const request = new Request(url, tryJsonRequest(selection, input));
  request.headers.set("Origin", new URL(url).origin);
  assert.equal(request.headers.get("api-key"), key);
  assert.equal((await request.clone().text()).includes(key), false);
  let calls = 0, bearerReads = 0;
  const session = { ...actor, sessionId: randomUUID() };
  const response = await run(request, {
    readSession: async () => session,
    resolveBearer: async () => { bearerReads++; throw new Error("Unexpected Entra request"); },
    fetch: async (target, options) => {
      const headers = new Headers(options?.headers);
      assert.equal(headers.get("api-key"), key);
      assert.equal(headers.has("Authorization"), false);
      assert.equal(headers.has("Cookie"), false);
      assert.equal(String(target).includes(key), false);
      assert.equal(String(options?.body).includes(key), false);
      assert.equal(String(options?.body).includes('"authentication"'), false);
      assert.equal(options?.redirect, "error");
      calls++;
      return upstream(target, options);
    },
  });
  assert.equal(bearerReads, 0);
  assert.equal(calls, expectedCalls);
  assert.equal(response.status, 200);
  assert.equal((await response.text()).includes(key), false);
}
