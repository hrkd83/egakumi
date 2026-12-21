import assert from "node:assert/strict";
import { test } from "node:test";
import { randomBytes } from "node:crypto";
import { GRAPH_FLOW_HEADER } from "../lib/graph-tool-contracts.ts";
import { executeGraphTool } from "../components/tools/graph-tool-client.ts";
import { createGraphToolStore, shouldResetGraphTrial } from "../components/tools/graph-tool-store.ts";

const response = { status: "complete" as const, profile: { id: "synthetic-graph-user" }, durationMs: 7 };

test("GraphのBearer試用はブラウザーから資格情報を送らず、固定BFFの検証済み応答を受け取る", async (context) => {
  const fetch = context.mock.method(globalThis, "fetch", async (url: RequestInfo | URL, init?: RequestInit) => {
    assert.equal(url, "/api/tools/graph/profile");
    assert.equal(init?.method, "POST");
    assert.deepEqual(JSON.parse(String(init?.body)), { authentication: "bearer" });
    assert.equal(new Headers(init?.headers).has("Authorization"), false);
    assert.equal(new Headers(init?.headers).has("api-key"), false);
    assert.equal(new Headers(init?.headers).has(GRAPH_FLOW_HEADER), false);
    return Response.json(response);
  });
  assert.deepEqual(await executeGraphTool({ authentication: "bearer" }, new AbortController().signal), response);
  assert.equal(fetch.mock.callCount(), 1);
});

const origin = "https://gateway.example.invalid";
const connection = {
  flowId: randomBytes(32).toString("base64url"), expiresAt: Date.now() + 600_000,
  loginUrl: origin + "/auth/connections/browser/launch#transactionId=" + "a".repeat(64) + "&launch=" + "b".repeat(64),
};
const subscription = { authentication: "subscription" as const, subscriptionKey: "synthetic-graph-trial-key" };

test("Graphの購読試用はキー・取引IDを専用ヘッダーに分離し、完了後は起動URLを捨てて取引IDだけ保持する", async (context) => {
  const replies = [
    Response.json({ status: "sign_in_required", connection }, { status: 409 }),
    Response.json({ status: "pending" }, { status: 202 }), Response.json(response), Response.json(response),
  ];
  const requests: Headers[] = [];
  context.mock.method(globalThis, "fetch", async (url: RequestInfo | URL, init: RequestInit) => {
    assert.equal(url, "/api/tools/graph/profile");
    assert.deepEqual(JSON.parse(String(init.body)), { authentication: "subscription" });
    assert.equal(init.redirect, "error");
    assert.equal(init.cache, "no-store");
    requests.push(new Headers(init.headers));
    return replies.shift();
  });
  const store = createGraphToolStore();
  for (const phase of ["sign_in_required", "pending", "complete", "complete"]) {
    const state = store.getState();
    state.begin();
    state.receive(await executeGraphTool(subscription, new AbortController().signal, origin, state.flowId));
    assert.equal(store.getState().phase, phase);
    assert.deepEqual(store.getState().connection, phase === "complete" ? null : connection);
    assert.ok(!JSON.stringify(store.getState()).includes(subscription.subscriptionKey));
  }
  assert.deepEqual(requests.map((headers) => headers.get(GRAPH_FLOW_HEADER)), [null, connection.flowId, connection.flowId, connection.flowId]);
  assert.ok(requests.every((headers) => headers.get("api-key") === subscription.subscriptionKey && !headers.has("Authorization")));
  store.getState().reset();
  assert.equal(store.getState().flowId, null);
  assert.equal(store.getState().result, null);
});

test("別origin・期限切れ・秘密付きのサインイン応答を拒否し、方式をまたいで取引を使わない", async (context) => {
  const replies = [
    { ...connection, loginUrl: connection.loginUrl.replace(origin, "https://other.example.invalid") },
    { ...connection, expiresAt: 1 }, { ...connection, pollSecret: "synthetic" }, connection,
  ];
  context.mock.method(globalThis, "fetch", async () =>
    Response.json({ status: "sign_in_required", connection: replies.shift() }, { status: 409 }));
  for (const credential of [subscription, subscription, subscription, { authentication: "bearer" as const }]) {
    await assert.rejects(executeGraphTool(credential, new AbortController().signal, origin),
      { failure: { error: { code: "GatewayResponseInvalid" } } });
  }
});

test("認可の再接続が必要な応答は既知の公開コードを保持する", async (context) => {
  context.mock.method(globalThis, "fetch", async () => Response.json({ error: { code: "ApiAuthenticationRequired" } }, { status: 401 }));
  await assert.rejects(executeGraphTool({ authentication: "bearer" }, new AbortController().signal),
    { failure: { error: { code: "ApiAuthenticationRequired" } } });
});

test("Graphの実行と結果はEntraの更新中に維持し、更新後の失効や認証方式の変更時に消す", () => {
  const connected = { authentication: "bearer", status: "connected", revision: 0 } as const;
  const busy = { ...connected, status: "busy" } as const;
  const keyed = { ...connected, authentication: "subscription", revision: 1 } as const;
  assert.equal(shouldResetGraphTrial(busy, connected), false);
  assert.equal(shouldResetGraphTrial(busy, busy), false);
  assert.equal(shouldResetGraphTrial(connected, busy), false);
  for (const previous of [connected, busy]) {
    for (const status of ["disconnected", "reauthentication_required", "unavailable", "disabled"] as const) {
      assert.equal(shouldResetGraphTrial({ ...previous, status }, previous), true);
    }
    assert.equal(shouldResetGraphTrial(keyed, previous), true);
  }
  assert.equal(shouldResetGraphTrial({ ...keyed, status: "disconnected" }, keyed), false);
  assert.equal(shouldResetGraphTrial({ ...keyed, revision: 2 }, keyed), true);
  assert.equal(shouldResetGraphTrial(connected, keyed), true);
});

test("API接続を解除するとGraph試用の結果は消える", () => {
  const state = createGraphToolStore();
  state.getState().begin();
  state.getState().receive(response);
  assert.equal(state.getState().result, response);
  state.getState().reset();
  assert.equal(state.getState().phase, "idle");
  assert.equal(state.getState().result, null);
});

test("本人確認後にGraphが呼び出し上限を返したときも使用済みのサインインURLを消す", () => {
  const store = createGraphToolStore();
  store.getState().receive({ status: "sign_in_required", connection });
  store.getState().fail({ error: { code: "RateLimitExceeded" }, connectionReady: true });
  assert.equal(store.getState().connection, null);
  assert.equal(store.getState().flowId, connection.flowId);
  store.getState().fail({ error: { code: "GraphConnectionExpired" } });
  assert.equal(store.getState().flowId, null);
});
