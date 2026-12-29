import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import test from "node:test";
import { buildEmbeddingRequest, defaultEmbeddingInput } from "../lib/embedding-integration.ts";
import { parseEmbeddingResult } from "../lib/embedding-response.ts";
import { getDecisionModels, getEmbeddingModels, getImageGenerationModels, getModelCatalog, getRealtimeModels, getRerankModels, getSpeechModels } from "../lib/model-catalog.ts";
import { buildTextGenerationRequest } from "../lib/model-integration.ts";
import { embeddingDimensionsFor, textOutputTokenParameter } from "../lib/model-request-options.ts";
import { buildRerankRequest, defaultRerankInput } from "../lib/rerank-integration.ts";
import { resolveTextModelVariant, resolveTextPanelInput } from "../lib/text-model-choices.ts";
import { loadDeployedCatalog, textAvailability } from "./helpers/deployed-model-catalog.ts";

const definitionDirectory = new URL("../../api-gateway/apis/", import.meta.url);
const capabilities: {
  entries: { modelId: string; apiIds: string[]; operationIds: string[]; maxOutputTokens: number | null }[];
  operationModels: Record<string, Record<string, string[]>>;
} = JSON.parse(readFileSync(new URL("../../foundry/model-capabilities.json", definitionDirectory), "utf8"));

/** テストも正本を独立に読み、追加・削除したAPIがカタログから取り残されないことを確認します。 */
function sourceDefinitions() {
  return readdirSync(definitionDirectory).filter((file) => file.endsWith(".json"))
    .map((file) => JSON.parse(readFileSync(new URL(file, definitionDirectory), "utf8")));
}

test("全Model APIの操作を重複なく7タブに含め、Tool APIは混在しない", () => {
  const catalog = getModelCatalog();
  assert.deepEqual(catalog.map((category) => category.id),
    ["text", "embeddings", "image", "speech", "realtime", "rerank", "decision"]);
  assert.ok(catalog.every((category) => category.operations.length > 0));
  const actual = catalog.flatMap((category) => category.operations.map((operation) => `${operation.apiId}/${operation.operationId}`));
  const expected = sourceDefinitions().filter((definition) => definition.path.startsWith("models/"))
    .flatMap((definition) => definition.operations.map((operation: { name: string }) => `${definition.name}/${operation.name}`));
  assert.deepEqual([...actual].sort(), expected.sort());
  assert.equal(new Set(actual).size, actual.length);
});

test("音声ファイル処理とリアルタイム処理を分離し、Cohereの埋め込みとリランクを別タブへ分類する", () => {
  const catalog = getModelCatalog();
  assert.deepEqual(catalog.find((category) => category.id === "speech")?.apiIds,
    ["azure-speech-v1", "openai-audio-v1"]);
  assert.deepEqual(catalog.find((category) => category.id === "rerank")?.operations.map((operation) => operation.operationId), ["rerank"]);
  assert.ok(catalog.find((category) => category.id === "embeddings")?.operations.some((operation) => operation.operationId === "cohere-embeddings"));
  assert.ok(catalog.find((category) => category.id === "realtime")?.operations.flatMap((operation) => operation.models).includes("gpt-live-transcribe"));
  assert.ok(catalog.flatMap((category) => category.operations).every((operation) =>
    operation.models.every((model) => !model.startsWith("__"))));
  assert.ok(!JSON.stringify(catalog).includes("backendAudience"));
});

test("配備情報が未設定ならChatの能力表を維持し、Responsesの候補を推測しない", async () => {
  const definition = sourceDefinitions().find((item) => item.name === "openai-inference-v1");
  const constraints = definition.authorization.operationConstraints;
  const expected = capabilities.entries
    .filter((entry) => entry.apiIds.includes(definition.name) && entry.operationIds.includes("chat-completions"))
    .map(({ modelId }) => `chat-completions/${modelId}`);
  const catalog = await loadDeployedCatalog();
  const models = catalog.getTextGenerationModels();
  assert.deepEqual(catalog.getModelCatalog().flatMap(({ operations }) => operations)
    .find(({ operationId }) => operationId === "responses-create")?.models, []);
  assert.deepEqual(models.map((model) => `${model.operationId}/${model.id}`), expected);
  assert.equal(new Set(models.map((model) => `${model.operationId}/${model.id}`)).size, models.length);
  for (const model of models) {
    const constraint = constraints[model.operationId];
    const capability = capabilities.entries.find((entry) => entry.modelId === model.id && entry.apiIds.includes(model.apiId) && entry.operationIds.includes(model.operationId));
    assert.ok(capability);
    assert.equal(model.maxOutputTokens, capability.maxOutputTokens);
    assert.equal(model.maxRequestBytes, constraint.maxRequestBytes);
    const request = buildTextGenerationRequest(model, { message: "Say OK", stream: false, maxOutputTokens: model.maxOutputTokens });
    const fields = ["max_tokens", "max_completion_tokens", "max_output_tokens"].filter((name) => Object.hasOwn(request, name));
    assert.deepEqual(fields, model.maxOutputTokens === null ? [] : [model.outputTokenParameter]);
  }
  for (const [id, operationId, parameter] of [
    ["gpt-6.1-sol", "chat-completions", "max_completion_tokens"],
    ["DeepSeek-V4-Flash", "chat-completions", "max_tokens"],
    ["DeepSeek-V4-Pro", "chat-completions", "max_tokens"],
    ["Mistral-Large-3", "chat-completions", "max_tokens"],
    ["grok-4.7", "chat-completions", "max_tokens"],
    ["model-router", "chat-completions", "max_completion_tokens"],
  ]) assert.equal(models.find((model) => model.id === id && model.operationId === operationId)?.outputTokenParameter, parameter);
  assert.equal(textOutputTokenParameter("responses-create", "DeepSeek-V4-Flash"), "max_output_tokens");
  assert.ok(models.every((model) => !Object.hasOwn(model, "profileId") && !Object.hasOwn(model, "settingId")));
});

test("同じ配備名のChatとResponsesを分けて選べ、Responsesの比較入力と実配備の上限を保持する", async () => {
  const models = (await loadDeployedCatalog(textAvailability)).getTextGenerationModels();
  for (const { name: id, maxOutputTokens } of textAvailability.responses) {
    assert.deepEqual(models.filter((model) => model.id === id).map((model) => model.operationId).sort(),
      ["chat-completions", "responses-create"]);
    const published = models.find((model) => model.id === id && model.operationId === "responses-create");
    assert.ok(published);
    assert.equal(published.maxOutputTokens, maxOutputTokens);
    for (const stream of [false, true]) {
      const shared = { message: "合成の比較入力を処理してください。", stream };
      const input = resolveTextPanelInput(models, {
        modelId: id, operationId: "responses-create", maxOutputTokens: published.maxOutputTokens ?? undefined,
      }, shared);
      const selected = resolveTextModelVariant(models, input);
      assert.ok(selected);
      assert.equal(selected.id, id);
      assert.equal(selected.operationId, "responses-create");
      assert.equal(selected.providerId, "openai");
      const body = buildTextGenerationRequest(selected, input);
      assert.equal(body.model, id);
      assert.equal(body.input, shared.message);
      assert.equal(body.stream, stream);
      assert.equal(body.store, false);
      assert.equal("messages" in body, false);
      assert.equal(body.max_output_tokens, maxOutputTokens);
      assert.throws(() => buildTextGenerationRequest(selected, { ...input, maxOutputTokens: maxOutputTokens + 1 }), RangeError);
    }
  }
});

test("配備名だけの旧形式でもResponsesに新しい配備を表示し、他の操作の上限を流用しない", async () => {
  const deployed = ["synthetic-new", "gpt-6.1-sol", "model-router"];
  const catalog = await loadDeployedCatalog({ schemaVersion: 1, apis: {
    "openai-inference-v1": { "responses-create": deployed },
  } });
  const models = catalog.getTextGenerationModels();
  assert.deepEqual(models.map(({ id }) => id), deployed);
  assert.ok(models.every(({ operationId, maxOutputTokens }) => operationId === "responses-create" && maxOutputTokens === null));
  assert.deepEqual(models.map(({ outputTokenLimitKind }) => outputTokenLimitKind), ["unverified", "unverified", "dynamic"]);
  assert.deepEqual(catalog.getModelCatalog().flatMap(({ operations }) => operations.map(({ models }) => models)), [deployed]);
  assert.equal(resolveTextModelVariant(models, { modelId: "gpt-6.3-astra" })?.id, models[0].id);
});

test("配備名と基盤モデル名を分け、ルーターと上限不明のモデルに固定上限を送らない", async () => {
  const deployed = ["synthetic-router", "synthetic-new", "synthetic-bounded"];
  const catalog = await loadDeployedCatalog({ schemaVersion: 1, apis: {
    "openai-inference-v1": { "responses-create": deployed },
  }, responses: [
    { name: deployed[2], model: "gpt-synthetic", version: "test", maxOutputTokens: 256, contextWindow: 4096 },
    { name: deployed[1], model: "DeepSeek-synthetic", version: "test", contextWindow: 2048 },
    { name: deployed[0], model: "model-router", version: "test" },
  ] });
  const models = catalog.getTextGenerationModels();
  assert.deepEqual(models.map(({ id, providerId, maxOutputTokens, outputTokenLimitKind }) =>
    [id, providerId, maxOutputTokens, outputTokenLimitKind]), [
    [deployed[0], "azure-ai-foundry", null, "dynamic"],
    [deployed[1], "deepseek", null, "unverified"],
    [deployed[2], "openai", 256, "configured"],
  ]);
  for (const model of models) {
    const body = buildTextGenerationRequest(model, { message: "OK", stream: true, maxOutputTokens: model.maxOutputTokens });
    assert.equal(body.model, model.id);
    assert.equal("max_output_tokens" in body, model.maxOutputTokens !== null);
  }
});

test("Responsesの配備情報の不整合や不正な上限を拒否し、Chatは従来の照合を維持する", async () => {
  const deployment = { name: "synthetic-new", model: "gpt-synthetic", version: "test" };
  const apis = { "openai-inference-v1": { "responses-create": [deployment.name] } };
  for (const responses of [
    [], [deployment, deployment], [{ ...deployment, name: "synthetic-other" }],
    [{ ...deployment, version: " " }], [{ ...deployment, model: "" }],
    [{ ...deployment, maxOutputTokens: 15 }], [{ ...deployment, maxOutputTokens: 16.5 }],
    [{ ...deployment, contextWindow: 0 }], [{ ...deployment, contextWindow: "100" }],
  ]) await assert.rejects(loadDeployedCatalog({ schemaVersion: 1, apis, responses }));
  await assert.rejects(loadDeployedCatalog({ schemaVersion: 1, apis: {
    "openai-inference-v1": { "responses-create": [deployment.name, deployment.name] },
  } }), /deployment names/);
  await assert.rejects(loadDeployedCatalog({ schemaVersion: 1, apis: {
    "openai-inference-v1": { "chat-completions": [deployment.name] },
  } }), /models differ/);
});

test("埋め込み一覧はOpenAIとCohereの正本だけを実行先とし、配列上限と入力用途を引き継ぐ", () => {
  const models = getEmbeddingModels();
  const embedV5 = ["Cohere-Embed-V5-Fast", "Cohere-Embed-V5-Pro"];
  assert.deepEqual(models.map((model) => model.id).sort(), [...embedV5, "text-embedding-3-large", "text-embedding-3-small"]);
  for (const model of models) {
    const source = sourceDefinitions().find((item) => item.name === model.apiId);
    const operation = source.operations.find((item: { name: string }) => item.name === model.operationId);
    const constraint = source.authorization.operationConstraints[model.operationId];
    assert.equal(model.path, `/${source.path}${operation.urlTemplate}`);
    assert.ok(capabilities.operationModels[model.apiId][model.operationId].includes(model.id));
    assert.equal(model.maxRequestBytes, constraint.maxRequestBytes);
    assert.equal(model.maxInputs, constraint.arrayLimits?.[model.providerId === "openai" ? "input" : "texts"] ?? 0xffffffff);
    assert.deepEqual(model.inputTypes, constraint.stringChoices?.input_type ?? []);
  }
  for (const [id, count] of [["text-embedding-3-small", 1536], ["text-embedding-3-large", 3072]] as const) {
    assert.deepEqual(models.find((model) => model.id === id)?.embeddingDimensions, { default: count, maximum: count });
  }
  assert.throws(() => embeddingDimensionsFor("openai", "Cohere-Embed-V5-Pro"), /dimension contract/);
  assert.throws(() => embeddingDimensionsFor("cohere", "unknown"), /dimension contract/);
  for (const id of embedV5) {
    const model = models.find((candidate) => candidate.id === id)!;
    assert.deepEqual(model.embeddingDimensions, { default: 2048, maximum: 2048, allowed: [256, 512, 768, 1024, 1536, 2048] });
    const input = defaultEmbeddingInput(model);
    assert.deepEqual(buildEmbeddingRequest(model, { ...input, dimensions: 768 }), {
      model: id, texts: input.texts, input_type: "search_document", embedding_types: ["float"], output_dimension: 768,
    });
    assert.equal("output_dimension" in buildEmbeddingRequest(model, input), false);
    const response = { embeddings: { float: [Array<number>(2048).fill(0)] } };
    assert.equal(parseEmbeddingResult(response, model, input, 1).dimensions, 2048);
  }
});

test("リランクと意思決定の公開モデル・要求上限を正本から引き継ぎ、応答モデル名と配備名を分ける", () => {
  const rerank = getRerankModels();
  const rerankSource = sourceDefinitions().find((item) => item.name === "cohere-inference-v1");
  const limits = rerankSource.authorization.operationConstraints.rerank;
  assert.deepEqual(rerank.map((model) => model.id), [
    "Cohere-rerank-v4.0-fast", "Cohere-rerank-v4.0-pro", "Cohere-rerank-v5-fast", "Cohere-rerank-v5-pro",
  ]);
  assert.deepEqual(rerank.map((model) => model.id), capabilities.operationModels[rerankSource.name].rerank);
  for (const model of rerank) {
    assert.equal(model.path, `/${rerankSource.path}/rerank`);
    assert.equal(model.maxDocuments, limits.arrayLimits?.documents ?? 0xffffffff);
    assert.equal(model.minTopN, limits.integerLimits?.top_n?.minimum ?? 1);
    assert.equal(model.maxTopN, limits.integerLimits?.top_n?.maximum ?? Number.MAX_SAFE_INTEGER);
    assert.equal(model.maxRequestBytes, limits.maxRequestBytes);
    const input = defaultRerankInput(model);
    assert.deepEqual(buildRerankRequest(model, input), { model: model.id, query: input.query, documents: input.documents, top_n: input.topN });
  }
  const decision = getDecisionModels();
  const decisionSource = sourceDefinitions().find((item) => item.name === "microsoft-decision-v1");
  assert.deepEqual(decision.map((model) => model.id), ["decision-1.1"]);
  assert.deepEqual(decision.map((model) => model.id), capabilities.operationModels[decisionSource.name].systemone);
  assert.equal(decision[0].path, `/${decisionSource.path}/systemone`);
  assert.equal(decision[0].maxRequestBytes, decisionSource.authorization.operationConstraints.systemone.maxRequestBytes);
  assert.equal(decision[0].responseModel, "Microsoft-Decision-1.1");
  assert.ok(!JSON.stringify([...rerank, ...decision]).includes("backendAudience"));
});

test("画像の生成用一覧へ編集操作を混ぜず、Foundryのモデルと公開操作を対応させる", () => {
  const models = getImageGenerationModels();
  assert.equal(models.length, 7);
  assert.equal(new Set(models.map((model) => model.id)).size, models.length);
  for (const model of models) {
    const source = sourceDefinitions().find((item) => item.name === model.apiId);
    const operation = source.operations.find((item: { name: string }) => item.name === model.operationId);
    const constraint = source.authorization.operationConstraints[model.operationId];
    assert.ok(!operation.name.includes("edit"));
    assert.equal(model.path, `/${source.path}${operation.urlTemplate}`);
    assert.equal(model.maxRequestBytes, constraint.maxRequestBytes);
    assert.ok(capabilities.operationModels[model.apiId][model.operationId].includes(model.id));
    if (model.providerId === "openai") {
      assert.ok(model.sizes.includes("auto"));
      assert.equal(model.maxImages, 10);
      assert.ok(model.qualities.includes("high"));
      assert.equal(model.qualityRestricted, ["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"].includes(model.id));
      assert.ok(model.formats.includes("webp"));
    } else {
      assert.equal(model.minWidth, constraint.integerLimits?.width?.minimum ?? 1);
      assert.equal(model.maxWidth, constraint.integerLimits?.width?.maximum ?? Number.MAX_SAFE_INTEGER);
      assert.equal(model.minHeight, constraint.integerLimits?.height?.minimum ?? 1);
      assert.equal(model.maxHeight, constraint.integerLimits?.height?.maximum ?? Number.MAX_SAFE_INTEGER);
      assert.deepEqual(model.formats, constraint.stringChoices.output_format);
    }
  }
  assert.ok(!JSON.stringify(models).includes("backendUrl"));
  assert.ok(models.every((model) => !Object.hasOwn(model, "profileId") && !Object.hasOwn(model, "settingId")));
});

test("FLUXの生成と編集はそれぞれの配備名と公開パスで表示し、生成用には配備済みの操作だけを使う", async () => {
  const operations = getModelCatalog().flatMap(({ operations }) => operations).filter(({ apiId }) => apiId === "blackforest-images-v1");
  assert.equal(operations.length, 4);
  for (const variant of ["flex", "pro"]) for (const [action, path] of [["generate", "generations"], ["edit", "edits"]]) {
    const operation = operations.find(({ operationId }) => operationId === `flux2-${variant}-${action}`);
    assert.equal(operation?.path, `/models/blackforestlabs/v1/flux-2-${variant}/${path}`);
    assert.deepEqual(operation?.models, [`FLUX.2-${variant}`]);
  }
  const original = process.env.PORTAL_MODEL_AVAILABILITY;
  try {
    process.env.PORTAL_MODEL_AVAILABILITY = JSON.stringify({ schemaVersion: 1, apis: {
      "blackforest-images-v1": { "flux2-pro-generate": ["FLUX.2-pro"], "flux2-pro-edit": ["FLUX.2-pro"] },
    } });
    const catalog = await import(new URL("../lib/model-catalog.ts?flux-pro-only", import.meta.url).href) as typeof import("../lib/model-catalog.ts");
    assert.deepEqual(catalog.getImageGenerationModels().map(({ id, operationId }) => [id, operationId]), [["FLUX.2-pro", "flux2-pro-generate"]]);
    process.env.PORTAL_MODEL_AVAILABILITY = JSON.stringify({ schemaVersion: 1, apis: {
      "blackforest-images-v1": { "flux2-pro-generate": ["FLUX.2-flex"] },
    } });
    await assert.rejects(import(new URL("../lib/model-catalog.ts?flux-wrong-operation", import.meta.url).href), /models differ/);
  } finally {
    if (original === undefined) delete process.env.PORTAL_MODEL_AVAILABILITY;
    else process.env.PORTAL_MODEL_AVAILABILITY = original;
  }
});

test("音声は正本の3操作を形式・本文上限に結び付け、OpenAIのモデルはパスに束縛する", () => {
  const models = getSpeechModels();
  assert.deepEqual(models.map((model) => model.id), ["azure-speech-stt", "azure-speech-tts", "gpt-transcribe"]);
  for (const model of models) {
    const source = sourceDefinitions().find((item) => item.name === model.apiId);
    const operation = source.operations.find((item: { name: string }) => item.name === model.operationId);
    const constraint = source.authorization.operationConstraints[model.operationId];
    assert.equal(model.maxRequestBytes, constraint.maxRequestBytes);
    assert.equal(model.path, `/${source.path}${operation.urlTemplate.replace("{deployment}", model.modelId ?? "")}`);
    assert.equal(model.language, new URL(sourceDefinitions().find((item) => item.name === "azure-speech-v1").operations.find((item: { name: string }) => item.name === "stt").backendUrlTemplate, "https://definition.invalid").searchParams.get("language"));
    if (model.apiId === "openai-audio-v1") {
      assert.ok(model.modelId && capabilities.operationModels[model.apiId][model.operationId].includes(model.modelId));
    }
  }
  assert.ok(!JSON.stringify(models).includes("backendUrl"));
  assert.ok(!models.some((model) => model.providerId === "openai" && model.kind === "tts"));
});

test("リアルタイムは公開APIと方式を束縛し、観測・終了を独立モデルとして表示しない", () => {
  const models = getRealtimeModels();
  assert.equal(models.length, 8);
  assert.equal(new Set(models.map((model) => model.id)).size, models.length);
  for (const model of models) {
    const source = sourceDefinitions().find((item) => item.name === model.apiId);
    const operation = source.operations.find((item: { name: string }) => item.name === model.operationId);
    assert.equal(model.path, `/${source.path}${operation.urlTemplate}`);
    assert.ok(!model.modelId.startsWith("__"));
    assert.ok(!model.apiId.includes("observer"));
    if (model.family === "realtime" && model.transport === "webrtc") {
      assert.equal(model.observer?.apiId, "openai-realtime-observer-v1");
      assert.equal(model.hangupPath, "/models/openai-realtime/v1/calls/{callId}/hangup");
    } else { assert.equal(model.observer, undefined); assert.equal(model.hangupPath, undefined); }
    if (model.family === "voice-live") {
      assert.equal(model.modelId, "gpt-6.1-sol");
      assert.equal(model.maxOutputTokens, 128000);
      assert.equal(model.numericMaxOutputTokens, 4096);
      assert.equal(model.supportsMaximumOutput, true);
    }
    if (model.modelId.endsWith("-mini")) assert.equal(model.transport, "websocket");
  }
  assert.ok(!JSON.stringify(models).includes("backendUrl"));
});

test("配備結果は同じイメージの操作とモデルを絞り、独立した音声機能を維持する", async () => {
  const original = process.env.PORTAL_MODEL_AVAILABILITY;
  process.env.PORTAL_MODEL_AVAILABILITY = JSON.stringify({ schemaVersion: 1, apis: {
    "azure-speech-v1": { tts: [], stt: [] },
    "azure-voice-live-ws-v1": { invoke: ["gpt-6.1-sol"] },
    "openai-inference-v1": { "responses-create": ["gpt-6.1-sol"] },
    "openai-realtime-ws-v1": { invoke: ["gpt-realtime-2.1-mini"] },
  } });
  try {
    const catalog = await import(new URL("../lib/model-catalog.ts?deployed-subset", import.meta.url).href) as typeof import("../lib/model-catalog.ts");
    assert.deepEqual(catalog.getModelCatalog().map((category) => category.id), ["text", "speech", "realtime"]);
    assert.deepEqual(catalog.getTextGenerationModels().map(({ id, operationId }) => [id, operationId]),
      [["gpt-6.1-sol", "responses-create"]]);
    assert.deepEqual(catalog.getSpeechModels().map(({ id }) => id), ["azure-speech-stt", "azure-speech-tts"]);
    assert.deepEqual(catalog.getRealtimeModels().map(({ apiId, modelId, inputTranscriptionModel }) =>
      [apiId, modelId, inputTranscriptionModel]), [
      ["openai-realtime-ws-v1", "gpt-realtime-2.1-mini", undefined],
      ["azure-voice-live-ws-v1", "gpt-6.1-sol", undefined],
    ]);
    assert.deepEqual(catalog.getEmbeddingModels(), []);
    assert.deepEqual(catalog.getImageGenerationModels(), []);
    assert.deepEqual(catalog.getRerankModels(), []);
    assert.deepEqual(catalog.getDecisionModels(), []);

    process.env.PORTAL_MODEL_AVAILABILITY = JSON.stringify({ schemaVersion: 1, apis: {
      "azure-speech-v1": { tts: [], stt: [] },
      "azure-voice-live-ws-v1": { invoke: ["gpt-6.1-sol"] },
    } });
    const independent = await import(new URL("../lib/model-catalog.ts?independent-services", import.meta.url).href) as typeof import("../lib/model-catalog.ts");
    assert.deepEqual(independent.getModelCatalog().map((category) => category.id), ["speech", "realtime"]);
    assert.deepEqual(independent.getTextGenerationModels(), []);
    assert.deepEqual(independent.getRealtimeModels().map(({ apiId }) => apiId), ["azure-voice-live-ws-v1"]);
  } finally {
    if (original === undefined) delete process.env.PORTAL_MODEL_AVAILABILITY;
    else process.env.PORTAL_MODEL_AVAILABILITY = original;
  }
});
