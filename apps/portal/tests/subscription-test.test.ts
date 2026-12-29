import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import { textAvailability, withModelAvailability } from "./helpers/deployed-model-catalog.ts";
import { readSubscriptionTestResponse } from "../lib/api-auth/subscription-test-contract.ts";
import type { SubscriptionGraphChallenge } from "../lib/api-auth/subscription-graph-gateway.ts";

const { handleSubscriptionTest } = await withModelAvailability(textAvailability, () => import("../lib/api-auth/subscription-test.ts"));

const portal = "https://portal.example.com";
const gateway = "https://gateway.example.com";
const sampleKey = "synthetic-portal-test-key";
const environment = { PORTAL_GATEWAY_URL: gateway, PORTAL_GATEWAY_KEY_HEADER: "x-fixture-key" };
const principal = { sessionId: "fixture-session", tenantId: randomUUID(), objectId: randomUUID() };
const dependencies = { session: async () => principal, readPortalOrigin: () => portal, environment,
  graphStore: (): never => { throw new Error("Unexpected Graph transaction"); } };
const headers = {
  "Content-Type": "application/json", Origin: portal, "Sec-Fetch-Site": "same-origin", "api-key": sampleKey,
  Cookie: "fixture=only-at-portal", Authorization: "Bearer synthetic-portal-credential",
};
const path = portal + "/api/api-auth/test-subscription";
const post = (body: object) => new Request(path, { method: "POST", headers, body: JSON.stringify(body) });

test("Responses uses a published model, a fixed message and only the configured subscription key", async () => {
  const [model] = textAvailability.responses;
  let sent = 0;
  const response = await handleSubscriptionTest(post({ target: "responses" }), {
    ...dependencies,
    fetch: async (input) => {
      const request = new Request(input);
      sent++;
      assert.equal(request.url, gateway + "/models/openai/v1/responses");
      assert.equal(request.method, "POST");
      assert.equal(request.redirect, "error");
      assert.equal(request.cache, "no-store");
      assert.equal(request.credentials, "omit");
      assert.equal(request.headers.get("x-fixture-key"), sampleKey);
      for (const name of ["api-key", "cookie", "authorization"]) assert.equal(request.headers.has(name), false);
      const body = await request.json();
      assert.equal(body.model, model.name);
      assert.equal(body.max_output_tokens, 16);
      assert.equal(body.input, "Reply with OK.");
      assert.equal(body.store, false);
      assert.equal(body.stream, false);
      assert.ok(!JSON.stringify(body).includes(sampleKey));
      return new Response(sampleKey, { headers: { "mock-output": sampleKey } });
    },
  });
  assert.equal(sent, 1);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.has("mock-output"), false);
  assert.deepEqual(await response.json(), { status: "connected", upstreamStatus: 200 });
});

test("the connection test identifies timeouts at the Portal and Gateway separately", async () => {
  for (const body of [null, "<html>fixture timeout</html>"]) {
    const response = new Response(body, { status: 504, headers: { "Content-Type": "text/html" } });
    assert.deepEqual(await readSubscriptionTestResponse(response), { status: "timeout", portalStatus: 504 });
  }
  const response = Response.json({ status: "unavailable", upstreamStatus: 504 });
  assert.deepEqual(await readSubscriptionTestResponse(response), { status: "timeout", upstreamStatus: 504 });
});

test("the connection test reports Portal errors without interpreting them as a key rejection", async () => {
  for (const [portalStatus, status] of [[401, "portal_sign_in_required"], [400, "invalid"], [503, "unavailable"]] as const) {
    const response = Response.json({ status }, { status: portalStatus });
    assert.deepEqual(await readSubscriptionTestResponse(response), { status, portalStatus });
  }
  const response = Response.json({ message: sampleKey }, { status: 403 });
  assert.deepEqual(await readSubscriptionTestResponse(response), { status: "unavailable", portalStatus: 403 });
});

test("未読の応答が分岐していても、本文の破棄を待たずにGatewayの結果を返す", async () => {
  for (const target of ["graph", "responses"] as const) {
    for (const [upstreamStatus, status] of [[401, "rejected"], [429, "rate_limited"], [503, "unavailable"]] as const) {
      // もう一方の読み手が残る限り、片側の cancel() は完了しない。
      const [body, other] = new ReadableStream<Uint8Array>().tee();
      const upstream = new Response(body, { status: upstreamStatus });
      try {
        const pending = handleSubscriptionTest(post({ target }), { ...dependencies, fetch: async () => upstream });
        const response = await Promise.race([pending, new Promise<null>(resolve => setImmediate(resolve, null))]);
        assert.ok(response, target + " " + upstreamStatus);
        assert.deepEqual(await readSubscriptionTestResponse(response), { status, upstreamStatus });
        assert.equal(upstream.bodyUsed, true);
      } finally {
        await Promise.all([body.cancel(), other.cancel()]);
      }
    }
  }
});

test("Graph distinguishes its own sign-in challenge, key denial, throttling and other failures", async () => {
  for (const [upstreamStatus, code, status] of [
    [200, "", "connected"], [409, "ConnectionRequired", "sign_in_required"],
    [409, "OtherConflict", "unavailable"], [401, "", "rejected"], [403, "", "rejected"],
    [429, "", "rate_limited"], [500, "", "unavailable"], [302, "", "unavailable"],
  ] as const) {
    const response = await handleSubscriptionTest(post({ target: "graph" }), {
      ...dependencies, environment: { PORTAL_GATEWAY_URL: gateway },
      fetch: async (input, init) => {
        const request = new Request(input, init);
        assert.equal(request.url, gateway + "/tools/graph/v1/me");
        assert.equal(request.method, "GET");
        assert.equal(request.headers.get("api-key"), sampleKey);
        return Response.json(upstreamStatus === 200 ? { id: principal.objectId } :
          { error: { code }, authentication: { url: sampleKey } }, { status: upstreamStatus });
      },
    });
    assert.equal(response.status, 200);
    assert.deepEqual(await readSubscriptionTestResponse(response), { status, upstreamStatus });
  }
});

test("the portal requires a signed-in same-origin POST, a header key and a fixed target", async () => {
  const deps = { ...dependencies, fetch: async () => { assert.fail("No Gateway request was expected"); } };
  for (const [request, expected] of [
    [new Request(path, { headers }), 403],
    [new Request(path, { method: "POST", headers: { ...headers, Origin: "https://other.invalid" } }), 403],
    [new Request(path, { method: "POST", headers: { ...headers, "Sec-Fetch-Site": "cross-site" } }), 403],
    [new Request(path + "?api-key=fixture", { method: "POST", headers }), 400],
    [new Request(path, { method: "POST", headers: { ...headers, "api-key": "" } }), 400],
    [post({ target: "https://other.invalid" }), 400], [post({ target: "graph", key: sampleKey }), 400],
    [post({ target: "graph", extra: "x".repeat(300) }), 400],
  ] as const) {
    const res = await handleSubscriptionTest(request, deps);
    assert.equal(res.status, expected);
    assert.deepEqual(await res.json(), { status: "invalid" });
  }
  const unauthenticated = await handleSubscriptionTest(post({ target: "graph" }), { ...deps, session: async () => null });
  assert.equal(unauthenticated.status, 401);
  assert.deepEqual(await unauthenticated.json(), { status: "portal_sign_in_required" });
  const unavailable = await handleSubscriptionTest(post({ target: "responses" }), {
    ...deps, environment: { PORTAL_GATEWAY_URL: "http://gateway.invalid" },
  });
  assert.equal(unavailable.status, 503);
});

test("the same Portal flow resumes Graph once after the matching Microsoft sign-in completes", async () => {
  const transactionId = "a".repeat(64);
  const pollSecret = "b".repeat(64);
  const sessionId = "c".repeat(64);
  const provisionalConnectionSession = "cs2." + sessionId + "." + "d".repeat(64);
  const loginUrl = gateway + "/auth/connections/browser/launch#transactionId=" + transactionId + "&launch=" + "e".repeat(64);
  const flowId = "S".repeat(43);
  const deadline = Math.floor(Date.now() / 1_000) + 3_600;
  const responses = [
    Response.json({ error: { code: "ConnectionRequired" }, authentication: {
      protocolVersion: 2, status: "need_login", transactionId, pollSecret, provisionalConnectionSession,
      expiresIn: 600, loginUrl, statusUrl: gateway + "/auth/connections/status?transactionId=" + transactionId,
    } }, { status: 409 }),
    new Response(null, { status: 503 }),
    Response.json({ status: "pending" }),
    Response.json({ status: "complete", protocolVersion: 2, sessionId, generation: 1,
      tenantId: principal.tenantId, ownerId: principal.objectId, idleExpiresAt: deadline,
      absoluteExpiresAt: deadline + 3_600, expiresAt: deadline, nextRotationAt: deadline }),
    Response.json({ id: principal.objectId, displayName: "Synthetic profile" }),
  ];
  let saved: SubscriptionGraphChallenge | undefined;
  let consumed = false;
  const store = {
    async create(session: typeof principal, key: string, challenge: SubscriptionGraphChallenge) {
      assert.deepEqual(session, principal);
      assert.equal(key, sampleKey);
      saved = challenge;
      return flowId;
    },
    async claim(session: typeof principal, key: string, id: string) {
      assert.deepEqual(session, principal);
      assert.equal(key, sampleKey);
      assert.equal(id, flowId);
      return saved && !consumed ? { status: "claimed" as const, pending: saved, lease: "fixture-lease" } : { status: "expired" as const };
    },
    async release() { return true; },
    async consume() { consumed = true; return true; },
  };
  const deps = { ...dependencies, graphStore: () => store, fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    if (request.headers.has("X-Core-Connection-Session")) {
      assert.equal(consumed, true);
      assert.equal(request.headers.get("X-Core-Connection-Session"), provisionalConnectionSession);
    }
    const response = responses.shift();
    assert.ok(response);
    return response;
  } };
  const start = await (await handleSubscriptionTest(post({ target: "graph" }), deps)).json();
  assert.ok(saved);
  assert.deepEqual(start, { status: "sign_in_required", upstreamStatus: 409,
    connection: { flowId, loginUrl, expiresAt: saved.expiresAt } });
  const resume = async () => (await handleSubscriptionTest(post({ target: "graph", action: "resume", flowId }), deps)).json();
  assert.deepEqual(await resume(), { status: "unavailable", upstreamStatus: 503, retryable: true });
  assert.deepEqual(await resume(), { status: "pending" });
  assert.deepEqual(await resume(), { status: "connected", upstreamStatus: 200 });
  assert.deepEqual(await resume(), { status: "expired" });
  assert.equal(responses.length, 0);
});
