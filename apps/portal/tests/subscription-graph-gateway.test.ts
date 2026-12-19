import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import {
  beginSubscriptionGraph, pollSubscriptionGraph, readStoredSubscriptionGraphChallenge, resumeSubscriptionGraph,
  type SubscriptionGraphChallenge, type SubscriptionGraphGateway,
} from "../lib/api-auth/subscription-graph-gateway.ts";

const origin = "https://gateway.example.com";
const key = "synthetic-graph-key";
const subject = { tenantId: randomUUID(), objectId: randomUUID() };
const transactionId = "a".repeat(64), pollSecret = "b".repeat(64), launch = "c".repeat(64);
const sessionId = "d".repeat(64), privateSession = "cs2." + sessionId + "." + "e".repeat(64);
const loginUrl = origin + "/auth/connections/browser/launch#transactionId=" + transactionId + "&launch=" + launch;
const statusUrl = origin + "/auth/connections/status?transactionId=" + transactionId;
const challenge = { protocolVersion: 2, status: "need_login", transactionId, pollSecret, expiresIn: 600,
  provisionalConnectionSession: privateSession, loginUrl, statusUrl };
const saved: SubscriptionGraphChallenge = { origin, transactionId, pollSecret, provisionalConnectionSession: privateSession, loginUrl, expiresAt: Date.now() + 600_000 };
const future = Math.floor(Date.now() / 1000) + 3_600;
const complete = { status: "complete", protocolVersion: 2, sessionId, generation: 1, ownerId: subject.objectId, tenantId: subject.tenantId,
  expiresAt: future, idleExpiresAt: future, absoluteExpiresAt: future + 86_400, nextRotationAt: future + 1_800 };

function fixture(...responses: Response[]) {
  const requests: Request[] = [];
  const gateway: SubscriptionGraphGateway = { origin, keyHeader: "x-fixture-key", key, fetch: async (input, init) => {
    requests.push(new Request(input, init));
    const response = responses.shift();
    assert.ok(response);
    return response;
  } };
  return { gateway, requests };
}

function required(authentication: unknown) {
  return Response.json({ error: { code: "ConnectionRequired" }, authentication }, { status: 409 });
}

test("本人の完了を照合し、購読キー・照会秘密・仮セッションを必要な固定GETにだけ使う", async () => {
  const { gateway, requests } = fixture(required(challenge), Response.json({ status: "pending", protocolVersion: 2 }),
    Response.json(complete), Response.json({ id: subject.objectId, displayName: "synthetic profile" }));
  const started = await beginSubscriptionGraph(gateway, subject);
  assert.equal(started.status, "sign_in_required");
  assert.ok(started.challenge);
  assert.equal(started.challenge.loginUrl, loginUrl);
  assert.deepEqual(await pollSubscriptionGraph(gateway, subject, started.challenge), { status: "pending" });
  assert.deepEqual(await pollSubscriptionGraph(gateway, subject, started.challenge), { status: "ready" });
  assert.deepEqual(await resumeSubscriptionGraph(gateway, subject, started.challenge), { status: "connected", upstreamStatus: 200 });
  assert.deepEqual(requests.map(request => request.url), [origin + "/tools/graph/v1/me", statusUrl, statusUrl, origin + "/tools/graph/v1/me"]);
  for (const request of requests) {
    assert.equal(request.method, "GET");
    assert.equal(request.redirect, "error");
    assert.equal(request.cache, "no-store");
    assert.equal(request.credentials, "omit");
    assert.equal(request.headers.get("x-fixture-key"), key);
    assert.equal(request.headers.has("authorization"), false);
    assert.equal(request.headers.has("cookie"), false);
  }
  assert.deepEqual(requests.map(r => r.headers.get("x-core-connection-poll")), [null, pollSecret, pollSecret, null]);
  assert.deepEqual(requests.map(r => r.headers.get("x-core-connection-session")), [null, null, null, privateSession]);
});

test("不完全な409は本人接続の案内だけを返し、未知の取引先や秘密を公開しない", async () => {
  for (const authentication of [undefined, { ...challenge, loginUrl: loginUrl.replace(origin, "https://other.invalid") },
    { ...challenge, statusUrl: statusUrl + "&extra=1" }, { ...challenge, transactionId: pollSecret },
    { ...challenge, provisionalConnectionSession: "cs2." + transactionId + "." + launch },
    { ...challenge, loginUrl: loginUrl + "&launch=" + launch }, { ...challenge, loginUrl: loginUrl.replace(launch, pollSecret) },
    { ...challenge, expiresIn: 601 }, { ...challenge, protocolVersion: 1 }]) {
    const { gateway, requests } = fixture(required(authentication));
    assert.deepEqual(await beginSubscriptionGraph(gateway, subject), { status: "sign_in_required", upstreamStatus: 409 });
    assert.equal(requests.length, 1);
  }
});

test("復号済み取引は固定のorigin・起動先と独立した秘密の組を検証してから使う", () => {
  assert.deepEqual(readStoredSubscriptionGraphChallenge(origin, saved), saved);
  for (const changed of [
    { ...saved, loginUrl: loginUrl.replace(launch, pollSecret) }, { ...saved, origin: "https://other.invalid" },
    { ...saved, expiresAt: Infinity }, { ...saved, transactionId: "invalid" }, { ...saved, unsupported: true },
  ]) assert.equal(readStoredSubscriptionGraphChallenge(origin, changed), null);
});

test("状態の期限、セッション識別子、認証済みの本人、保護フィールドを完了時に検証する", async () => {
  const { gateway, requests } = fixture();
  assert.deepEqual(await pollSubscriptionGraph(gateway, subject, { ...saved, expiresAt: 0 }), { status: "expired" });
  assert.deepEqual(await pollSubscriptionGraph({ ...gateway, origin: "https://other.invalid" }, subject, saved), { status: "unavailable" });
  assert.equal(requests.length, 0);
  for (const [overrides, expected] of [
    [{ sessionId: launch }, "unavailable"], [{ tenantId: subject.objectId }, "identity_mismatch"],
    [{ ownerId: subject.tenantId }, "identity_mismatch"], [{ expiresAt: future - 1 }, "unavailable"],
    [{ expiresAt: 1, idleExpiresAt: 1 }, "expired"], [{ connectionSession: privateSession }, "unavailable"],
    [{ generation: 0 }, "unavailable"], [{ status: "disconnected" }, "unavailable"],
  ] as const) {
    const { gateway } = fixture(Response.json({ ...complete, ...overrides }));
    assert.equal((await pollSubscriptionGraph(gateway, subject, saved)).status, expected);
  }
});

test("再開したGraph GETが別人の200や再度の409・失敗を返しても再送・本文の返却をしない", async () => {
  for (const [response, expected] of [
    [Response.json({ id: subject.tenantId }), "identity_mismatch"], [Response.json({ displayName: "synthetic" }), "unavailable"],
    [required(challenge), "unavailable"], [new Response(null, { status: 403 }), "rejected"],
    [new Response(null, { status: 429 }), "rate_limited"], [new Response(null, { status: 504 }), "unavailable"],
  ] as const) {
    const { gateway, requests } = fixture(response);
    assert.deepEqual(await resumeSubscriptionGraph(gateway, subject, saved), { status: expected, upstreamStatus: response.status });
    assert.equal(requests.length, 1);
  }
});

test("同一Gatewayの直接200でも本人を照合し、設定不良では要求を発行しない", async () => {
  const { gateway, requests } = fixture(Response.json({ id: subject.objectId }), Response.json({ id: subject.tenantId }));
  assert.deepEqual(await beginSubscriptionGraph(gateway, subject), { status: "connected", upstreamStatus: 200 });
  assert.deepEqual(await beginSubscriptionGraph(gateway, subject), { status: "identity_mismatch", upstreamStatus: 200 });
  for (const overrides of [{ origin: "http://gateway.example.com" }, { keyHeader: "X-Core-Connection-Poll" }, { keyHeader: "Cookie" }]) {
    assert.deepEqual(await beginSubscriptionGraph({ ...gateway, ...overrides }, subject), { status: "unavailable" });
  }
  assert.equal(requests.length, 2);
});
