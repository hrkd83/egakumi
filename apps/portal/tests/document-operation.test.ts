import assert from "node:assert/strict";
import { test } from "node:test";
import { handleDocumentAnalysis, handleDocumentAnalysisStatus, type DocumentAnalysisDependencies } from "../lib/document-analysis-gateway.ts";
import { trialBearer } from "./helpers/trial-bearer.ts";
import { submitDocumentAnalysis, waitForDocumentAnalysis } from "../lib/document-analysis-client.ts";
import { SubscriptionOperationStore } from "../lib/api-auth/subscription-operation-store.ts";
import { testDatabase } from "./helpers/recording-sql.ts";
import { DOCUMENT_ANALYSIS_API_VERSION } from "../lib/document-analysis-contracts.ts";

const actor = { tenantId: "11111111-1111-4111-8111-111111111111", objectId: "22222222-2222-4222-8222-222222222222" };
const access = "synthetic-document-operation-bearer";
const selection = { authentication: "bearer" } as const;
const opaqueHandle = "opaque".repeat(11);
const portal = "https://portal.example.invalid";
const gateway = "https://gateway.example.invalid";
const state = { operationId: "44444444-4444-4444-8444-444444444444", model: "prebuilt-read" as const, statusPath: "/tools/documents/v1/operations/44444444-4444-4444-8444-444444444444", ticket: "synthetic-ticket.synthetic-signature", expiresAt: new Date(Date.now() + 86_400_000).toISOString().replace("Z", "0000Z"), startedAt: Date.now() };
const native = { analyzeResult: { apiVersion: DOCUMENT_ANALYSIS_API_VERSION, modelId: state.model, content: "Complete document", pages: [{ pageNumber: 1 }] } };

/** 本人の認可で状態を保存する契約を使う、実通信を置き換える境界です。 */
function dependencies(overrides: Partial<DocumentAnalysisDependencies> = {}): DocumentAnalysisDependencies {
  return { readSession: async () => actor, readPortalOrigin: () => portal, readGatewayEnvironment: async () => ({ origin: gateway }), resolveBearer: async () => trialBearer(access, actor),
    bearerOperations: {
      sealOperation: async (credential, kind, id, operation) => {
        assert.equal(kind, "document");
        assert.equal(credential.value, access);
        assert.equal(id, state.operationId);
        assert.equal((operation as { ticket: string }).ticket, state.ticket);
        return opaqueHandle;
      },
      openOperation: async (credential, kind, handle) => {
        assert.equal(kind, "document");
        if (credential.binding.objectId !== actor.objectId || handle !== opaqueHandle) throw new Error("Invalid operation");
        return state;
      },
    }, ...overrides };
}

/** ブラウザーは元ファイルを受付時にだけ送信します。 */
function upload(): Request {
  const form = new FormData(); form.append("input", JSON.stringify({ model: state.model, ...selection }));
  const file = new Uint8Array(2 * 1_048_576); file.set(new TextEncoder().encode("%PDF-1.7"));
  form.append("file", new Blob([file], { type: "application/pdf" }), "input.pdf");
  return new Request(`${portal}/api/tools/documents`, { method: "POST", headers: { origin: portal }, body: form });
}

/** 状態確認はURLを入力させず、封印した参照を同一オリジンへPOSTします。 */
function poll(handle: string): Request {
  return new Request(`${portal}/api/tools/documents/status`, { method: "POST", headers: { origin: portal, "Content-Type": "application/json" }, body: JSON.stringify({ ...selection, handle }) });
}

/** raw fileの転送でも、メタデータ以外をURLへ含めません。 */
function rawUpload(body: ReadableStream<Uint8Array>, headers: Record<string, string> = {}): Request {
  const init: RequestInit & { duplex: "half" } = { method: "POST", duplex: "half", headers: { origin: portal, "Content-Type": "application/pdf", ...headers }, body };
  return new Request(`${portal}/api/tools/documents?${new URLSearchParams({ model: state.model, ...selection })}`, init);
}

test("2MiB文書を1回受付し、本人参照で状態確認後に完全な結果を取得する", async () => {
  let calls = 0; let grants = 0;
  const deps = dependencies({ resolveBearer: async () => { grants++; return trialBearer(access, actor); }, fetch: async (url, init) => {
    calls++;
    if (calls === 1) {
      assert.equal(init?.method, "POST"); assert.equal((init?.body as ArrayBuffer).byteLength, 2 * 1_048_576);
      const job = { operationId: state.operationId, model: state.model, statusPath: state.statusPath, ticket: state.ticket, expiresAt: state.expiresAt };
      return Response.json({ ...job, status: "running" }, { status: 202, headers: { "Retry-After": "3" } });
    }
    assert.equal(String(url), `${gateway}${state.statusPath}`); assert.equal(init?.method, "GET");
    assert.equal(new Headers(init?.headers).get("X-Core-Document-Ticket"), state.ticket);
    return calls === 2 ? Response.json({ operationId: state.operationId, model: state.model, status: "running" }, { status: 202 }) : Response.json(native);
  } });
  const response = await handleDocumentAnalysis(upload(), deps);
  assert.equal(response.status, 202); const pending = await response.json();
  assert.equal(pending.retryAfterSeconds, 3); assert.equal("ticket" in pending, false); assert.equal("statusPath" in pending, false);
  assert.equal(JSON.stringify(pending).includes(access), false);
  assert.equal((await handleDocumentAnalysisStatus(poll(pending.handle), deps)).status, 202);
  const complete = await handleDocumentAnalysisStatus(poll(pending.handle), deps);
  assert.equal(complete.status, 200); assert.equal((await complete.json()).rawResponse.analyzeResult.content, "Complete document");
  assert.equal(calls, 3); assert.equal(grants, 3);
  const denied = await handleDocumentAnalysisStatus(poll(pending.handle), { ...deps, readSession: async () => ({ ...actor, objectId: "77777777-7777-4777-8777-777777777777" }) });
  assert.equal(denied.status, 401);
  assert.equal((await handleDocumentAnalysisStatus(poll("a".repeat(70)), deps)).status, 403);
  assert.equal(calls, 3);
});

test("Portalは202だけを再確認し、元文書を再送せず完了まで待つ", async () => {
  const pending = { operationId: state.operationId, model: state.model, status: "running", handle: opaqueHandle, expiresAt: state.expiresAt, retryAfterSeconds: 2 };
  let polls = 0;
  const result = await waitForDocumentAnalysis(Response.json(pending, { status: 202 }), state.model, selection, new AbortController().signal, {
    wait: async () => undefined,
    fetch: async (url, init) => {
      assert.equal(url, "/api/tools/documents/status"); assert.deepEqual(JSON.parse(String(init?.body)), { ...selection, handle: pending.handle }); polls++;
      return polls === 1 ? Response.json(pending, { status: 202 }) : Response.json({ model: state.model, durationMs: 1000, rawResponse: native });
    },
  });
  assert.equal(result.content, "Complete document"); assert.equal(polls, 2);
});

test("状態確認の通信障害は再確認し、レート制限に達したらエラーを返す", async () => {
  const pending = { operationId: state.operationId, model: state.model, status: "running", handle: opaqueHandle, expiresAt: state.expiresAt, retryAfterSeconds: 2 };
  const waits: number[] = []; let calls = 0;
  const run = waitForDocumentAnalysis(Response.json(pending, { status: 202 }), state.model, selection, new AbortController().signal, {
    wait: async (milliseconds) => { waits.push(milliseconds); },
    fetch: async (url, init) => {
      assert.equal(url, "/api/tools/documents/status");
      assert.equal(JSON.parse(String(init?.body)).handle, pending.handle);
      if (++calls === 1) throw new Error("Synthetic connection failure");
      return Response.json({ error: { code: "RateLimitExceeded" }, retryAfterSeconds: 7 }, { status: 429 });
    },
  });
  await assert.rejects(run, { failure: { error: { code: "RateLimitExceeded" }, retryAfterSeconds: 7 } });
  assert.deepEqual(waits, [2000, 4000]);
});

test("待機中の中止は状態確認のタイマーを停止し、受付済み参照を残す", async () => {
  const pending = { operationId: state.operationId, model: state.model, status: "running", handle: opaqueHandle, expiresAt: state.expiresAt, retryAfterSeconds: 2 };
  const controller = new AbortController(); let retained = ""; let calls = 0;
  const run = waitForDocumentAnalysis(Response.json(pending, { status: 202 }), state.model, selection, controller.signal, { onPending: (job) => { retained = job.handle; queueMicrotask(() => controller.abort()); }, fetch: async () => { calls++; throw new Error("No poll after cancellation"); } });
  await assert.rejects(run); assert.equal(retained, pending.handle); assert.equal(calls, 0);
});

test("raw文書は本人の認可を確認してから逐次転送し、7200秒の提供元RetryAfterも保持する", async () => {
  let granted = false; let produced = 0; let forwarded = 0;
  const packet = new Uint8Array(1_048_576); packet.set(new TextEncoder().encode("%PDF-1.7"));
  const stream = new ReadableStream<Uint8Array>({ pull(controller) { assert.equal(granted, true); if (++produced <= 4) controller.enqueue(packet); else controller.close(); } }, { highWaterMark: 0 });
  const response = await handleDocumentAnalysis(rawUpload(stream), dependencies({
    resolveBearer: async () => { granted = true; return trialBearer(access, actor); },
    fetch: async (_url, init) => {
      assert.equal((init as RequestInit & { duplex: string }).duplex, "half");
      assert.ok(init?.body instanceof ReadableStream);
      const reader = init.body.getReader();
      while (true) { const next = await reader.read(); if (next.done) break; forwarded += next.value.length; }
      const job = { operationId: state.operationId, model: state.model, statusPath: state.statusPath, ticket: state.ticket, expiresAt: state.expiresAt };
      return Response.json({ ...job, status: "running" }, { status: 202, headers: { "Retry-After": "7200" } });
    },
  }));
  assert.equal(response.status, 202); assert.equal(forwarded, 4 * 1_048_576);
  assert.equal((await response.json()).retryAfterSeconds, 7200);
});

test("500MB超過は同じ小さなチャンクを使った逐次計測でも停止し、本文全体を集約しない", async () => {
  const packet = new Uint8Array(1_000_000); packet.set(new TextEncoder().encode("%PDF-1.7"));
  let produced = 0; let cancelled = false;
  const stream = new ReadableStream<Uint8Array>({ pull(controller) { produced++; controller.enqueue(packet); }, cancel() { cancelled = true; } }, { highWaterMark: 0 });
  const response = await handleDocumentAnalysis(rawUpload(stream), dependencies({ fetch: async (_url, init) => {
    const reader = (init!.body as ReadableStream<Uint8Array>).getReader();
    while (!(await reader.read()).done) { /* 同じ1MBチャンクを逐次計測し、保持しません。 */ }
    throw new Error("An oversized upload must fail before completion");
  } }));
  assert.equal(response.status, 413); assert.equal(produced, 501); assert.equal(cancelled, true);
});

test("購読キーは文書送信と状態確認のヘッダーだけに含め、同一ログインの本人と同じキーだけが結果を取得できる", async (context) => {
  const person = { ...actor, sessionId: "33333333-3333-4333-8333-333333333333" };
  const credential = { authentication: "subscription", subscriptionKey: "synthetic-document-subscription-key" } as const;
  const key = credential.subscriptionKey;
  const file = new File(["%PDF-1.7\nExample"], "input.pdf", { type: "application/pdf" });
  let encrypted: Buffer | undefined;
  const database = testDatabase(({ sql, parameters }) => {
    if (sql.startsWith("INSERT")) {
      encrypted = Buffer.from(parameters.find(Buffer.isBuffer)!);
      return [{}];
    }
    return [{ operationCiphertext: encrypted }];
  });
  context.after(() => database.destroy());
  let grants = 0, uploads = 0, checks = 0;
  const deps = dependencies({
    readSession: async () => person,
    readGatewayEnvironment: async () => ({ origin: gateway, keyHeader: "x-test-subscription" }),
    subscriptionOperations: new SubscriptionOperationStore(database, {
      gatewayOrigin: gateway, secret: "synthetic-operation-sealing-secret",
    }),
    resolveBearer: async () => { grants++; throw new Error("Unexpected Bearer request"); },
    fetch: async (url, init) => {
      const forwarded = new Headers(init?.headers);
      assert.equal(forwarded.get("x-test-subscription"), key);
      assert.equal(forwarded.has("authorization"), false);
      assert.equal(forwarded.has("api-key"), false);
      assert.equal(init?.redirect, "error");
      if (init?.method === "POST") {
        uploads++;
        assert.equal(String(url), gateway + "/tools/documents/v1/analyze?model=prebuilt-read");
        assert.equal(forwarded.has("X-Core-Document-Ticket"), false);
        assert.equal(await new Response(init.body).text(), await file.text());
        return Response.json({ ...state, status: "running" }, { status: 202, headers: { "apim-request-id": key } });
      }
      assert.equal(init?.method, "GET");
      assert.equal(String(url), gateway + state.statusPath);
      assert.equal(forwarded.get("X-Core-Document-Ticket"), state.ticket);
      assert.equal(init?.body, undefined);
      return ++checks === 1 ? Response.json({ operationId: state.operationId, model: state.model, status: "running" }, { status: 202 })
        : Response.json(native);
    },
  });
  const signal = new AbortController().signal;
  const submit = await submitDocumentAnalysis(file, state.model, credential, signal, async (url, init) => {
    assert.equal(url, "/api/tools/documents?model=prebuilt-read&authentication=subscription");
    assert.equal(init?.redirect, "error");
    assert.equal(init?.body, file);
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("api-key"), key);
    headers.set("origin", portal);
    return handleDocumentAnalysis(new Request(portal + url, { ...init, headers }), deps);
  });
  assert.equal(submit.status, 202);
  const pending = await submit.clone().json();
  assert.match(pending.handle, /^[A-Za-z0-9_-]{43}$/);
  for (const value of [key, state.ticket, state.statusPath]) assert.equal(JSON.stringify(pending).includes(value), false);

  const check = (value: string, overrides: Partial<DocumentAnalysisDependencies> = {}) => handleDocumentAnalysisStatus(
    new Request(portal + "/api/tools/documents/status", {
      method: "POST", headers: { origin: portal, "api-key": value, "Content-Type": "application/json" },
      body: JSON.stringify({ authentication: "subscription", handle: pending.handle }),
    }), { ...deps, ...overrides });
  assert.equal((await check(key, { readSession: async () => null })).status, 401);
  assert.equal((await check(key, { readSession: async () => ({ ...person, sessionId: person.tenantId }) })).status, 403);
  assert.equal((await check(key, { readSession: async () => ({ ...person, objectId: person.tenantId }) })).status, 403);
  assert.equal((await check("different-synthetic-key")).status, 403);
  assert.equal(checks, 0);
  assert.equal((await handleDocumentAnalysisStatus(poll(pending.handle), { ...deps, resolveBearer: dependencies().resolveBearer })).status, 403);

  const result = await waitForDocumentAnalysis(submit, state.model, credential, signal, {
    wait: async () => undefined,
    fetch: async (url, init) => {
      assert.equal(url, "/api/tools/documents/status");
      assert.equal(init?.redirect, "error");
      const headers = new Headers(init?.headers);
      assert.equal(headers.get("api-key"), key);
      assert.deepEqual(JSON.parse(String(init?.body)), { authentication: "subscription", handle: pending.handle });
      headers.set("origin", portal);
      return handleDocumentAnalysisStatus(new Request(portal + url, { ...init, headers }), deps);
    },
  });
  assert.equal(result.content, "Complete document");
  assert.equal(grants, 0);
  assert.equal(uploads, 1);
  assert.equal(checks, 2);
  for (const reflected of [state.ticket, key]) {
    const response = await check(key, { fetch: async () => Response.json({
      ...native, analyzeResult: { ...native.analyzeResult, content: reflected },
    }) });
    assert.equal(response.status, 502);
    assert.equal((await response.text()).includes(reflected), false);
  }
});
