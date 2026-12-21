import { checkSubscriptionTrial } from "./helpers/subscription-trial.ts";
import assert from "node:assert/strict";
import { test } from "node:test";
import { chatModel, compatibleModel, responsesModel, textGenerationModels } from "./helpers/model-fixtures.ts";
import { getModelGatewayEnvironment, handleTextGeneration } from "../lib/model-gateway.ts";
import type { ModelGenerationDependencies } from "../lib/model-gateway.ts";
import { textGenerationInputSchema } from "../lib/model-request.ts";
import { readModelResponse } from "../lib/model-response.ts";
import { ApiAuthenticationError } from "../lib/api-auth/settings.ts";
import { SAMPLE_TEXT_PROMPT, getTextGenerationHeaders } from "../lib/model-integration.ts";
import { trialBearer, unicodeEscaped } from "./helpers/trial-bearer.ts";

const portalOrigin = "https://portal.example.invalid";
const gatewayOrigin = "https://gateway.example.invalid";
const secret = "test-only-access-token";
const actor = { tenantId: "22222222-2222-4222-8222-222222222222", objectId: "33333333-3333-4333-8333-333333333333" };
const defaultInput = { message: SAMPLE_TEXT_PROMPT, modelId: chatModel.id, maxOutputTokens: 128, stream: false };

test("32KiBを超える文章も公開モデルの技術上限内なら変更せず転送する", async () => {
  const message = "a".repeat(100_000); let calls = 0;
  const response = await handleTextGeneration(request({ ...defaultInput, message }), dependencies({
    readModels: () => [{ ...chatModel, maxRequestBytes: 524_288_000 }],
    fetch: async (_url, init) => {
      calls++; assert.equal(JSON.parse(String(init?.body)).messages[0].content, message);
      return Response.json({ model: chatModel.id, choices: [{ message: { content: "Complete" } }] });
    },
  }));
  assert.equal(response.status, 200); assert.equal(calls, 1);
});

/** 同一オリジンのブラウザーから送られる生成リクエストを用意します。 */
function request(input: unknown = defaultInput, headers: Record<string, string> = {}): Request {
  return new Request(`${portalOrigin}/api/models/generate`, {
    method: "POST", headers: { Origin: portalOrigin, "Content-Type": "application/json", ...headers },
    body: JSON.stringify(input && typeof input === "object" ? { authentication: "bearer", ...input } : input),
  });
}

/** 秘密を含まない固定応答で通信だけを置き換えます。 */
function dependencies(overrides: Partial<ModelGenerationDependencies> = {}): ModelGenerationDependencies {
  return {
    readSession: async () => actor, readPortalOrigin: () => portalOrigin,
    readGatewayEnvironment: async () => ({ origin: gatewayOrigin }),
    resolveBearer: async () => trialBearer(secret, actor),
    readModels: () => textGenerationModels,
    fetch: async () => Response.json({
      model: chatModel.id, choices: [{ message: { content: "OK" }, finish_reason: "stop" }],
      usage: { prompt_tokens: 10, completion_tokens: 4, total_tokens: 14 },
    }, { headers: { "apim-request-id": "11111111-1111-4111-8111-111111111111" } }),
    ...overrides,
  };
}

test("生成入力は文章を受け付け、任意の接続先・秘密・未知の設定は拒否する", () => {
  assert.ok(textGenerationInputSchema.safeParse(defaultInput).success);
  for (const operationId of ["responses-create", "chat-completions"]) {
    assert.ok(textGenerationInputSchema.safeParse({ ...defaultInput, operationId }).success);
  }
  for (const operationId of [null, "", "https://other.invalid", "../responses", "unknown-operation"]) {
    assert.equal(textGenerationInputSchema.safeParse({ ...defaultInput, operationId }).success, false);
  }
  for (const extra of [{ url: "https://other.invalid" }, { apiKey: "not-allowed" }, { temperature: 1 }, { prompt: "other message" }, { systemPrompt: "other instructions" }]) {
    assert.equal(textGenerationInputSchema.safeParse({ ...defaultInput, ...extra }).success, false);
  }
  for (const maxOutputTokens of [0, Number.MAX_SAFE_INTEGER + 1, 1.5, "128"]) assert.equal(textGenerationInputSchema.safeParse({ ...defaultInput, maxOutputTokens }).success, false);
  for (const stream of [undefined, "true", 1, null]) assert.equal(textGenerationInputSchema.safeParse({ ...defaultInput, stream }).success, false);
});

test("同じ実モデル名でも明示したAPI形式・トークン項目を一貫して使う", async () => {
  const responseVariant = { ...responsesModel, id: chatModel.id };
  for (const model of [chatModel, responseVariant]) {
    let requests = 0, resolutions = 0;
    const result = await handleTextGeneration(request({ ...defaultInput, operationId: model.operationId }), dependencies({
      readModels: () => [responseVariant, chatModel],
      resolveBearer: async () => {
        resolutions++; return trialBearer(secret, actor);
      },
      fetch: async (url, options) => {
        requests++;
        assert.equal(String(url), `${gatewayOrigin}${model.path}`);
        const body = JSON.parse(String(options?.body));
        assert.equal(body.model, chatModel.id);
        assert.equal(body[model.outputTokenParameter], defaultInput.maxOutputTokens);
        assert.equal("operationId" in body, false);
        assert.equal("apiKeyId" in body, false);
        if (model.operationId === "responses-create") {
          assert.equal(body.input, SAMPLE_TEXT_PROMPT); assert.equal(body.store, false); assert.equal("messages" in body, false);
          return Response.json({ model: model.id, status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "Responses" }] }] });
        }
        assert.deepEqual(body.messages, [{ role: "user", content: SAMPLE_TEXT_PROMPT }]); assert.equal("input" in body, false);
        return Response.json({ model: model.id, choices: [{ message: { content: "Chat" } }] });
      },
    }));
    assert.equal(result.status, 200); assert.equal(requests, 1); assert.equal(resolutions, 1);
    assert.equal((await result.json()).text, model.operationId === "responses-create" ? "Responses" : "Chat");
  }
});

test("形式省略時はカタログ順序に依存せずOpenAI Responsesを優先し、未対応ならChatを使う", async () => {
  const responseVariant = { ...responsesModel, id: chatModel.id };
  for (const models of [[chatModel, responseVariant], [responseVariant, chatModel]]) {
    let requests = 0;
    const result = await handleTextGeneration(request(), dependencies({ readModels: () => models, fetch: async (url) => {
      requests++; assert.equal(String(url), `${gatewayOrigin}${responseVariant.path}`);
      return Response.json({ model: chatModel.id, status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "Responses" }] }] });
    } }));
    assert.equal(result.status, 200); assert.equal(requests, 1); assert.equal((await result.json()).text, "Responses");
  }
  const chatOnly = await handleTextGeneration(request(), dependencies({ readModels: () => [chatModel], fetch: async (url) => {
    assert.equal(String(url), `${gatewayOrigin}${chatModel.path}`);
    return Response.json({ model: chatModel.id, choices: [{ message: { content: "Chat" } }] });
  } }));
  assert.equal(chatOnly.status, 200);
});

test("未対応のモデルとAPI形式の組合せや重複した定義は認可・上流通信の前に拒否する", async () => {
  let requests = 0, resolutions = 0;
  const denied = dependencies({
    resolveBearer: async () => { resolutions++; return trialBearer(secret, actor); },
    fetch: async () => { requests++; throw new Error("must not fetch"); },
  });
  for (const input of [
    { ...defaultInput, operationId: "responses-create" },
    { ...defaultInput, modelId: responsesModel.id, operationId: "chat-completions" },
    { ...defaultInput, modelId: compatibleModel.id, operationId: "responses-create" },
  ]) {
    const result = await handleTextGeneration(request(input), denied);
    assert.equal(result.status, 400); assert.deepEqual(await result.json(), { error: { code: "ModelUnavailable" } });
  }
  const duplicated = await handleTextGeneration(request({ ...defaultInput, operationId: "chat-completions" }), {
    ...denied, readModels: () => [chatModel, { ...chatModel }],
  });
  assert.equal(duplicated.status, 400); assert.equal(requests, 0); assert.equal(resolutions, 0);
});

test("同一オリジンと有効なセッションがない場合は生成を開始しない", async () => {
  let calls = 0;
  const denied = dependencies({ fetch: async () => { calls++; throw new Error("should not call"); } });
  const rejectedHeaders: Record<string, string>[] = [{ Origin: "https://other.invalid" }, { "sec-fetch-site": "cross-site" }];
  for (const headers of rejectedHeaders) {
    const result = await handleTextGeneration(request(defaultInput, headers), denied);
    assert.equal(result.status, 403);
  }
  const missingOrigin = request();
  missingOrigin.headers.delete("Origin");
  assert.equal((await handleTextGeneration(missingOrigin, denied)).status, 403);
  assert.equal((await handleTextGeneration(request(), { ...denied, readSession: async () => null })).status, 401);
  assert.equal((await handleTextGeneration(request(), { ...denied, readSession: async () => { throw new Error("private database details"); } })).status, 503);
  assert.equal(calls, 0);
});

test("入力した文章を変更せず送信し、動的モデルでは最大出力フィールドを省略する", async () => {
  const message = "入力の\"引用\"と改行\n日本語、'''、${example}、JSONをそのまま扱う。";
  const response = await handleTextGeneration(request({ ...defaultInput, message }), dependencies({ fetch: async (_url, options) => {
    assert.deepEqual(JSON.parse(String(options?.body)).messages, [{ role: "user", content: message }]);
    return Response.json({ model: chatModel.id, choices: [{ message: { content: "応答" }, finish_reason: "stop" }] });
  } }));
  assert.equal(response.status, 200);
  const dynamic = { ...chatModel, maxOutputTokens: null };
  const auto = await handleTextGeneration(request({ ...defaultInput, message, maxOutputTokens: undefined }), dependencies({ readModels: () => [dynamic], fetch: async (_url, options) => {
    const body = JSON.parse(String(options?.body)); assert.equal("max_completion_tokens" in body, false);
    return Response.json({ model: dynamic.id, choices: [{ message: { content: "応答" } }] });
  } }));
  assert.equal(auto.status, 200);
  assert.equal((await handleTextGeneration(request({ ...defaultInput, message: " " }), dependencies())).status, 400);
});

test("APIのモデル・出力上限と入力バイト数を送信前に検証する", async () => {
  let calls = 0;
  const context = dependencies({ fetch: async () => { calls++; throw new Error("should not call"); } });
  assert.equal((await handleTextGeneration(request({ ...defaultInput, modelId: "unknown-model" }), context)).status, 400);
  assert.equal((await handleTextGeneration(request({ ...defaultInput, maxOutputTokens: 513 }), context)).status, 400);
  assert.equal((await handleTextGeneration(request(defaultInput, { "Content-Type": "text/plain" }), context)).status, 415);
  assert.equal((await handleTextGeneration(request(defaultInput, { "Content-Length": "524288001" }), context)).status, 413);
  assert.equal((await handleTextGeneration(request({ ...defaultInput, prompt: "あ".repeat(12000) }), context)).status, 400);
  assert.equal(calls, 0);
});

test("Chat Completionsは定義のパス・出力パラメーターでAPIMを一回だけ呼ぶ", async () => {
  let calls = 0;
  const context = dependencies({ fetch: async (url, options) => {
    calls++;
    assert.equal(String(url), `${gatewayOrigin}/models/openai/v1/chat/completions`);
    assert.equal(options?.redirect, "error");
    assert.equal(options?.cache, "no-store");
    const headers = new Headers(options?.headers);
    assert.deepEqual(Object.fromEntries(headers), Object.fromEntries(new Headers({ ...getTextGenerationHeaders(false), Authorization: `Bearer ${secret}` })));
    assert.equal(headers.get("Authorization"), `Bearer ${secret}`);
    assert.equal(headers.get("Accept"), "application/json");
    assert.equal(headers.get("cookie"), null);
    assert.deepEqual(JSON.parse(String(options?.body)), {
      model: compatibleModel.id, messages: [{ role: "user", content: SAMPLE_TEXT_PROMPT }],
      max_tokens: 128, stream: false,
    });
    return dependencies().fetch!(url, options);
  } });
  const result = await handleTextGeneration(request({ ...defaultInput, modelId: compatibleModel.id }), context);
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("cache-control"), "no-store");
  const data = await result.json();
  assert.equal(data.text, "OK");
  assert.deepEqual(data.usage, { inputTokens: 10, outputTokens: 4, totalTokens: 14 });
  assert.equal(data.requestId, "11111111-1111-4111-8111-111111111111");
  assert.equal(typeof data.durationMs, "number");
  assert.equal(data.rawResponse.choices[0].message.content, "OK");
  assert.equal(JSON.stringify(data).includes(secret), false);
  assert.equal(calls, 1);
});

test("Responses専用モデルは状態を保存しない単発要求に変換する", async () => {
  const result = await handleTextGeneration(request({ ...defaultInput, modelId: responsesModel.id, maxOutputTokens: 8192 }), dependencies({
    fetch: async (url, options) => {
      assert.equal(String(url), `${gatewayOrigin}/models/openai/v1/responses`);
      assert.deepEqual(JSON.parse(String(options?.body)), {
        model: responsesModel.id, input: SAMPLE_TEXT_PROMPT, max_output_tokens: 8192, stream: false, store: false,
      });
      return Response.json({
        model: responsesModel.id, status: "completed", error: null,
        output: [{ type: "reasoning", summary: [] }, { type: "message", content: [{ type: "output_text", text: "OK" }] }],
        usage: { input_tokens: 5, output_tokens: 3, total_tokens: 8 },
      });
    },
  }));
  assert.equal(result.status, 200);
  const data = await result.json();
  assert.equal(data.text, "OK");
  assert.equal(data.finishReason, "completed");
  assert.deepEqual(data.usage, { inputTokens: 5, outputTokens: 3, totalTokens: 8 });
  assert.equal(data.rawResponse.status, "completed");
  assert.equal(data.rawResponse.error, null);
});

test("上流の拒否・本文・リダイレクトを公開せず、429の再試行秒数だけを返す", async () => {
  for (const status of [302, 400, 401, 403, 500]) {
    const result = await handleTextGeneration(request(), dependencies({
      fetch: async () => new Response(`secret=${secret}`, { status, headers: { Location: "https://unexpected.invalid", "apim-request-id": "request_123" } }),
    }));
    assert.equal(result.status, 502);
    assert.equal((await result.text()).includes(secret), false);
  }
  const rateLimited = await handleTextGeneration(request(), dependencies({
    fetch: async () => new Response("not forwarded", { status: 429, headers: { "Retry-After": "60" } }),
  }));
  assert.equal(rateLimited.status, 429);
  assert.deepEqual(await rateLimited.json(), { error: { code: "RateLimitExceeded" }, retryAfterSeconds: 60 });
  const invalid = await handleTextGeneration(request(), dependencies({ fetch: async () => Response.json({ secret }) }));
  assert.equal(invalid.status, 502);
  assert.deepEqual(await invalid.json(), { error: { code: "GenerationFailed" } });
});

test("Responsesの未完了処理や失敗を通常の生成成功として返さない", async () => {
  for (const status of ["queued", "in_progress", "failed", "cancelled"]) {
    const result = await handleTextGeneration(request({ ...defaultInput, modelId: responsesModel.id }), dependencies({
      fetch: async () => Response.json({ model: responsesModel.id, status, output: [], error: null }),
    }));
    assert.equal(result.status, 502);
    assert.deepEqual(await result.json(), { error: { code: "GenerationFailed" } });
  }
  const partial = await handleTextGeneration(request({ ...defaultInput, modelId: responsesModel.id }), dependencies({
    fetch: async () => Response.json({ model: responsesModel.id, status: "incomplete", output: [], error: null, incomplete_details: { reason: "max_output_tokens" } }),
  }));
  assert.equal(partial.status, 200);
  assert.equal((await partial.json()).rawResponse.incomplete_details.reason, "max_output_tokens");
});

test("ChatとResponsesの正常JSONへ反射されたBearerトークンを復号後にも拒否する", async () => {
  for (const model of [chatModel, responsesModel]) {
    const value = model.operationId === "responses-create"
      ? { model: model.id, status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "synthetic result" }] }] }
      : { model: model.id, choices: [{ message: { content: "synthetic result" }, finish_reason: "stop" }] };
    for (const escaped of [false, true]) {
      let raw = JSON.stringify({ ...value, metadata: { reflected: secret } });
      if (escaped) raw = raw.replace(secret, [...secret].map((character) => `\\u${character.charCodeAt(0).toString(16).padStart(4, "0")}`).join(""));
      assert.equal(raw.includes(secret), !escaped);
      let calls = 0;
      const response = await handleTextGeneration(request({ ...defaultInput, modelId: model.id, operationId: model.operationId }), dependencies({ readModels: () => [model], fetch: async () => { calls++; return new Response(raw, { headers: { "content-type": "application/json" } }); } }));
      assert.equal(response.status, 502);
      assert.deepEqual(await response.json(), { error: { code: "GenerationFailed" } });
      assert.equal(calls, 1);
    }
  }
});

test("両JSON方式でUnicodeエスケープしたBearerの値・プロパティ名への反射も拒否する", async () => {
  const credential = "synthetic-text-bearer-token";
  for (const model of [chatModel, responsesModel]) {
    const value = model.operationId === "responses-create" ? { model: model.id, status: "completed", output: [{ type: "message", content: [{ type: "output_text", text: "synthetic result" }] }] } : { model: model.id, choices: [{ message: { content: "synthetic result" }, finish_reason: "stop" }] };
    for (const reflected of [{ metadata: { reflected: credential } }, { [credential]: "marker" }]) {
      const raw = JSON.stringify({ ...value, ...reflected }).replaceAll(credential, unicodeEscaped(credential)); assert.equal(raw.includes(credential), false);
      const response = await handleTextGeneration(request({ ...defaultInput, modelId: model.id, operationId: model.operationId }), dependencies({ readModels: () => [model], resolveBearer: async () => trialBearer(credential, actor), fetch: async () => new Response(raw, { headers: { "content-type": "application/json" } }) }));
      assert.equal(response.status, 502); assert.deepEqual(await response.json(), { error: { code: "GenerationFailed" } });
    }
  }
});

test("上流応答のサイズと処理時間を制限し、再試行しない", async () => {
  const huge = await handleTextGeneration(request(), dependencies({ fetch: async () => new Response("invalid json", { headers: { "Content-Type": "application/json" } }) }));
  assert.equal(huge.status, 502);
  let calls = 0;
  const timeout = await handleTextGeneration(request(), dependencies({
    timeoutMs: 10,
    fetch: async (_url, options) => {
      calls++;
      return new Promise((_resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("fallback timer")), 200);
        options?.signal?.addEventListener("abort", () => { clearTimeout(timer); reject(new Error("aborted")); }, { once: true });
      });
    },
  }));
  assert.equal(timeout.status, 504);
  assert.equal(calls, 1);
});

test("モデル最大出力を指定した大きな正常JSONをBFFとブラウザー読取の両方が保持する", async () => {
  const model = { ...chatModel, maxOutputTokens: 500_000 };
  const text = "あ".repeat(400_000); // UTF-8で1MiBを超える正常な応答です。
  let calls = 0;
  const response = await handleTextGeneration(request({ ...defaultInput, maxOutputTokens: 500_000 }), dependencies({ readModels: () => [model], fetch: async (_url, options) => {
    calls++; assert.equal(JSON.parse(String(options?.body)).max_completion_tokens, 500_000);
    return Response.json({ model: model.id, choices: [{ message: { content: text }, finish_reason: "stop" }] });
  } }));
  assert.equal(response.status, 200);
  const result = await readModelResponse(response, model);
  assert.equal(result.text, text); assert.equal(calls, 1);
  assert.equal((result.rawResponse.choices as { message: { content: string } }[])[0].message.content, text);
});

test("接続先はHTTPSオリジンに限定し、組み込みキーやキーファイルを読み込まない", async () => {
  assert.deepEqual(await getModelGatewayEnvironment({ PORTAL_GATEWAY_URL: gatewayOrigin }), { origin: gatewayOrigin });
  assert.deepEqual(await getModelGatewayEnvironment({ PORTAL_GATEWAY_URL: gatewayOrigin, PORTAL_GATEWAY_SUBSCRIPTION_KEY: secret,
    PORTAL_GATEWAY_SUBSCRIPTION_KEY_FILE: "missing-private-file" }), { origin: gatewayOrigin });
  for (const url of ["http://gateway.invalid", `${gatewayOrigin}/path`, `${gatewayOrigin}?api-key=secret`, "https://user:secret@gateway.invalid"])
    await assert.rejects(getModelGatewayEnvironment({ PORTAL_GATEWAY_URL: url }));
  await assert.rejects(getModelGatewayEnvironment({ PORTAL_GATEWAY_SUBSCRIPTION_KEY: secret }));
});

test("本人のBearerを上流ヘッダーだけで使用する", async () => {
  let resolutions = 0;
  const result = await handleTextGeneration(request(), dependencies({
    resolveBearer: async () => {
      resolutions++;
      return trialBearer(secret, actor);
    },
    fetch: async (url, options) => {
      const headers = new Headers(options?.headers);
      assert.equal(headers.get("Authorization"), `Bearer ${secret}`);
      assert.equal(headers.get("api-key"), null);
      const body = JSON.parse(String(options?.body));
      assert.equal(Object.hasOwn(body, "authentication"), false);
      assert.equal(String(options?.body).includes(secret), false);
      return dependencies().fetch!(url, options);
    },
  }));
  assert.equal(result.status, 200);
  assert.equal(resolutions, 1);
  assert.equal((await result.text()).includes(secret), false);
});

test("不正な認証方式・別ユーザーの認可・認証障害で上流を呼ばない", async () => {
  let resolutions = 0;
  let calls = 0;
  const context = dependencies({
    resolveBearer: async () => { resolutions++; return trialBearer(secret, actor); },
    fetch: async () => { calls++; throw new Error("should not call"); },
  });
  for (const authentication of [undefined, "", "key", "Bearer"]) {
    assert.equal((await handleTextGeneration(request({ ...defaultInput, authentication }), context)).status, 400);
  }
  assert.equal((await handleTextGeneration(request({ ...defaultInput, apiKeyId: "synthetic-key" }), context)).status, 400);
  assert.equal(resolutions, 0);
  const unbound = await handleTextGeneration(request(), { ...context, resolveBearer: async () => trialBearer(secret) });
  assert.equal(unbound.status, 401);
  for (const [code, status] of [["ApiAuthenticationRequired", 401], ["ApiAuthenticationBusy", 409], ["ApiAuthenticationUnavailable", 503]] as const) {
    const result = await handleTextGeneration(request(), { ...context,
      resolveBearer: async () => { throw new ApiAuthenticationError(code, status); },
    });
    assert.equal(result.status, status);
    assert.deepEqual(await result.json(), { error: { code } });
  }
  assert.equal(calls, 0);
});

test("出力上限で完成できなかった既知の400応答を通信失敗と区別する", async () => {
  for (const stream of [false, true]) {
    let calls = 0;
    const result = await handleTextGeneration(request({ ...defaultInput, maxOutputTokens: 1, stream }), dependencies({
      readModels: () => [chatModel],
      fetch: async (_url, options) => {
        calls++;
        assert.equal(JSON.parse(String(options?.body)).max_completion_tokens, 1);
        return Response.json({ error: {
          message: "Could not finish the message because max_tokens or model output limit was reached. Please try again with higher max_tokens.",
          type: "invalid_request_error", code: null, param: null,
        } }, { status: 400, headers: { "apim-request-id": "11111111-1111-4111-8111-111111111111" } });
      },
    }));
    assert.equal(calls, 1);
    assert.equal(result.status, 400);
    assert.equal(result.headers.get("cache-control"), "no-store");
    assert.deepEqual(await result.clone().json(), { error: { code: "OutputLimitReached" }, requestId: "11111111-1111-4111-8111-111111111111" });
    await assert.rejects(readModelResponse(result, chatModel), (error: unknown) => error instanceof Error && error.message === "OutputLimitReached");
  }
});

test("出力上限に似た任意の上流エラーや資格情報を公開応答へ転記しない", async () => {
  const message = "Could not finish the message because max_tokens or model output limit was reached. Please try again with higher max_tokens.";
  for (const error of [
    { message: "Private provider error mentioning model output limit", type: "invalid_request_error" },
    { message, type: "server_error" },
    { message, type: "invalid_request_error", details: secret },
  ]) {
    const result = await handleTextGeneration(request(), dependencies({ fetch: async () => Response.json({ error }, { status: 400 }) }));
    assert.equal(result.status, 502);
    assert.deepEqual(await result.json(), { error: { code: "GenerationFailed" } });
  }
});

test("不正・過大・JSON以外の400本文は制限して読み、固定の失敗だけを返す", async () => {
  for (const [body, mediaType] of [["{", "application/json"], ["x".repeat(8_193), "application/json"], ["private upstream HTML", "text/html"]]) {
    let cancelled = 0;
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(body));
        if (body === "{") controller.close();
      },
      cancel() { cancelled++; },
    });
    const result = await handleTextGeneration(request(), dependencies({ fetch: async () => new Response(stream, { status: 400, headers: { "content-type": mediaType } }) }));
    assert.equal(result.status, 502);
    assert.deepEqual(await result.json(), { error: { code: "GenerationFailed" } });
    assert.equal(cancelled, body === "{" ? 0 : 1);
  }
});

test("文章生成を手入力の購読キーで実行し、Bearerを取得しない", async () => {
  const context = dependencies();
  await checkSubscriptionTrial(request().url, defaultInput, actor, context.fetch!,
    (incoming, options) => handleTextGeneration(incoming, { ...context, ...options }));
});
