import assert from "node:assert/strict";
import { test } from "node:test";
import { createClientAssertion } from "../lib/client-assertion.ts";

const identity = "22222222-2222-4222-8222-222222222222";

test("実行IDに固定のトークン交換scopeを要求し、アサーションを変更せずに返す", async () => {
  let calls = 0;
  const assertion = createClientAssertion(identity, {
    async getToken(scope, options) {
      assert.equal(scope, "api://AzureADTokenExchange/.default");
      assert.ok(options?.abortSignal);
      calls++;
      return { token: `synthetic-assertion-${calls}`, expiresOnTimestamp: Date.now() + 300_000 };
    },
  });
  assert.equal(calls, 0);
  assert.equal(await assertion(), "synthetic-assertion-1");
  assert.equal(await assertion(), "synthetic-assertion-2");
});

test("実行ID取得の失敗と空の応答は、入力値を例外へ含めず停止する", async () => {
  const failure = { message: "Portal federated client assertion unavailable" };
  const unavailable = createClientAssertion(identity, { async getToken() { throw new Error("synthetic-private-marker"); } });
  const empty = createClientAssertion(identity, { async getToken() { return { token: "", expiresOnTimestamp: Date.now() }; } });
  await assert.rejects(unavailable(), failure);
  await assert.rejects(empty(), failure);
});
