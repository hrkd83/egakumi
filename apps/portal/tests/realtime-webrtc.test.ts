import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { test } from "node:test";
import { ApiAuthenticationError } from "../lib/api-auth/settings.ts";
import { type RealtimeCall } from "../lib/realtime-call-handle.ts";
import { trialBearer } from "./helpers/trial-bearer.ts";
import { handleRealtimeStop, handleRealtimeWebRtc, validateRealtimeSdp, type RealtimeControlSocket, type RealtimeWebRtcDependencies } from "../lib/realtime-webrtc.ts";
import { realtimeStreamEventSchema, type RealtimeStreamEvent } from "../lib/realtime-request.ts";
import type { RealtimeModel } from "../lib/model-types.ts";
import { REALTIME_CONVERSATION_INSTRUCTIONS } from "../lib/realtime-protocol.ts";
import { defaultRealtimeInput, getRealtimeIntegrationCode, getRealtimeRequestExample, getRealtimeRequestSchema } from "../lib/realtime-integration.ts";
import { MAX_BUFFERED_BODY_BYTES } from "../lib/model-runtime-limits.ts";

const actor = { tenantId: "22222222-2222-4222-8222-222222222222", objectId: "33333333-3333-4333-8333-333333333333" };
const key = "test-only-realtime-bearer";
const portalOrigin = "https://portal.example.invalid"; const gatewayOrigin = "https://gateway.example.invalid";
const sdp = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=sendrecv\r\n";
const realtime: RealtimeModel = { id: "realtime-webrtc", label: "Realtime", providerId: "openai", provider: "OpenAI", family: "realtime", transport: "webrtc", apiId: "openai-realtime-control-v1", operationId: "realtime-create", path: "/models/openai-realtime/v1/calls", modelId: "gpt-realtime-2.1", voice: "marin", maxRequestBytes: 131072, maxOutputTokens: 512, observer: { apiId: "openai-realtime-observer-v1", path: "/models/openai-realtime/v1/observer/" }, hangupPath: "/models/openai-realtime/v1/calls/{callId}/hangup" };
const live: RealtimeModel = { ...realtime, id: "live-webrtc", family: "live", apiId: "openai-live-control-v1", operationId: "live-create", path: "/models/openai-live/v1/sessions", modelId: "gpt-live-1", observer: undefined, hangupPath: undefined };
const voice: RealtimeModel = { ...live, id: "voice-webrtc", providerId: "azure-ai-speech", provider: "Azure AI Speech", family: "voice-live", apiId: "azure-voice-live-webrtc-v1", operationId: "invoke", path: "/models/voice-live/v1/webrtc/", modelId: "gpt-6.1-sol", voice: "ja-JP-NanamiNeural", maxOutputTokens: 128000, numericMaxOutputTokens: 4096, supportsMaximumOutput: true };
const callId = "private-call-identifier";
/** APIMから返る所有チケットの構造だけを模した、外部では使えないfixtureです。 */
function ticket(seconds = 590): string { return `${Buffer.from(JSON.stringify({ v: 4, subscriptionId: "", callerId: `user:${actor.tenantId}:${actor.objectId}`, callId, exp: Math.floor(Date.now() / 1000) + seconds })).toString("base64url")}.test-only-signature`; }
/** HTTPとWSSの上流だけを差し替え、本人・Bearer・SDPの実検査を通します。 */
function dependencies(overrides: Partial<RealtimeWebRtcDependencies> = {}): RealtimeWebRtcDependencies {
  return { timeoutMs: 100, readSession: async () => ({ ...actor, name: "Fixture account", email: "fixture@example.invalid" }), readPortalOrigin: () => portalOrigin, readModels: () => [realtime, live, voice], readGatewayEnvironment: async () => ({ origin: gatewayOrigin }),
    resolveBearer: async () => trialBearer(key, actor),
    bearerOperations: {
      sealOperation: async (credential, kind, _id, call) => {
        assert.equal(credential.binding.objectId, actor.objectId);
        assert.equal(kind, "realtime");
        return testHandle(call as RealtimeCall).slice(3);
      },
      openOperation: async (credential, kind, handle) => {
        assert.equal(credential.binding.objectId, actor.objectId);
        assert.equal(kind, "realtime");
        return testCall(`r2.${handle}`);
      },
      stopRealtimeCall: async (credential, call, send) => send(credential.value, call.ticket, AbortSignal.timeout(100)),
    },
    fetch: async (url) => String(url).endsWith("/hangup") ? new Response(null, { status: 204 }) : new Response(sdp, { status: 201, headers: { "Content-Type": "application/sdp", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": ticket() } }),
    connectWebSocket: async () => socket([{ type: "session.created", secret: key }, { type: "response.done", response: { status: "completed", usage: { input_tokens: 3, output_tokens: 4, total_tokens: 7, private: key }, output: key } }]), ...overrides };
}
/** 既知の制御イベントだけを返し、待機中の取消も再現できるsocketです。 */
function socket(events: unknown[], closed?: () => void): RealtimeControlSocket {
  return { send: async () => undefined, receive: async (signal) => {
    if (events.length) return events.shift();
    return new Promise((_, reject) => { if (signal.aborted) reject(new Error("aborted")); else signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }); });
  }, close: async () => { closed?.(); } };
}
/** 公開される入力には、認証方式と設定、ブラウザー生成SDPしか含めません。 */
function request(model = realtime, extra: Record<string, unknown> = {}, headers: Record<string, string> = {}, signal?: AbortSignal): Request {
  return new Request(`${portalOrigin}/api/models/realtime/webrtc`, { method: "POST", headers: { origin: portalOrigin, "Content-Type": "application/json", ...headers }, body: JSON.stringify({ modelId: model.id, ...(model.family !== "live" && model.family !== "transcription" ? { maxOutputTokens: 256 } : {}), authentication: "bearer", sdp, ...extra }), signal });
}
/** 生の上流イベントではなく、全件が公開SSE契約へ適合することを確認して取り出します。 */
async function events(response: Response): Promise<RealtimeStreamEvent[]> { return (await response.text()).split("\n\n").filter(Boolean).map((part) => realtimeStreamEventSchema.parse(JSON.parse(part.replace(/^data: /, "")))); }

/** SQLの暗号化参照と同形の合成参照です。データベースや実際の認可を使いません。 */
function testHandle(call: RealtimeCall): string { return `r2.${Buffer.from(JSON.stringify(call)).toString("base64url")}`; }
function testCall(handle: string): RealtimeCall { return JSON.parse(Buffer.from(handle.slice(3), "base64url").toString("utf8")); }

test("SDPは音声track・先頭形式・サイズを検査し、映像とNULLを拒否する", () => {
  assert.equal(validateRealtimeSdp(sdp), sdp);
  for (const value of ["not-sdp", "v=0\r\ns=no audio\r\n", `${sdp}m=video 9 RTP/AVP 96\r\n`, `${sdp}\0`]) assert.throws(() => validateRealtimeSdp(value));
});

test("135KB超のSDP要求と100KB超のanswerを通し、実行環境の本文上限は維持する", async () => {
  const selected = { ...realtime, maxRequestBytes: MAX_BUFFERED_BODY_BYTES }, longSdp = sdp + "a=synthetic-attribute\r\n".repeat(7000);
  const body = JSON.stringify({ modelId: selected.id, maxOutputTokens: 256, authentication: "bearer", sdp: longSdp });
  assert.ok(Buffer.byteLength(body) > 135_000);
  let creates = 0; const original = dependencies();
  const context = dependencies({ readModels: () => [selected], fetch: async (url, init) => {
    if (String(url).endsWith("/hangup")) return original.fetch!(url, init);
    creates++; assert.equal(JSON.parse(init!.body as string).sdp, longSdp);
    return new Response(longSdp, { status: 201, headers: { "Content-Type": "application/sdp", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": ticket() } });
  } });
  const output = await events(await handleRealtimeWebRtc(request(selected, { sdp: longSdp }, { "Content-Length": String(Buffer.byteLength(body)) }), context));
  assert.equal(creates, 1); assert.ok(output.some((event) => event.type === "answer" && event.sdp === longSdp));
  assert.ok(output.some((event) => event.type === "complete" && event.stopStatus === "confirmed"));
  assert.equal((await handleRealtimeWebRtc(request(selected, {}, { "Content-Length": String(MAX_BUFFERED_BODY_BYTES + 1) }), context)).status, 413);
  assert.equal(creates, 1);
});

test("未認証・異なるOrigin・不正入力は、上流呼び出しとBearer取得の前に拒否する", async () => {
  let calls = 0; const context = dependencies({ fetch: async () => { calls++; throw new Error(key); }, resolveBearer: async () => { calls++; return trialBearer(key, actor); } });
  assert.equal((await handleRealtimeWebRtc(request(realtime, {}, { origin: "https://other.invalid" }), context)).status, 403);
  assert.equal((await handleRealtimeWebRtc(request(realtime, {}, { "sec-fetch-site": "cross-site" }), context)).status, 403);
  assert.equal((await handleRealtimeWebRtc(request(), { ...context, readSession: async () => null })).status, 401);
  assert.equal((await handleRealtimeWebRtc(request(), { ...context, readSession: async () => { throw new Error(key); } })).status, 503);
  for (const extra of [{ modelId: "other" }, { sdp: "invalid" }, { url: "https://elsewhere.invalid" }, { apiKey: key }, { maxOutputTokens: 513 }]) assert.equal((await handleRealtimeWebRtc(request(realtime, extra), context)).status, 400);
  assert.equal(calls, 0);
});

test("WebRTC開始はJSONの大小文字と区切り前の空白を許容し、上流へ正規のJSONを送る", async () => {
  for (const contentType of ["application/json", "Application/JSON", "APPLICATION/JSON; charset=UTF-8", "Application/JSON \t; charset=UTF-8"]) {
    let creates = 0; const original = dependencies();
    const response = await handleRealtimeWebRtc(request(realtime, {}, { "Content-Type": contentType }), dependencies({ fetch: async (url, init) => {
      if (!String(url).endsWith("/hangup")) {
        creates++; assert.equal(new Headers(init?.headers).get("Content-Type"), "application/json");
        assert.deepEqual(JSON.parse(String(init?.body)), { sdp });
      }
      return original.fetch!(url, init);
    } }));
    assert.equal(response.status, 200);
    const output = await events(response);
    assert.equal(creates, 1); assert.ok(output.some((event) => event.type === "answer"));
    assert.ok(!output.some((event) => event.type === "error"));
  }
});

test("Realtime停止はJSONの大小文字と区切り前の空白を許容して同じ停止処理を行う", async () => {
  const handle = testHandle({ version: 2, modelId: realtime.id, callId, ticket: ticket(), expiresAt: Date.now() + 300_000 });
  for (const contentType of ["application/json", "Application/JSON", "APPLICATION/JSON; charset=UTF-8", "Application/JSON \t; charset=UTF-8"]) {
    let calls = 0;
    const input = new Request(`${portalOrigin}/api/models/realtime/stop`, { method: "POST", headers: { origin: portalOrigin, "Content-Type": contentType }, body: JSON.stringify({ handle }) });
    const response = await handleRealtimeStop(input, dependencies({ fetch: async (url, init) => {
      calls++; assert.equal(String(url), gatewayOrigin + `/models/openai-realtime/v1/calls/${callId}/hangup`);
      assert.equal(new Headers(init?.headers).get("Content-Type"), "application/json");
      return new Response(null, { status: 204 });
    } }));
    assert.equal(response.status, 200); assert.deepEqual(await response.json(), { stopStatus: "confirmed" }); assert.equal(calls, 1);
  }
});

test("RealtimeのJSONに似た別MIMEと未指定MIMEは本文・Bearer・上流の前に拒否し、認証順を保つ", async () => {
  let sideEffects = 0;
  const context = dependencies({
    readModels: () => { sideEffects++; return [realtime]; },
    resolveBearer: async () => { sideEffects++; return trialBearer(key, actor); },
    fetch: async () => { sideEffects++; throw new Error("Unexpected request"); },
    connectWebSocket: async () => { sideEffects++; throw new Error("Unexpected connection"); },
  });
  for (const handler of [handleRealtimeWebRtc, handleRealtimeStop]) {
    for (const contentType of ["application/jsonx", "text/application/json", "application/json, text/plain", "text/plain", ""]) {
      const input = request(realtime, {}, { "Content-Type": contentType });
      const response = await handler(input, context);
      assert.equal(response.status, 415); assert.deepEqual(await response.json(), { error: { code: "InvalidRequest" } });
      assert.equal(input.bodyUsed, false);
    }
    const missing = request(); missing.headers.delete("Content-Type");
    assert.equal((await handler(missing, context)).status, 415); assert.equal(missing.bodyUsed, false);
    assert.equal((await handler(request(realtime, {}, { "Content-Type": "text/plain" }), { ...context, readSession: async () => null })).status, 401);
    assert.equal((await handler(request(realtime, {}, { origin: "https://other.invalid", "Content-Type": "text/plain" }), context)).status, 403);
  }
  assert.equal(sideEffects, 0);
});

test("停止handleと同名を含むqueryは本文・Bearer・モデルを読む前に拒否し、認証順を保つ", async () => {
  let sideEffects = 0;
  const context = dependencies({
    readModels: () => { sideEffects++; return [realtime]; },
    resolveBearer: async () => { sideEffects++; return trialBearer(key, actor); },
    fetch: async () => { sideEffects++; throw new Error("Unexpected request"); },
  });
  for (const query of ["?handle=synthetic", "?call_id=synthetic", "?unused=one&unused=two"]) {
    const input = new Request(`${portalOrigin}/api/models/realtime/stop${query}`, {
      method: "POST", headers: { origin: portalOrigin, "Content-Type": "application/json" }, body: "invalid-json",
    });
    const response = await handleRealtimeStop(input, context);
    assert.equal(response.status, 400); assert.deepEqual(await response.json(), { error: { code: "InvalidRequest" } });
    assert.equal(input.bodyUsed, false);
  }
  const unauthenticated = new Request(`${portalOrigin}/api/models/realtime/stop?handle=synthetic`, {
    method: "POST", headers: { origin: portalOrigin, "Content-Type": "application/json" }, body: "{}",
  });
  assert.equal((await handleRealtimeStop(unauthenticated, { ...context, readSession: async () => null })).status, 401);
  assert.equal(unauthenticated.bodyUsed, false); assert.equal(sideEffects, 0);
});

test("WebRTCの未知音声と別系列の音声はBearer取得・上流接続前に拒否する", async () => {
  let sideEffects = 0;
  const context = dependencies({
    resolveBearer: async () => { sideEffects++; return trialBearer(key, actor); },
    fetch: async () => { sideEffects++; throw new Error("Unexpected request"); },
    connectWebSocket: async () => { sideEffects++; throw new Error("Unexpected connection"); },
  });
  for (const [model, selectedVoice] of [[realtime, "unregistered"], [realtime, "ja-JP-NanamiNeural"], [voice, "cedar"], [voice, " ja-JP-KeitaNeural"], [realtime, "a".repeat(151)]] as const) {
    assert.equal((await handleRealtimeWebRtc(request(model, { voice: selectedVoice }), context)).status, 400);
  }
  assert.equal(sideEffects, 0);
});

test("Realtimeの音声選択を受け付けてもcalls作成本文はSDPだけを維持する", async () => {
  let created = 0; const original = dependencies();
  const output = await events(await handleRealtimeWebRtc(request(realtime, { voice: "cedar" }), { ...original, fetch: async (url, init) => {
    if (!String(url).endsWith("/hangup")) { created++; assert.deepEqual(JSON.parse(init?.body as string), { sdp }); }
    return original.fetch!(url, init);
  } }));
  assert.equal(created, 1); assert.ok(output.some((event) => event.type === "answer"));
});

test("Bearerが失効していれば通話作成もobserver接続も始めない", async () => {
  let calls = 0;
  const failure = await handleRealtimeWebRtc(request(), dependencies({
    resolveBearer: async () => { throw new ApiAuthenticationError("ApiAuthenticationRequired", 401); },
    fetch: async () => { calls++; throw new Error("not called"); },
    connectWebSocket: async () => { calls++; throw new Error("not called"); },
  }));
  assert.equal(failure.status, 401);
  assert.equal(calls, 0);
});

test("APIMの小さい時計差で正常な所有情報を捨てず、停止参照の期限は延長しない", async () => {
  const before = Date.now();
  const response = await handleRealtimeWebRtc(request(), dependencies({ timeoutMs: 100,
    fetch: async (url) => String(url).endsWith("/hangup") ? new Response(null, { status: 204 }) : new Response(sdp, { status: 201, headers: { "Content-Type": "application/sdp", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": ticket(601) } }),
  }));
  const output = await events(response);
  const answer = output.find((event) => event.type === "answer");
  assert.ok(answer?.type === "answer" && answer.handle);
  const call = testCall(answer.handle);
  assert.ok(call.expiresAt <= Date.now() + 590_000 && call.expiresAt >= before);
  assert.equal(output.at(-1)?.type, "complete");
  assert.ok(output.some((event) => event.type === "complete" && event.stopStatus === "confirmed"));
});

test("Realtimeはobserverを接続してからanswerを送り、所有情報を隠して正常終了する", async () => {
  const calls: string[] = []; let observerConnected = false; let closed = false;
  const response = await handleRealtimeWebRtc(request(), dependencies({ fetch: async (url, init) => {
    calls.push(String(url)); const headers = new Headers(init?.headers); assert.equal(headers.get("Authorization"), `Bearer ${key}`); assert.equal(init?.redirect, "error");
    if (String(url).endsWith("/hangup")) { assert.ok(headers.get("X-Core-Call-Ticket")); return new Response(null, { status: 204 }); }
    assert.deepEqual(JSON.parse(init?.body as string), { sdp }); return dependencies().fetch!(url, init);
  }, connectWebSocket: async (url, headers) => {
    observerConnected = true; assert.equal(new URL(url).searchParams.get("call_id"), callId); assert.equal(new URL(url).pathname, realtime.observer!.path); assert.ok(headers["X-Core-Call-Ticket"]);
    return socket([{ type: "response.done", response: { status: "completed", usage: { total_tokens: 7, [key]: 1 } } }], () => { closed = true; });
  } }));
  assert.equal(response.headers.get("content-type"), "text/event-stream; charset=utf-8");
  const output = await events(response); assert.ok(observerConnected); assert.ok(closed); const answer = output.find((event) => event.type === "answer"); assert.ok(answer?.type === "answer" && answer.handle);
  assert.equal(testCall(answer.handle).callId, callId); assert.ok(!JSON.stringify(output).includes(callId)); assert.ok(!JSON.stringify(output).includes(key));
  assert.equal(output.at(-1)?.type, "complete"); assert.deepEqual(output.find((event) => event.type === "usage"), { type: "usage", values: { total_tokens: 7 } });
  assert.equal((output.at(-1) as { stopStatus: string }).stopStatus, "confirmed"); assert.equal(calls.length, 2);
});

test("SDP不正でも作成済み通話を回収し、停止未確認のときだけ復旧参照を残す", async () => {
  let stopped = 0;
  const output = await events(await handleRealtimeWebRtc(request(), dependencies({ fetch: async (url) => {
    if (String(url).endsWith("/hangup")) { stopped++; return new Response(null, { status: 503 }); }
    return new Response("not-sdp", { status: 201, headers: { "Content-Type": "application/sdp", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": ticket() } });
  } })));
  assert.equal(stopped, 1); assert.equal(output.some((event) => event.type === "answer"), false);
  const last = output.at(-1); assert.ok(last?.type === "complete" && last.handle); assert.equal(last.stopStatus, "unconfirmed"); assert.equal(testCall(last.handle).callId, callId);
  assert.ok(output.some((event) => event.type === "error")); assert.ok(!JSON.stringify(output).includes(callId));
});

test("複数の応答と割込み後も会話を維持し、利用者の停止で通話を回収する", async () => {
  const cancelled = new AbortController(); let stopped = 0; let closed = false;
  const context = dependencies();
  const response = await handleRealtimeWebRtc(request(realtime, {}, {}, cancelled.signal), dependencies({ timeoutMs: 5000,
    fetch: async (url, init) => { if (String(url).endsWith("/hangup")) stopped++; return context.fetch!(url, init); },
    connectWebSocket: async () => socket([
      { type: "response.done", response: { status: "completed", usage: { total_tokens: 7 } } },
      { type: "response.done", response: { status: "cancelled" } },
      { type: "response.done", response: { status: "incomplete" } },
    ], () => { closed = true; }),
  }));
  const reader = response.body!.getReader(); let transcript = "";
  while ((transcript.match(/"eventType":"response.done"/g) ?? []).length < 3) {
    const chunk = await reader.read(); assert.equal(chunk.done, false); transcript += new TextDecoder().decode(chunk.value);
  }
  assert.equal(stopped, 0); assert.equal(closed, false);
  cancelled.abort();
  while (true) { const chunk = await reader.read(); if (chunk.done) break; transcript += new TextDecoder().decode(chunk.value); }
  assert.equal(stopped, 1); assert.equal(closed, true); assert.ok(transcript.includes('"stopStatus":"confirmed"'));
});

test("APIMが502で未回収の所有情報を返しても、同じ本人のBearerで停止を試みる", async () => {
  let stopped = 0;
  const output = await events(await handleRealtimeWebRtc(request(), dependencies({ fetch: async (url) => {
    if (String(url).endsWith("/hangup")) { stopped++; return new Response(null, { status: 204 }); }
    return new Response(null, { status: 502, headers: { "X-Core-Cleanup-Status": "unconfirmed", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": ticket() } });
  } })));
  assert.equal(stopped, 1); assert.ok(output.some((event) => event.type === "error")); assert.equal((output.at(-1) as { stopStatus: string }).stopStatus, "confirmed");
});

test("observer接続失敗はanswerを公開せず、通話を停止する", async () => {
  let stopped = 0; const context = dependencies();
  const output = await events(await handleRealtimeWebRtc(request(), { ...context, fetch: async (url, init) => { if (String(url).endsWith("/hangup")) stopped++; return context.fetch!(url, init); }, connectWebSocket: async () => { throw new Error(key); } }));
  assert.equal(stopped, 1); assert.ok(!output.some((event) => event.type === "answer")); assert.ok(!JSON.stringify(output).includes(key));
});

test("SSE受信を中止しても、Bearerを使うサーバー側の停止処理は継続する", async () => {
  let stopped = 0; let resolveStop: () => void = () => undefined; const stoppedPromise = new Promise<void>((resolve) => { resolveStop = resolve; }); const context = dependencies();
  const response = await handleRealtimeWebRtc(request(), { ...context, connectWebSocket: async () => socket([]), fetch: async (url, init) => { if (String(url).endsWith("/hangup")) { stopped++; resolveStop(); } return context.fetch!(url, init); } });
  const reader = response.body!.getReader(); while (true) { const chunk = await reader.read(); if (new TextDecoder().decode(chunk.value).includes('"type":"answer"')) break; }
  await reader.cancel(); await stoppedPromise; assert.equal(stopped, 1);
});

test("Liveは固定instructionsとmarinで開始し、契約にないhangup成功を主張しない", async () => {
  let calls = 0;
  const output = await events(await handleRealtimeWebRtc(request(live), dependencies({ timeoutMs: 20, fetch: async (_, init) => { calls++; const body = JSON.parse(init?.body as string); assert.equal(body.voice, "marin"); assert.equal(body.instructions, REALTIME_CONVERSATION_INSTRUCTIONS); assert.equal(body.model, undefined); return Response.json({ sessionId: "private-live-id", sdp }); } })));
  assert.equal(calls, 1); assert.ok(output.some((event) => event.type === "answer")); assert.equal((output.at(-1) as { stopStatus: string }).stopStatus, "transport-closed"); assert.ok(!JSON.stringify(output).includes("private-live-id"));
});

/** 別々に作るガイド・要求例と実BFFを比較し、ガイド自身だけを期待値にしません。 */
test("Live RTCの五言語ガイドとJSON・部分schemaは実BFFの固定指示・音声・SDPと一致する", async () => {
  const expected = { sdp, instructions: REALTIME_CONVERSATION_INSTRUCTIONS, voice: "marin" };
  let captured: unknown; let calls = 0;
  const output = await events(await handleRealtimeWebRtc(request(live, { voice: "marin" }), dependencies({ timeoutMs: 20,
    fetch: async (url, init) => {
      calls++; assert.equal(String(url), gatewayOrigin + live.path);
      assert.equal(init?.method, "POST"); assert.equal(init?.redirect, "error");
      const headers = new Headers(init?.headers);
      assert.equal(headers.get("Content-Type"), "application/json"); assert.equal(headers.get("Authorization"), `Bearer ${key}`);
      captured = JSON.parse(String(init?.body));
      return Response.json({ sessionId: "isolated-guide-live-id", sdp });
    },
  })));
  assert.equal(calls, 1); assert.deepEqual(captured, expected);
  assert.ok(output.some((event) => event.type === "answer"));
  const input = { ...defaultRealtimeInput(live), voice: "marin" };
  const example = JSON.parse(getRealtimeRequestExample(live, input));
  assert.equal(example.method, "POST"); assert.equal(example.contentType, "application/json");
  assert.equal(example.body.sdp, "<browser-generated audio-only SDP offer>");
  assert.deepEqual({ ...example.body, sdp }, captured);
  const schema = getRealtimeRequestSchema(live) as { required: string[]; properties: Record<string, { type?: string; enum?: string[]; maxLength?: number }> };
  assert.ok(schema.required.includes("sdp")); assert.equal(schema.properties.instructions.type, "string");
  assert.equal(schema.properties.instructions.maxLength, undefined);
  assert.equal(schema.properties.voice.type, "string");
  const bodyPatterns = {
    typescript: /body: ("(?:\\.|[^"\\])*")/,
    python: /data=("(?:\\.|[^"\\])*")/,
    php: /CURLOPT_POSTFIELDS => ("(?:\\.|[^"\\])*")/,
    csharp: /new StringContent\(("(?:\\.|[^"\\])*")/,
  };
  for (const language of ["typescript", "python", "php", "csharp", "curl"] as const) {
    const code = getRealtimeIntegrationCode(live, input, gatewayOrigin, language);
    assert.ok(code.includes(gatewayOrigin + live.path)); assert.ok(code.includes("GATEWAY_ACCESS_TOKEN")); assert.ok(!code.includes(key));
    const match = language === "curl" ? /# offer\.json: ([^\n]+)/.exec(code) : bodyPatterns[language].exec(code);
    assert.ok(match, language);
    const body = JSON.parse(language === "curl" ? match[1] : JSON.parse(match[1]));
    assert.equal(body.sdp, "<audio-only SDP offer>", language);
    assert.deepEqual({ ...body, sdp }, captured, language);
  }
});

for (const maxOutputTokens of [256, "model-max"] as const) test(`Voice Liveは専用WSSでSDPと選択音声・出力上限を交換する（${maxOutputTokens}）`, async () => {
  let sent: unknown; let closed = false;
  const cancelled = new AbortController();
  const response = await handleRealtimeWebRtc(request(voice, { maxOutputTokens, voice: "ja-JP-KeitaNeural" }, {}, cancelled.signal), dependencies({ connectWebSocket: async (url, headers) => {
    assert.equal(url, gatewayOrigin.replace("https:", "wss:") + voice.path); assert.equal(headers.Authorization, `Bearer ${key}`);
    return { ...socket([{ type: "rtc.call.sdp.created", sdp_answer: sdp, private: key }, { type: "response.done", response: { status: "completed" } }], () => { closed = true; }), send: async (value) => { sent = value; } };
  }, fetch: async () => { throw new Error("Voice Live must use its WSS contract"); } }));
  const reader = response.body!.getReader(); const chunks: Uint8Array[] = [];
  while (true) { const chunk = await reader.read(); assert.equal(chunk.done, false); chunks.push(chunk.value!); if (new TextDecoder().decode(chunk.value).includes('"eventType":"response.done"')) break; }
  assert.equal(closed, false, "生成が完了しても、音声受信を待つ制御WSSを閉じない");
  cancelled.abort();
  while (true) { const chunk = await reader.read(); if (chunk.done) break; chunks.push(chunk.value); }
  const output = await events(new Response(Buffer.concat(chunks)));
  const offer = sent as { type: string; sdp_offer: string; session: { voice: unknown; turn_detection: unknown; max_response_output_tokens: number | "inf" } };
  assert.equal(offer.type, "rtc.call.sdp.create"); assert.equal(offer.sdp_offer, sdp); assert.deepEqual(offer.session.voice, { type: "azure-standard", name: "ja-JP-KeitaNeural" }); assert.equal(offer.session.max_response_output_tokens, maxOutputTokens === "model-max" ? "inf" : maxOutputTokens); assert.ok(offer.session.turn_detection); assert.ok(closed);
  assert.equal((output.at(-1) as { stopStatus: string }).stopStatus, "transport-closed"); assert.ok(!JSON.stringify(output).includes(key));
});

test("停止参照は本人のBearerを再確認し、固定hangupだけを呼ぶ", async () => {
  const value: RealtimeCall = { version: 2, modelId: realtime.id, callId, ticket: ticket(), expiresAt: Date.now() + 300_000 };
  const handle = testHandle(value); let calls = 0;
  const stop = (body = { handle }) => new Request(`${portalOrigin}/api/models/realtime/stop`, { method: "POST", headers: { origin: portalOrigin, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const response = await handleRealtimeStop(stop(), dependencies({ fetch: async (url, init) => { calls++; assert.equal(String(url), gatewayOrigin + `/models/openai-realtime/v1/calls/${callId}/hangup`); assert.equal(new Headers(init?.headers).get("X-Core-Call-Ticket"), value.ticket); return new Response(null, { status: 204 }); } }));
  assert.deepEqual(await response.json(), { stopStatus: "confirmed" }); assert.equal(calls, 1);
  assert.equal((await handleRealtimeStop(stop(), dependencies({ readSession: async () => ({ ...actor, objectId: "44444444-4444-4444-8444-444444444444" }) }))).status, 401);
  assert.equal((await handleRealtimeStop(stop(), dependencies({ resolveBearer: async () => { throw new ApiAuthenticationError("ApiAuthenticationRequired", 401); } }))).status, 401);
  const failed = await handleRealtimeStop(stop(), dependencies({ fetch: async () => new Response(null, { status: 404 }) })); assert.equal(failed.status, 502); assert.deepEqual(await failed.json(), { stopStatus: "unconfirmed" });
});

test("Bearerのv4所有チケットでobserverを開き、同じ本人の固定hangupを一度だけ実行する", async () => {
  const access = randomBytes(32).toString("base64url");
  const bearer = { value: access, expiresAt: Date.now() + 600_000, accessExpiresAt: Date.now() + 700_000, generation: 3,
    binding: { ...actor, sessionId: randomUUID(), hash: "a".repeat(64) } };
  const signedTicket = `${Buffer.from(JSON.stringify({
    v: 4, subscriptionId: "", callerId: `user:${actor.tenantId}:${actor.objectId}`,
    callId, exp: Math.floor(Date.now() / 1000) + 500,
  })).toString("base64url")}.test-only-signature`;
  const actions: string[] = [];
  function checkHeaders(input: HeadersInit | undefined) {
    const headers = new Headers(input);
    assert.equal(headers.get("Authorization"), `Bearer ${access}`);
    assert.equal(headers.get("api-key"), null);
    return headers;
  }
  const response = await handleRealtimeWebRtc(request(), dependencies({
    resolveBearer: async () => bearer,
    bearerOperations: {
      sealOperation: async (credential, kind, id, value) => {
        assert.equal(credential.generation, 3);
        assert.equal(kind, "realtime");
        assert.match(id, /^[0-9a-f-]{36}$/);
        assert.equal((value as { version: number }).version, 2);
        actions.push("seal");
        return "opaque".repeat(11);
      },
      openOperation: async () => { throw new Error("Unexpected handle replay"); },
      stopRealtimeCall: async (credential, call, send) => {
        assert.equal(credential, bearer);
        assert.equal(call.callId, callId);
        assert.ok(credential.accessExpiresAt > credential.expiresAt);
        return send(access, call.ticket, AbortSignal.timeout(100));
      },
    },
    fetch: async (url, options) => {
      const headers = checkHeaders(options?.headers);
      if (String(url).endsWith("/hangup")) {
        actions.push("hangup");
        assert.equal(headers.get("X-Core-Call-Ticket"), signedTicket);
        return new Response(null, { status: 204 });
      }
      actions.push("create");
      return new Response(sdp, { status: 201, headers: {
        "Content-Type": "application/sdp", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": signedTicket,
      } });
    },
    connectWebSocket: async (_url, headers) => {
      assert.equal(checkHeaders(headers).get("X-Core-Call-Ticket"), signedTicket);
      actions.push("observer");
      return socket([], () => { actions.push("observer-close"); });
    },
    timeoutMs: 35,
  }));
  assert.equal(response.status, 200);
  const emitted = await events(response);
  assert.deepEqual(actions, ["create", "seal", "observer", "observer-close", "hangup"]);
  assert.equal(emitted.some((event) => event.type === "answer" && event.handle?.startsWith("r2.")), true);
  assert.equal(emitted.some((event) => event.type === "complete" && event.stopStatus === "confirmed"), true);
  const serialized = JSON.stringify(emitted);
  assert.ok(!serialized.includes(access) && !serialized.includes(signedTicket));
});

const subscriptionKey = "synthetic-subscription-key-for-realtime";
const subscriptionSession = { ...actor, sessionId: "11111111-1111-4111-8111-111111111111" };
const subscriptionHandle = "s".repeat(43);
const keyHeaders = { "api-key": subscriptionKey };
const mode = { authentication: "subscription" };

/** 購読で作成した通話用の v3 チケットを模した合成値です。 */
function subscriptionTicket(extra: Record<string, unknown> = {}): string {
  const subscriptionId = randomUUID();
  const payload = { v: 3, subscriptionId, callerId: `subscription:${subscriptionId}`, callId,
    exp: Math.floor(Date.now() / 1000) + 580, ...extra };
  return `${Buffer.from(JSON.stringify(payload)).toString("base64url")}.synthetic-signature`;
}

/** SQL ストアを置き換え、同一セッション・キーの検証と停止の重複抑止を再現します。 */
function subscriptionFixture() {
  const ownership = subscriptionTicket();
  let state: unknown, confirmed = false;
  const calls = { bearer: 0, create: 0, observer: 0, hangup: 0, automatic: 0, retry: 0 };
  const context = dependencies({
    readSession: async () => subscriptionSession,
    resolveBearer: async () => { calls.bearer++; throw new Error("Unexpected Bearer"); },
    subscriptionOperations: {
      sealOperation: async (session, value, kind, data, expiresAt) => {
        assert.deepEqual(session, subscriptionSession);
        assert.equal(value, subscriptionKey);
        assert.equal(kind, "realtime");
        assert.ok(!JSON.stringify(data).includes(subscriptionKey));
        assert.ok(expiresAt > Date.now() && expiresAt <= Date.now() + 590_000);
        state = data;
        return subscriptionHandle;
      },
      openOperation: async (session, value, kind, handle) => {
        assert.deepEqual(session, subscriptionSession);
        assert.equal(value, subscriptionKey);
        assert.equal(kind, "realtime");
        assert.equal(handle, subscriptionHandle);
        return state;
      },
      stopRealtimeCall: async (session, value, handle, send, options) => {
        assert.deepEqual(session, subscriptionSession);
        assert.equal(value, subscriptionKey);
        assert.equal(handle, subscriptionHandle);
        if (options?.cleanup) calls.automatic++; else calls.retry++;
        confirmed ||= await send();
        return confirmed;
      },
    },
    fetch: async (url, init) => {
      const headers = new Headers(init?.headers);
      assert.equal(headers.get("api-key"), subscriptionKey);
      assert.equal(headers.has("authorization"), false);
      assert.equal(init?.redirect, "error");
      assert.ok(!String(url).includes(subscriptionKey));
      if (String(url).endsWith("/hangup")) {
        assert.equal(String(url), gatewayOrigin + `/models/openai-realtime/v1/calls/${callId}/hangup`);
        assert.equal(headers.get("X-Core-Call-Ticket"), ownership);
        assert.equal(init?.body, "{}");
        assert.equal(init?.signal?.aborted, false);
        calls.hangup++;
        return new Response(null, { status: 204 });
      }
      assert.equal(String(url), gatewayOrigin + realtime.path);
      assert.equal(headers.has("X-Core-Call-Ticket"), false);
      assert.deepEqual(JSON.parse(String(init?.body)), { sdp });
      calls.create++;
      return new Response(sdp, { status: 201, headers: {
        "Content-Type": "application/sdp", "X-Core-Call-Id": callId, "X-Core-Call-Ticket": ownership,
      } });
    },
    connectWebSocket: async (url, headers) => {
      assert.equal(url, gatewayOrigin.replace("https:", "wss:") + realtime.observer!.path + "?call_id=" + callId);
      assert.deepEqual(headers, { ...keyHeaders, "X-Core-Call-Ticket": ownership });
      calls.observer++;
      return socket([]);
    },
  });
  return { context, calls, ownership };
}

/** 購読による停止はキーを HTTP ヘッダーにだけ載せます。 */
function subscriptionStop(body: Record<string, unknown> = {}, headers: Record<string, string> = keyHeaders): Request {
  return new Request(`${portalOrigin}/api/models/realtime/stop`, { method: "POST", headers: {
    origin: portalOrigin, "Content-Type": "application/json", ...headers,
  }, body: JSON.stringify({ handle: `rs.${subscriptionHandle}`, ...mode, ...body }) });
}

test("購読キーで v3 通話を作成・観測・停止し、再確認で確認済みの停止を再送しない", async () => {
  const { context, calls, ownership } = subscriptionFixture();
  const output = await events(await handleRealtimeWebRtc(request(realtime, mode, keyHeaders), context));
  assert.ok(output.some((event) => event.type === "answer" && event.handle === `rs.${subscriptionHandle}`));
  assert.ok(output.some((event) => event.type === "complete" && event.stopStatus === "confirmed"));
  for (const secret of [subscriptionKey, ownership, callId, subscriptionSession.sessionId]) assert.ok(!JSON.stringify(output).includes(secret));
  const response = await handleRealtimeStop(subscriptionStop(), context);
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { stopStatus: "confirmed" });
  assert.deepEqual(calls, { bearer: 0, create: 1, observer: 1, hangup: 1, automatic: 1, retry: 1 });
});

test("停止未確認時も同じセッションと購読キーに限り再試行でき、方式の取り違えでは上流へ進まない", async () => {
  const { context, calls } = subscriptionFixture();
  const send = context.fetch!;
  context.fetch = async (url, init) => String(url).endsWith("/hangup") ? new Response(null, { status: 503 }) : send(url, init);
  const output = await events(await handleRealtimeWebRtc(request(realtime, mode, keyHeaders), context));
  assert.ok(output.some((event) => event.type === "complete" && event.stopStatus === "unconfirmed" && event.handle === `rs.${subscriptionHandle}`));
  context.fetch = send;
  for (const invalid of [
    subscriptionStop({}, {}), subscriptionStop({}, { "api-key": randomUUID() }),
    subscriptionStop({}, { ...keyHeaders, Authorization: "Bearer synthetic" }),
    subscriptionStop({ authentication: "bearer" }, {}), subscriptionStop({ authentication: undefined }, {}),
    subscriptionStop({ handle: `r2.${subscriptionHandle}` }), subscriptionStop({ handle: "rs." + "x".repeat(43) }),
    subscriptionStop({ subscriptionKey }),
  ]) assert.equal((await handleRealtimeStop(invalid, context)).status, 400);
  assert.equal((await handleRealtimeStop(subscriptionStop(), { ...context, readSession: async () => null })).status, 401);
  assert.equal((await handleRealtimeStop(subscriptionStop(), { ...context, readSession: async () => ({ ...subscriptionSession, sessionId: "other" }) })).status, 400);
  assert.equal(calls.hangup, 0);
  assert.equal((await handleRealtimeStop(subscriptionStop(), context)).status, 200);
  assert.equal(calls.hangup, 1);
  assert.equal(calls.bearer, 0);
});

test("購読キーがない・混在・ログアウトの開始を拒否し、Bearer で代行しない", async () => {
  const { context, calls } = subscriptionFixture();
  for (const invalid of [request(realtime, mode), request(realtime, {}, keyHeaders),
    request(realtime, mode, { ...keyHeaders, authorization: "Bearer synthetic" }),
    request(realtime, { ...mode, subscriptionKey }, keyHeaders)]) {
    assert.equal((await handleRealtimeWebRtc(invalid, context)).status, 400);
  }
  assert.equal((await handleRealtimeWebRtc(request(realtime, mode, keyHeaders), { ...context, readSession: async () => null })).status, 401);
  assert.equal(calls.bearer + calls.create + calls.observer + calls.hangup, 0);
});

test("購読の所有チケットは v3 と購読の整合性を要し、v4 や期限切れの通話を操作しない", async () => {
  for (const invalid of [ticket(), subscriptionTicket({ callerId: "subscription:other" }),
    subscriptionTicket({ subscriptionId: "", callerId: "subscription:" }), subscriptionTicket({ exp: 1 })]) {
    const { context, calls } = subscriptionFixture();
    const send = context.fetch!;
    context.fetch = async (url, init) => {
      const response = await send(url, init);
      response.headers.set("X-Core-Call-Ticket", invalid);
      return response;
    };
    const output = await events(await handleRealtimeWebRtc(request(realtime, mode, keyHeaders), context));
    assert.equal(calls.create, 1);
    assert.equal(calls.bearer + calls.observer + calls.automatic, 0);
    assert.ok(!output.some((event) => event.type === "answer"));
    assert.ok(!JSON.stringify(output).includes(invalid));
  }
});

test("購読で作成した通話は参照の保存失敗時にも回収し、チケットをブラウザーに返さない", async () => {
  const { context, calls, ownership } = subscriptionFixture();
  context.subscriptionOperations!.sealOperation = async () => { throw new Error(subscriptionKey); };
  const output = await events(await handleRealtimeWebRtc(request(realtime, mode, keyHeaders), context));
  assert.equal(calls.hangup, 1);
  assert.equal(calls.observer + calls.bearer, 0);
  assert.ok(output.some((event) => event.type === "error"));
  assert.ok(!JSON.stringify(output).includes(ownership));
  assert.ok(!JSON.stringify(output).includes(subscriptionKey));
});

test("Live の HTTP と Voice Live の WSS も購読キーだけで SDP を交換する", async () => {
  const { context, calls } = subscriptionFixture();
  context.fetch = async (url, init) => {
    assert.equal(String(url), gatewayOrigin + live.path);
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("api-key"), subscriptionKey);
    assert.equal(headers.has("authorization"), false);
    assert.ok(!String(init?.body).includes(subscriptionKey));
    return Response.json({ sessionId: "synthetic", sdp });
  };
  context.connectWebSocket = async (url, headers) => {
    assert.equal(url, gatewayOrigin.replace("https:", "wss:") + voice.path);
    assert.deepEqual(headers, keyHeaders);
    return socket([{ type: "rtc.call.sdp.created", sdp_answer: sdp }]);
  };
  for (const model of [live, voice]) {
    const output = await events(await handleRealtimeWebRtc(request(model, mode, keyHeaders), context));
    assert.ok(output.some((event) => event.type === "answer" && event.sdp === sdp));
    assert.ok(!JSON.stringify(output).includes(subscriptionKey));
  }
  assert.equal(calls.bearer + calls.automatic, 0);
});
