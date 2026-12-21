import { randomUUID } from "node:crypto";
import assert from "node:assert/strict";
import { trialBearer } from "./helpers/trial-bearer.ts";
import { createServer } from "node:http";
import { once } from "node:events";
import { test } from "node:test";
import WebSocket from "ws";
import { createRealtimeRelay, isRealtimeInternalPath, verifyRealtimeInternalProof, type RealtimeRelayContext, type RealtimeRelayDependencies } from "../lib/realtime-relay.ts";
import type { RealtimeModel } from "../lib/model-types.ts";
import type { RealtimeStreamEvent } from "../lib/realtime-request.ts";

const origin = "https://portal.example.invalid"; const key = "fixture-private-bearer-never-printed";
const actor = { tenantId: "22222222-2222-4222-8222-222222222222", objectId: "33333333-3333-4333-8333-333333333333" };
const model: RealtimeModel = { id: "fixture-realtime", label: "Realtime", providerId: "openai", provider: "OpenAI", family: "realtime", transport: "websocket", apiId: "openai-realtime-ws-v1", operationId: "invoke", path: "/models/openai-realtime/v1/ws/", modelId: "gpt-realtime-2.1", voice: "marin", maxRequestBytes: 65536, maxOutputTokens: 512 };
const context: RealtimeRelayContext = { actor, model, bearer: trialBearer(key, actor), gatewayOrigin: "https://gateway.example.invalid", portalOrigin: origin };
const start = { type: "start", modelId: model.id, authentication: "bearer", maxOutputTokens: 256 };

/** loopback内だけでブラウザーWSを再現し、実際のAPI・認証・課金先には接続しません。 */
async function fixture(overrides: Partial<RealtimeRelayDependencies> = {}) {
  const relay = createRealtimeRelay({ portalOrigin: origin, authorizeUrl: "http://127.0.0.1:3001/api/_internal/realtime/authorize", internalProof: "a".repeat(64),
    stopTimeoutMs: 30,
    authorize: async () => context, runConversation: async (_model, _input, _endpoint, _key, signal, emit) => {
      emit({ type: "status", stage: "connected", elapsedMs: 0 });
      await new Promise<void>((finish) => { if (signal.aborted) finish(); else signal.addEventListener("abort", () => finish(), { once: true }); });
      emit({ type: "complete", durationMs: 1, inputAudioBytes: 0, outputAudioBytes: 0, stopStatus: "transport-closed" });
    }, ...overrides });
  const server = createServer((_request, response) => response.end()); server.on("upgrade", relay.upgrade); server.listen(0, "127.0.0.1"); await once(server, "listening");
  const address = server.address(); assert.ok(address && typeof address !== "string");
  return { relay, url: `ws://127.0.0.1:${address.port}/api/models/realtime/socket`, close: async () => { await relay.shutdown(); await new Promise<void>((finish) => server.close(() => finish())); } };
}
/** 正しいOriginと認証Cookieの有無だけを再現します。Cookie実値はダミーです。 */
function client(url: string, headers: Record<string, string> = {}): WebSocket { return new WebSocket(url, { headers: { Origin: origin, Cookie: "egakumi.portal.session_token=fixture-only", ...headers }, perMessageDeflate: false }); }
/** 先にリスナーを置き、到着順の公開フレームと終端を取りこぼさず収集します。 */
function collect(socket: WebSocket) { const values: RealtimeStreamEvent[] = []; socket.on("message", (value) => values.push(JSON.parse(value.toString()))); return values; }
/** テスト失敗時も短い期限で待機を解除します。 */
async function until(predicate: () => boolean): Promise<void> { const end = Date.now() + 3000; while (!predicate()) { if (Date.now() >= end) throw new Error("Fixture timed out"); await new Promise((finish) => setTimeout(finish, 5)); } }

test("内部proofは未設定・改変・非ASCIIを拒否し、内部URLの符号化表記も公開しない", () => {
  assert.equal(verifyRealtimeInternalProof("a".repeat(64), "a".repeat(64)), true);
  for (const proof of [undefined, "a".repeat(63), "b".repeat(64), "あ".repeat(64)]) assert.equal(verifyRealtimeInternalProof("a".repeat(64), proof), false);
  assert.equal(verifyRealtimeInternalProof(undefined, "a".repeat(64)), false);
  for (const url of ["/api/_internal", "/api/_internal/realtime/authorize", "/api/%5Finternal/realtime/authorize", "/api/%255Finternal/realtime/authorize", "/api//_internal/realtime", "/api/%5c_internal/realtime"]) assert.equal(isRealtimeInternalPath(url), true, url);
  assert.equal(isRealtimeInternalPath("/api/models/realtime/socket"), false);
  assert.equal(isRealtimeInternalPath("/ja/models?return=/api/_internal"), false);
});

test("Origin違い・Cookie欠如・query付きWSを、認可と通話生成の前に拒否する", async () => {
  let called = 0; const app = await fixture({ authorize: async () => { called++; return context; } });
  try {
    for (const [url, headers] of [[app.url, { Origin: "https://other.invalid" }], [app.url, { Cookie: "" }], [`${app.url}?api-key=not-accepted`, {}],
      [app.url, { "api-key": key }], [app.url, { Authorization: `Bearer ${key}` }]] as [string, Record<string, string>][]) {
      const ws = client(url, headers); const status = await new Promise<number>((finish) => { ws.on("unexpected-response", (_request, response) => { finish(response.statusCode ?? 0); response.destroy(); ws.terminate(); }); ws.on("error", () => undefined); });
      assert.equal(status, 403);
    }
    assert.equal(called, 0);
  } finally { await app.close(); }
});

test("開始フレームの期限切れ・任意URL・二重開始で上流を誤って開始しない", async () => {
  let called = 0; const app = await fixture({ firstFrameTimeoutMs: 30, authorize: async () => { called++; return context; } });
  try {
    const first = client(app.url); await once(first, "open"); await once(first, "close"); assert.equal(called, 0);
    const second = client(app.url); const values = collect(second); await once(second, "open"); second.send(JSON.stringify({ ...start, url: "https://other.invalid" })); await once(second, "close");
    assert.ok(values.some((event) => event.type === "error" && event.error.code === "InvalidRequest")); assert.equal(called, 0);
  } finally { await app.close(); }
});

test("Bearer認可の失敗を固定コードで返し、秘密や上流の例外を公開しない", async () => {
  let upstream = 0; const app = await fixture({ authorize: async () => { throw new Error("ApiAuthenticationRequired"); }, runConversation: async () => { upstream++; } });
  try { const ws = client(app.url); const values = collect(ws); await once(ws, "open"); ws.send(JSON.stringify(start)); await once(ws, "close");
    assert.ok(values.some((event) => event.type === "error" && event.error.code === "ApiAuthenticationRequired")); assert.equal(upstream, 0); assert.ok(!JSON.stringify(values).includes(key));
  } finally { await app.close(); }
});

test("認可済み本人のBearerだけで音声を中継し、ユーザーの停止後に回収が終わってから接続を閉じる", async () => {
  const commands: string[] = []; let cleaned = false;
  const app = await fixture({ authorize: async (input) => { assert.equal(input.voice, "cedar"); return context; }, runConversation: async (selected, input, endpoint, credential, signal, emit, register) => {
    assert.equal(selected.id, model.id); assert.deepEqual(input, { modelId: model.id, maxOutputTokens: 256, voice: "cedar" }); assert.equal(credential.value, key); assert.equal(new URL(endpoint).protocol, "wss:");
    const unregister = register((command) => commands.push(command.type)); emit({ type: "status", stage: "connected", elapsedMs: 0 });
    await new Promise<void>((finish) => signal.addEventListener("abort", () => finish(), { once: true }));
    await new Promise((finish) => setTimeout(finish, 15)); cleaned = true; unregister();
    emit({ type: "complete", durationMs: 1, inputAudioBytes: 2, outputAudioBytes: 0, stopStatus: "transport-closed" });
  } });
  try { const ws = client(app.url); const values = collect(ws); await once(ws, "open"); ws.send(JSON.stringify({ ...start, voice: "cedar" })); await until(() => values.some((value) => value.type === "status"));
    ws.send(JSON.stringify({ type: "input_audio", delta: "AAA=", sampleRate: 24000 })); ws.send(JSON.stringify({ type: "cancel_response" })); await until(() => commands.length === 2);
    ws.send(JSON.stringify({ type: "stop" })); await once(ws, "close"); assert.ok(cleaned); assert.deepEqual(commands, ["input_audio", "cancel_response", "stop"]); assert.equal(values.at(-1)?.type, "complete");
    assert.ok(!JSON.stringify(values).includes(key)); assert.ok(!JSON.stringify(values).includes(actor.objectId));
  } finally { await app.close(); }
});

test("120KB超のSDPを中継し、answerを即送信して取消時も所有通話を回収する", async () => {
  const rtc: RealtimeModel = { ...model, id: "fixture-webrtc", transport: "webrtc", apiId: "openai-realtime-control-v1", path: "/models/openai-realtime/v1/calls", observer: { apiId: "openai-realtime-observer-v1", path: "/models/openai-realtime/v1/observer/" } };
  const offer = "v=0\r\nfixture-audio-offer\r\n" + "a=x\r\n".repeat(30_000), answer = "v=0\r\nfixture-audio-answer\r\n" + "a=y\r\n".repeat(25_000);
  let cleaned = false;
  const app = await fixture({ authorize: async (input) => { assert.equal(input.voice, "cedar"); return { ...context, model: rtc }; }, runWebRtc: async (request, dependencies) => {
    const body = await request.json(); assert.equal(body.voice, "cedar"); assert.equal(body.sdp, offer);
    assert.deepEqual(await dependencies.readSession(), actor); assert.equal((await dependencies.resolveBearer!()).value, key);
    return new Response(new ReadableStream({ start(controller) {
      controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({ type: "answer", sdp: answer })}\n\n`));
      request.signal.addEventListener("abort", () => { cleaned = true; controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify({ type: "complete", durationMs: 1, inputAudioBytes: 0, outputAudioBytes: 0, stopStatus: "confirmed" })}\n\n`)); controller.close(); }, { once: true });
    } }));
  } });
  try { const ws = client(app.url); const values = collect(ws); await once(ws, "open"); ws.send(JSON.stringify({ ...start, modelId: rtc.id, voice: "cedar", sdp: offer }));
    await until(() => values.some((value) => value.type === "answer")); assert.equal(cleaned, false);
    assert.ok(values.some((value) => value.type === "answer" && value.sdp === answer));
    ws.send(JSON.stringify({ type: "stop" })); await once(ws, "close"); assert.ok(cleaned); assert.ok(values.some((value) => value.type === "complete" && value.stopStatus === "confirmed"));
  } finally { await app.close(); }
});

test("ブラウザー切断とfront停止の両方で所有通信を取消し、秘密の反射も遮断する", async () => {
  let cleaned = 0; const app = await fixture({ runConversation: async (_model, _input, _endpoint, _key, signal, emit) => {
    emit({ type: "status", stage: "connected", elapsedMs: 0 });
    try { await new Promise<void>((finish) => signal.addEventListener("abort", () => finish(), { once: true })); }
    finally { await new Promise((finish) => setTimeout(finish, 10)); cleaned++; }
  } });
  const first = client(app.url); const firstValues = collect(first); await once(first, "open"); first.send(JSON.stringify(start)); await until(() => firstValues.length > 0); first.terminate(); await until(() => cleaned === 1);
  const second = client(app.url); const secondValues = collect(second); await once(second, "open"); second.send(JSON.stringify(start)); await until(() => secondValues.length > 0); await app.close(); assert.equal(cleaned, 2);
  const secretApp = await fixture({ runConversation: async (_model, _input, _endpoint, _key, _signal, emit) => { emit({ type: "transcript", role: "output", final: true, text: key }); } });
  try { const ws = client(secretApp.url); const values = collect(ws); await once(ws, "open"); ws.send(JSON.stringify(start)); await once(ws, "close"); assert.ok(!JSON.stringify(values).includes(key)); }
  finally { await secretApp.close(); }
});

// JSON にするとエスケープされる文字を含め、復号後の値の反射も検査します。
const subscriptionKey = 'synthetic-realtime-"subscription"-key';
const subscriptionStart = { ...start, authentication: "subscription", subscriptionKey };
const subscriber = { ...actor, sessionId: randomUUID() };
const subscriptionContext: RealtimeRelayContext = { actor: subscriber, model, authentication: "subscription",
  gatewayOrigin: context.gatewayOrigin, portalOrigin: origin };

test("購読キーと Bearer の混在や未選択を拒否し、接続開始後も認証方式を変更しない", async () => {
  let authorizations = 0, sessions = 0;
  const app = await fixture({
    authorize: async (input) => { authorizations++; return input.authentication === "subscription" ? context : subscriptionContext; },
    runConversation: async () => { sessions++; },
  });
  try {
    for (const frame of [{ ...start, subscriptionKey }, { ...start, authentication: "subscription" },
      { ...subscriptionStart, subscriptionKey: "" }, { ...subscriptionStart, subscriptionKey: "left,right" },
      { ...subscriptionStart, subscriptionKey: "invalid\nheader" }, { ...subscriptionStart, bearer: key },
      { ...start, authentication: undefined }, subscriptionStart, start]) {
      const ws = client(app.url);
      const values = collect(ws);
      await once(ws, "open");
      ws.send(JSON.stringify(frame));
      await once(ws, "close");
      assert.ok(values.some((event) => event.type === "error"));
      assert.ok(!JSON.stringify(values).includes(subscriptionKey));
    }
    assert.equal(authorizations, 2);
    assert.equal(sessions, 0);
  } finally { await app.close(); }
});

for (const transport of ["websocket", "webrtc"] as const) test(`購読キーで ${transport} を中継し、内部本人確認と応答にキーを含めない`, async () => {
  const selected = { ...model, transport };
  let authorized = 0, upstream = 0;
  const app = await fixture({
    authorize: async (input) => {
      assert.equal(input.authentication, "subscription");
      assert.ok(!JSON.stringify(input).includes(subscriptionKey));
      authorized++;
      return { ...subscriptionContext, model: selected };
    },
    runConversation: async (_model, input, endpoint, credential, _signal, emit) => {
      assert.deepEqual(input, { modelId: model.id, maxOutputTokens: 256 });
      assert.ok(!endpoint.includes(subscriptionKey));
      assert.equal(credential.bearer, undefined);
      assert.equal(credential.value, subscriptionKey);
      assert.deepEqual(credential.headers, { "api-key": subscriptionKey });
      assert.deepEqual(credential.session, subscriber);
      upstream++;
      emit({ type: "transcript", role: "output", final: true, text: subscriptionKey });
    },
    runWebRtc: async (request, dependencies) => {
      assert.ok(!request.url.includes(subscriptionKey));
      assert.equal(request.headers.get("api-key"), subscriptionKey);
      assert.equal(request.headers.has("authorization"), false);
      assert.equal(dependencies.resolveBearer, undefined);
      assert.deepEqual(await dependencies.readSession(), subscriber);
      assert.ok(!(await request.text()).includes(subscriptionKey));
      upstream++;
      return new Response(`data: ${JSON.stringify({ type: "transcript", role: "output", final: true, text: subscriptionKey })}\n\n`);
    },
  });
  try {
    const ws = client(app.url);
    const values = collect(ws);
    await once(ws, "open");
    ws.send(JSON.stringify({ ...subscriptionStart, ...(transport === "webrtc" ? { sdp: "synthetic-audio-sdp-offer" } : {}) }));
    await once(ws, "close");
    assert.equal(authorized, 1);
    assert.equal(upstream, 1);
    assert.ok(!JSON.stringify(values).includes(subscriptionKey));
    assert.ok(values.some((event) => event.type === "error"));
  } finally { await app.close(); }
});
