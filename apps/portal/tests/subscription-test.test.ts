import assert from "node:assert/strict";
import test from "node:test";
import { getTextGenerationModels } from "../lib/model-catalog.ts";
import { handleSubscriptionTest } from "../lib/api-auth/subscription-test.ts";

const portal = "https://portal.example.com";
const gateway = "https://gateway.example.com";
const sampleKey = "synthetic-portal-test-key";
const environment = { PORTAL_GATEWAY_URL: gateway, PORTAL_GATEWAY_KEY_HEADER: "x-fixture-key" };
const dependencies = { signedIn: async () => true, readPortalOrigin: () => portal, environment };
const headers = {
  "Content-Type": "application/json", Origin: portal, "Sec-Fetch-Site": "same-origin", "api-key": sampleKey,
  Cookie: "fixture=only-at-portal", Authorization: "Bearer synthetic-portal-credential",
};
const path = portal + "/api/api-auth/test-subscription";
const post = (body: object) => new Request(path, { method: "POST", headers, body: JSON.stringify(body) });

test("Responses uses a published model, a fixed message and only the configured subscription key", async () => {
  const model = getTextGenerationModels().find((item) => item.operationId === "responses-create");
  assert.ok(model);
  let sent = 0;
  const response = await handleSubscriptionTest(post({ target: "responses" }), {
    ...dependencies,
    fetch: async (input) => {
      const request = new Request(input);
      sent++;
      assert.equal(request.url, gateway + model.path);
      assert.equal(request.method, "POST");
      assert.equal(request.redirect, "error");
      assert.equal(request.cache, "no-store");
      assert.equal(request.credentials, "omit");
      assert.equal(request.headers.get("x-fixture-key"), sampleKey);
      for (const name of ["api-key", "cookie", "authorization"]) assert.equal(request.headers.has(name), false);
      const body = await request.json();
      assert.equal(body.model, model.id);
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

test("Graph distinguishes its own sign-in challenge, key denial, throttling and other failures", async () => {
  for (const [upstreamStatus, code, status] of [
    [200, "", "connected"], [409, "ConnectionRequired", "sign_in_required"],
    [409, "OtherConflict", "unavailable"], [401, "", "rejected"], [403, "", "rejected"],
    [429, "", "rate_limited"], [500, "", "unavailable"], [302, "", "unavailable"],
  ] as const) {
    const response = await handleSubscriptionTest(post({ target: "graph" }), {
      ...dependencies, environment: { PORTAL_GATEWAY_URL: gateway },
      fetch: async (input) => {
        const request = new Request(input);
        assert.equal(request.url, gateway + "/tools/graph/v1/me");
        assert.equal(request.method, "GET");
        assert.equal(request.headers.get("api-key"), sampleKey);
        return Response.json({ error: { code }, authentication: { url: sampleKey } }, { status: upstreamStatus });
      },
    });
    assert.deepEqual(await response.json(), { status, upstreamStatus });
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
  const unauthenticated = await handleSubscriptionTest(post({ target: "graph" }), { ...deps, signedIn: async () => false });
  assert.equal(unauthenticated.status, 401);
  assert.deepEqual(await unauthenticated.json(), { status: "portal_sign_in_required" });
  const unavailable = await handleSubscriptionTest(post({ target: "responses" }), {
    ...deps, environment: { PORTAL_GATEWAY_URL: "http://gateway.invalid" },
  });
  assert.equal(unavailable.status, 503);
});
