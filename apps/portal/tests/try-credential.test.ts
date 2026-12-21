import assert from "node:assert/strict";
import { test } from "node:test";
import { randomUUID } from "node:crypto";
import { handleTextGeneration } from "../lib/model-gateway.ts";
import { apiAuthenticationFailure, gatewayExecutionHeaders, resolveGatewayCredential } from "../lib/api-auth/gateway-credential.ts";
import { subscriptionKeySchema, tryCredentialSchema, tryJsonRequest } from "../lib/api-auth/try-credential.ts";
import { chatModel, responsesModel } from "./helpers/model-fixtures.ts";

const portal = "https://portal.example.invalid";
const gateway = "https://gateway.example.invalid";
const subject = { sessionId: randomUUID(), tenantId: randomUUID(), objectId: randomUUID() };
const key = "synthetic-key-for-selected-api";
const selection = { authentication: "subscription", subscriptionKey: key } as const;

/** 画面の実際の入力と認証方式を使い、同一オリジンの試用要求を作ります。 */
function incoming(stream = false) {
  const request = new Request(portal + "/api/models/generate", tryJsonRequest(selection, {
    message: "Example question", stream, modelId: stream ? chatModel.id : responsesModel.id, maxOutputTokens: 128,
  }));
  request.headers.set("Origin", portal);
  return request;
}

test("APIの方式は明示的に1種類選び、キーの値は本文から受け付けない", async () => {
  for (const authentication of ["bearer", "subscription"]) assert.ok(tryCredentialSchema.safeParse({ authentication }).success);
  for (const invalid of ["", "first,second", "two keys", "a\rb", "a\nb", "a".repeat(1025)]) {
    assert.equal(subscriptionKeySchema.safeParse(invalid).success, false);
  }
  assert.equal(tryCredentialSchema.safeParse(selection).success, false);
  const request = incoming();
  const submitted = await request.json();
  assert.equal(submitted.authentication, "subscription");
  assert.equal(submitted.subscriptionKey, undefined);
  assert.equal(request.redirect, "error");
  assert.equal(request.cache, "no-store");
  for (const name of ["X-Example-Key", "X-Gateway-Key", "x-gateway-key"]) {
    const credential = await resolveGatewayCredential(request, subject, gateway, undefined, "subscription", name);
    const headers = gatewayExecutionHeaders({ "api-key": "example", "X-Gateway-Key": "example", Authorization: "example" }, credential);
    assert.deepEqual(Object.fromEntries(headers), { [name.toLowerCase()]: key });
    assert.equal(credential.bearer, undefined);
  }
  for (const header of ["authorization", "Cookie", "X-Core-Call-Ticket", "X-Gateway-Audit-Id",
    "x-gateway-key-extra", "X-Portal-Graph-Flow", "invalid name"]) {
    await assert.rejects(resolveGatewayCredential(request, subject, gateway, undefined, "subscription", header));
  }
});

test("方式の混在、購読キー欠落、未ログイン時はGatewayにもEntraにも送信しない", async () => {
  let count = 0;
  const forbidden = async (): Promise<never> => { count++; throw new Error("Unexpected send"); };
  const deps = {
    readPortalOrigin: () => portal, readSession: async () => subject, readGatewayEnvironment: async () => ({ origin: gateway }),
    readModels: () => [responsesModel], resolveBearer: forbidden, fetch: forbidden,
  };
  for (const extra of [null, "Authorization", "api-key", "Ocp-Apim-Subscription-Key", "X-Gateway-Key"]) {
    const request = incoming();
    if (!extra) request.headers.delete("api-key");
    else request.headers.append(extra, "example");
    assert.equal((await handleTextGeneration(request, deps)).status, 400);
  }
  await assert.rejects(resolveGatewayCredential(incoming(), subject, gateway, forbidden, "bearer"),
    (error: unknown) => apiAuthenticationFailure(error)?.code === "InvalidRequest");
  assert.equal((await handleTextGeneration(incoming(), { ...deps, readSession: async () => null })).status, 401);
  assert.equal(count, 0);
});

test("Responsesは画面の入力を使い、拒否時にEntraで再送せず、資格情報を画面へ戻さない", async () => {
  for (const status of [200, 401, 403]) {
    let calls = 0, bearerReads = 0;
    const response = await handleTextGeneration(incoming(), {
      readPortalOrigin: () => portal, readSession: async () => subject, readModels: () => [responsesModel],
      readGatewayEnvironment: async () => ({ origin: gateway }),
      resolveBearer: async () => { bearerReads++; throw new Error("Unexpected Entra request"); },
      fetch: async (url, init) => {
        assert.equal(String(url), gateway + responsesModel.path);
        assert.equal(JSON.parse(String(init?.body)).input, "Example question");
        assert.equal(new Headers(init?.headers).get("api-key"), key);
        assert.equal(new Headers(init?.headers).has("Authorization"), false);
        calls++;
        return Response.json(status === 200 ? { model: responsesModel.id, status: "completed",
          output: [{ type: "message", content: [{ type: "output_text", text: "Answer" }] }] } : { error: key },
          { status, headers: { "apim-request-id": key } });
      },
    });
    assert.equal(calls, 1);
    assert.equal(bearerReads, 0);
    const result = await response.json();
    assert.equal(JSON.stringify(result).includes(key), false);
    if (status === 200) assert.equal(result.text, "Answer");
    else assert.equal(result.error.code, "GatewayUnauthorized");
  }
});

test("購読キーでのストリーミングでも入力と完了通知を維持する", async () => {
  const streamKey = "sample:stream-key";
  const request = incoming(true);
  request.headers.set("api-key", streamKey);
  const response = await handleTextGeneration(request, {
    readPortalOrigin: () => portal, readSession: async () => subject, readModels: () => [chatModel],
    readGatewayEnvironment: async () => ({ origin: gateway }),
    fetch: async (_url, init) => {
      assert.equal(new Headers(init?.headers).get("api-key"), streamKey);
      assert.equal(new Headers(init?.headers).has("Authorization"), false);
      const frame = { id: "chat-example", object: "chat.completion.chunk", model: chatModel.id, choices: [{ index: 0, delta: { content: "Streamed" }, finish_reason: "stop" }] };
      return new Response("data: " + JSON.stringify(frame) + "\n\ndata: [DONE]\n\n", { headers: { "Content-Type": "text/event-stream" } });
    },
  });
  assert.equal(response.status, 200);
  const stream = await response.text();
  assert.ok(stream.includes("Streamed"));
  assert.ok(stream.includes("[DONE]"));
  assert.ok(!stream.includes("portal.error"));
  assert.ok(!stream.includes(streamKey));
});
