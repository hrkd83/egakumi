import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { test } from "node:test";
import { GRAPH_FLOW_HEADER, GRAPH_TOOL_PATH } from "../lib/graph-tool-contracts.ts";
import { handleGraphToolProfile, type GraphToolDependencies } from "../lib/graph-tool-server.ts";
import type { GraphTrialSession, SubscriptionGraphChallenge } from "../lib/api-auth/subscription-graph-gateway.ts";
import { SubscriptionGraphStore } from "../lib/api-auth/subscription-graph-store.ts";
import { testDatabase } from "./helpers/recording-sql.ts";

const origin = "https://gateway.example.invalid", portal = "https://portal.example.invalid";
const key = "synthetic-trial-key";
const subject = { sessionId: randomUUID(), objectId: randomUUID(), tenantId: randomUUID() };
const profile = { id: subject.objectId, displayName: "Synthetic Graph", companyName: null, accountEnabled: false };
const flowId = randomBytes(32).toString("base64url");
const hex = () => randomBytes(32).toString("hex");
const transactionId = hex(), pollSecret = hex(), sessionId = hex();
const current = "cs2." + sessionId + "." + hex();
const loginUrl = origin + "/auth/connections/browser/launch#transactionId=" + transactionId + "&launch=" + hex();
const expiresAt = Math.floor(Date.now() / 1000) + 600;
const metadata = { protocolVersion: 2 as const, sessionId, generation: 1, idleExpiresAt: expiresAt, expiresAt,
  absoluteExpiresAt: expiresAt + 3600, nextRotationAt: expiresAt - 300 };
const active = { current, metadata };
const rotation = { rotationId: hex(), fromGeneration: 1, generation: 2, candidateSession: "cs2." + sessionId + "." + hex(), expiresAt };
const updated = { ...metadata, status: "updated", generation: 2 };
const headers = {
  "X-Core-Connection-Update": rotation.candidateSession, "X-Core-Connection-Update-Id": rotation.rotationId,
  "X-Core-Connection-Update-From-Generation": "1", "X-Core-Connection-Update-Generation": "2",
  "X-Core-Connection-Update-Expires-At": String(expiresAt), "X-Core-Connection-Generation": "1",
  "X-Core-Connection-Idle-Expires-At": String(expiresAt), "X-Core-Connection-Absolute-Expires-At": String(metadata.absoluteExpiresAt),
  "X-Core-Connection-Rotate-After": String(metadata.nextRotationAt),
};
const sessionHeader = "X-Core-Connection-Session";
const commitPath = "/auth/connections/session/commit";
const pending = { transactionId, pollSecret, provisionalConnectionSession: current, loginUrl, origin, expiresAt: expiresAt * 1000 };
const complete = { ...metadata, status: "complete", ownerId: subject.objectId, tenantId: subject.tenantId };

/** Gatewayのv2契約と同じ形式の合成データです。 */
function required(url = loginUrl) {
  return Response.json({ error: { code: "ConnectionRequired" },
    authentication: { ...pending, status: "need_login", protocolVersion: 2, expiresIn: 600, loginUrl: url } }, { status: 409 });
}

/** 画面からの入力と、保存・確定・読み取りの順序を記録する合成バックエンドです。 */
function fixture(responses: Response[], initial?: SubscriptionGraphChallenge | GraphTrialSession) {
  const calls: Request[] = [];
  const sequence: string[] = [];
  let state = initial;
  const dependencies: GraphToolDependencies = {
    readActor: async () => subject, readGateway: () => ({ origin }), readPortalOrigin: () => portal,
    resolveBearer: async () => { throw new Error("Unexpected bearer"); },
    authorizeBearer: async () => undefined,
    graphStore: () => ({
      async create(session, value, challenge, purpose) {
        assert.deepEqual(session, subject);
        assert.equal(value, key);
        assert.equal(purpose, "trial");
        state = challenge;
        sequence.push("create");
        return flowId;
      },
      async claimTrial(session, value, id) {
        if (!state || id !== flowId || value !== key || session.sessionId !== subject.sessionId) return { status: "expired" };
        return {
          status: "claimed", state,
          async save(next) { state = next; sequence.push(next.rotation ? "save-rotation" : "save-" + next.metadata.generation); },
          async finish(action) { sequence.push(action); if (action === "remove") state = undefined; return true; },
        };
      },
    }),
    fetch: async (url, options) => {
      const request = new Request(url, options);
      calls.push(request);
      sequence.push(new URL(request.url).pathname);
      const response = responses.shift();
      if (!response) throw new Error("Unexpected request");
      return response;
    },
  };
  async function run(id?: string, value = key, data: object = { authentication: "subscription" }) {
    const request = new Request(portal + "/api/tools/graph/profile", {
      method: "POST", headers: { Origin: portal, "Content-Type": "application/json", "api-key": value,
        ...(id === undefined ? {} : { [GRAPH_FLOW_HEADER]: id }) }, body: JSON.stringify(data),
    });
    const response = await handleGraphToolProfile(request, dependencies);
    const raw = await response.text();
    for (const secret of [key, pollSecret, current, rotation.candidateSession, rotation.rotationId]) assert.ok(!raw.includes(secret));
    assert.ok(!Array.from(response.headers.keys()).some((name) => name.startsWith("x-core-connection-")));
    return { status: response.status, body: JSON.parse(raw) };
  }
  return { run, calls, sequence, state: () => state };
}

test("購読キーで409から本人を確認し、同じ画面で次のGETにも本人接続を再利用する", async () => {
  const app = fixture([required(), Response.json({ status: "pending" }), Response.json(complete),
    Response.json(profile), Response.json(profile)]);
  const first = await app.run();
  assert.equal(first.status, 409);
  assert.equal(first.body.connection.loginUrl, loginUrl);
  assert.equal(first.body.connection.flowId, flowId);
  assert.deepEqual(await app.run(flowId), { status: 202, body: { status: "pending" } });
  for (let i = 0; i < 2; i++) {
    const response = await app.run(flowId);
    assert.equal(response.status, 200);
    assert.deepEqual(response.body.profile, profile);
  }
  assert.deepEqual(app.sequence, [GRAPH_TOOL_PATH, "create", "/auth/connections/status", "wait", "/auth/connections/status",
    "save-1", GRAPH_TOOL_PATH, "release", GRAPH_TOOL_PATH, "release"]);
  assert.deepEqual(app.calls.map((call) => call.headers.get(sessionHeader)), [null, null, null, current, current]);
  assert.deepEqual(app.calls.map((call) => call.headers.get("X-Core-Connection-Poll")), [null, pollSecret, pollSecret, null, null]);
  for (const call of app.calls) {
    assert.equal(call.headers.get("api-key"), key);
    assert.equal(call.headers.has("Authorization"), false);
    assert.equal(call.headers.has(GRAPH_FLOW_HEADER), false);
    assert.equal(call.redirect, "error");
  }
});

test("別のキーや方式、本人不一致、未検証の認証先、反射された秘密はプロフィールとして公開しない", async () => {
  const app = fixture([Response.json({ ...complete, ownerId: randomUUID() })], pending);
  assert.equal((await app.run(flowId, key, { authentication: "bearer" })).status, 400);
  assert.equal((await app.run(flowId, key, { authentication: "subscription", subscriptionKey: key })).status, 400);
  assert.equal((await app.run(flowId, "other-synthetic-key")).body.error.code, "GraphConnectionExpired");
  assert.equal((await app.run(flowId)).body.error.code, "ConnectionIdentityMismatch");
  assert.equal(app.calls.length, 1);
  assert.equal(app.state(), undefined);
  assert.equal((await fixture([required(loginUrl.replace(origin, "https://other.example.invalid"))]).run()).status, 502);
  for (const value of [key, current]) {
    assert.equal((await fixture([Response.json({ ...profile, displayName: value })], active).run(flowId)).status, 502);
  }
  assert.equal((await fixture([Response.json({ ...profile, id: randomUUID() })], active).run(flowId)).status, 403);
});

test("業務成功後の確定応答が失われても再送せず、次の操作で候補の証明から確定を復旧する", async () => {
  const app = fixture([Response.json(profile, { headers }), new Response(null, { status: 503 }),
    Response.json({ error: { code: "ConnectionNotAuthorized" } }, { status: 403 }),
    Response.json(updated), Response.json(profile)], active);
  assert.equal((await app.run(flowId)).status, 200);
  assert.deepEqual(app.sequence, [GRAPH_TOOL_PATH, "save-rotation", commitPath, "release"]);
  assert.equal((await app.run(flowId)).status, 200);
  assert.deepEqual(app.calls.map((call) => call.headers.get(sessionHeader)), [current, current, rotation.candidateSession, current, rotation.candidateSession]);
  for (const call of app.calls.filter((request) => request.method === "POST")) {
    assert.equal(call.url, origin + commitPath);
    assert.deepEqual(await call.json(), { rotationId: rotation.rotationId, candidateSession: rotation.candidateSession, fromGeneration: 1 });
  }
});

test("実行前の更新要求だけを一度再送し、429に伴う候補も確定して業務の結果を保つ", async () => {
  const blocked = () => Response.json({ error: { code: "SessionUpdateRequired" }, rotation }, { status: 409 });
  const app = fixture([blocked(), Response.json(updated), Response.json(profile)], active);
  assert.equal((await app.run(flowId)).status, 200);
  assert.deepEqual(app.sequence, [GRAPH_TOOL_PATH, "save-rotation", commitPath, "save-2", GRAPH_TOOL_PATH, "release"]);
  const limited = fixture([new Response(null, { status: 429, headers }), Response.json(updated)], active);
  assert.deepEqual(await limited.run(flowId), { status: 429, body: { error: { code: "RateLimitExceeded" }, connectionReady: true } });
  assert.deepEqual(limited.sequence, [GRAPH_TOOL_PATH, "save-rotation", commitPath, "save-2", "release"]);
});

test("更新応答が最長期限を変更しても業務GETを再送せず、未確定の候補を捨てない", async () => {
  const changed = { ...updated, absoluteExpiresAt: updated.absoluteExpiresAt + 1 };
  const app = fixture([Response.json(profile, { headers }), Response.json(changed), Response.json(changed)], active);
  assert.equal((await app.run(flowId)).status, 200);
  assert.equal((await app.run(flowId)).status, 503);
  assert.deepEqual(app.sequence, [GRAPH_TOOL_PATH, "save-rotation", commitPath, "release", commitPath, "release"]);
});

test("不正な更新世代を保存せず、候補の期限切れでは現行値を維持する", async () => {
  const wrong = { ...headers, "X-Core-Connection-Update-Generation": "5" };
  const app = fixture([Response.json(profile, { headers: wrong })], active);
  assert.equal((await app.run(flowId)).status, 502);
  assert.deepEqual(app.sequence, [GRAPH_TOOL_PATH, "release"]);
  const expired = fixture([Response.json({ error: { code: "SessionRotationExpired" } }, { status: 409 }),
    Response.json(profile)], { ...active, rotation });
  assert.equal((await expired.run(flowId)).status, 200);
  assert.deepEqual(expired.sequence, [commitPath, "save-1", GRAPH_TOOL_PATH, "release"]);
  assert.equal(expired.calls[1].headers.get(sessionHeader), current);
});

test("試用のSQLは単発テスト・別の本人・別のキーから分離し、更新候補も暗号化して保存する", async (context) => {
  const values: unknown[] = [];
  let ciphertext: Buffer;
  let expired = false;
  const database = testDatabase(({ sql, parameters }) => {
    values.push(...parameters);
    if (sql.startsWith("INSERT") || sql.includes("SET challengeCiphertext=")) {
      if (expired) return [];
      ciphertext = Buffer.from(parameters.find(Buffer.isBuffer)!);
      return [{}];
    }
    if (sql.includes("OUTPUT inserted.challengeCiphertext")) return [{ challengeCiphertext: ciphertext }];
    return [{}];
  });
  context.after(() => database.destroy());
  const settings = { secret: "synthetic-portal-graph-trial-secret", gatewayOrigin: origin };
  const app = new SubscriptionGraphStore(database, settings);
  const id = await app.create(subject, key, pending, "trial");
  const first = await app.claimTrial(subject, key, id);
  assert.equal(first.status, "claimed");
  assert.deepEqual(first.state, pending);
  await first.save(active);
  await first.save({ ...active, rotation });
  assert.ok(await first.finish("release"));
  const second = await new SubscriptionGraphStore(database, settings).claimTrial(subject, key, id);
  assert.equal(second.status, "claimed");
  assert.deepEqual(second.state, { ...active, rotation });
  // 不正な索引にも同じ暗号文を返し、SQLの条件に加えて認証付き復号でも拒否することを確認します。
  await assert.rejects(app.claim(subject, key, id), /Invalid Graph transaction/);
  await assert.rejects(app.claimTrial(subject, "other-key", id), /Invalid Graph transaction/);
  for (const field of ["sessionId", "tenantId", "objectId"]) {
    await assert.rejects(app.claimTrial({ ...subject, [field]: randomUUID() }, key, id), /Invalid Graph transaction/);
  }
  expired = true;
  await assert.rejects(second.save(active), /lease expired/);
  for (const value of values) {
    const bytes = Buffer.isBuffer(value) ? value : Buffer.from(String(value));
    for (const secret of [id, key, current, pollSecret, loginUrl, rotation.candidateSession, rotation.rotationId]) {
      assert.equal(bytes.includes(Buffer.from(secret)), false);
    }
  }
});
