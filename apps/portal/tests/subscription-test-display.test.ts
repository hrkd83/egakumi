import assert from "node:assert/strict";
import test from "node:test";
import {
  nextSubscriptionConnection, readSubscriptionTestResponse, subscriptionTestInputSchema,
} from "../lib/api-auth/subscription-test-contract.ts";

const flowId = "x".repeat(43);
const launchPath = "/auth/connections/browser/launch";
const launchFragment = "#transactionId=" + "a".repeat(64) + "&launch=" + "b".repeat(64);
const loginUrl = "https://gateway.example.com" + launchPath + launchFragment;
const connection = { flowId, loginUrl, expiresAt: Date.now() + 600_000 };

test("Graph can resume only with a flow handle and the fixed action", () => {
  const body = { target: "graph", action: "resume", flowId };
  assert.deepEqual(subscriptionTestInputSchema.parse(body), body);
  for (const invalid of [{ ...body, target: "responses" }, { ...body, flowId: "short" }, { ...body, loginUrl }, { target: "graph", flowId }]) {
    assert.equal(subscriptionTestInputSchema.safeParse(invalid).success, false);
  }
});

test("the Graph sign-in action accepts the browser launch link and no other credentials", async () => {
  const challenge = { status: "sign_in_required", upstreamStatus: 409, connection };
  assert.deepEqual(await readSubscriptionTestResponse(Response.json(challenge)), challenge);
  for (const invalid of [
    { ...challenge, status: "connected" }, { ...challenge, upstreamStatus: 200 },
    { ...challenge, connection: { ...connection, pollSecret: "fixture" } },
    { ...challenge, connection: { ...connection, loginUrl: loginUrl.replace("https:", "http:") } },
    { ...challenge, connection: { ...connection, loginUrl: loginUrl.replace(launchPath, "/other") } },
    { ...challenge, connection: { ...connection, loginUrl: loginUrl.replace("#", "?unexpected=x#") } },
  ]) {
    assert.deepEqual(await readSubscriptionTestResponse(Response.json(invalid)), { status: "unavailable" });
  }
  const expired = { ...challenge, connection: { ...connection, expiresAt: Date.now() - 1 } };
  assert.deepEqual(await readSubscriptionTestResponse(Response.json(expired)), { status: "expired" });
});

test("only a pending or retryable result keeps the current connection", async () => {
  assert.equal(nextSubscriptionConnection(null, { status: "sign_in_required", connection }), connection);
  for (const result of [
    { status: "pending" }, { status: "network" }, { status: "timeout", portalStatus: 504 },
    { status: "unavailable", retryable: true }, { status: "rate_limited", upstreamStatus: 429, retryable: true },
  ] as const) {
    assert.equal(nextSubscriptionConnection(connection, result), connection);
    assert.equal(nextSubscriptionConnection(null, result), null);
  }
  for (const status of ["connected", "expired", "identity_mismatch", "rejected", "portal_sign_in_required",
    "invalid", "rate_limited", "unavailable", "timeout"] as const) {
    assert.equal(nextSubscriptionConnection(connection, { status }), null);
  }
  for (const retryable of [true, undefined]) {
    const response = Response.json({ status: "unavailable", upstreamStatus: 504, retryable });
    const result = await readSubscriptionTestResponse(response);
    assert.equal(result.status, "timeout");
    assert.equal(nextSubscriptionConnection(connection, result), retryable ? connection : null);
  }
  for (const [portalStatus, status] of [[410, "expired"], [403, "identity_mismatch"]] as const) {
    const response = Response.json({ status }, { status: portalStatus });
    assert.deepEqual(await readSubscriptionTestResponse(response), { status, portalStatus });
  }
});
