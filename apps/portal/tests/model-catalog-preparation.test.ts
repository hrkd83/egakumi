import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { applyModelCapabilities, prepareDocumentContract, prepareModelCatalog } from "../scripts/prepare-model-catalog.ts";

/** 生成処理の契約を検証するための最小API定義です。 */
function definition(name: string, path = `models/${name}`) {
  return {
    name, path,
    operations: [{ name: "invoke", displayName: "Invoke", method: "POST", urlTemplate: "/invoke" }],
    authorization: { operationConstraints: { invoke: { allowedModels: ["test-model"] } } },
  };
}

test("操作へ個別上限をまとめ、モデル別の設定差分・別名と可変上限を保持する", () => {
  const base = definition("text");
  const modelSettings = { small: { settingId: "small-output", outputTokenParameter: "max_tokens" }, large: { settingId: "large-output" } };
  const modelAliases = { review: "small" };
  const source = { ...base, authorization: { operationConstraints: { invoke: {
    allowedModels: ["small", "large", "router"], modelSettings, modelAliases,
  } } } };
  const entries = [
    { modelId: "small", maxOutputTokens: 128000, limitKind: "documented" as const },
    { modelId: "large", maxOutputTokens: 384000, limitKind: "documented" as const },
    { modelId: "router", maxOutputTokens: null, limitKind: "dynamic" as const },
  ].map((entry) => ({ ...entry, apiIds: ["text"], operationIds: ["invoke"], sourceUrls: ["https://example.invalid/official-specification"], checkedAt: "2026-10-31" }));
  const value = applyModelCapabilities([source], { schemaVersion: 1, entries });
  assert.deepEqual(value[0].authorization.operationConstraints.invoke, { allowedModels: ["small", "large", "router"], modelSettings, modelAliases, maxOutputTokens: 384000,
    maxOutputTokensByModel: { small: 128000, large: 384000, router: null }, outputTokenLimitKinds: { small: "documented", large: "documented", router: "dynamic" } });
  assert.deepEqual(source.authorization.operationConstraints.invoke, { allowedModels: ["small", "large", "router"], modelSettings, modelAliases });
  assert.throws(() => applyModelCapabilities([source], { schemaVersion: 1, entries: entries.slice(1) }), /no verified capability/);
  const current = { ...base, authorization: { operationConstraints: { invoke: {
    kind: "bodyModel", modelSettings, modelAliases,
  } } } };
  const expanded = applyModelCapabilities([current], { schemaVersion: 1, entries });
  assert.deepEqual(expanded[0].authorization.operationConstraints.invoke, {
    kind: "bodyModel", ...value[0].authorization.operationConstraints.invoke,
  });
  assert.throws(() => applyModelCapabilities([current], { schemaVersion: 1, entries: entries.slice(1) }), /catalog/);
  const realtime = { ...base, authorization: { operationConstraints: { invoke: { kind: "registeredOperation" } } },
    websocket: { defaultModel: "small", queryParameters: {} } };
  const [socket] = applyModelCapabilities([realtime], { schemaVersion: 1, entries });
  assert.deepEqual(socket.websocket?.allowedModels, ["small", "large", "router"]);
  assert.throws(() => applyModelCapabilities([realtime], { schemaVersion: 1, entries: entries.slice(1) }), /default model/);
});

test("モデル別の上限を持たない操作の候補を一度だけ展開し、候補の欠落や重複を検出する", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-catalog-models-"));
  try {
    const sourceDirectory = join(folder, "apis");
    const snapshotFile = join(folder, "catalog.json");
    const capabilitiesFile = join(folder, "model-capabilities.json");
    await mkdir(sourceDirectory);
    const api = { ...definition("image"), authorization: { operationConstraints: { invoke: { kind: "pathModel" } } } };
    await writeFile(join(sourceDirectory, "image.json"), JSON.stringify(api));
    await assert.rejects(prepareModelCatalog({ sourceDirectory, snapshotFile }), /Missing operation model catalog/);
    const capabilities = { schemaVersion: 1, entries: [] };
    const operationModels = { image: { invoke: ["first", "second"] } };
    await writeFile(capabilitiesFile, JSON.stringify({ ...capabilities, operationModels }));
    await prepareModelCatalog({ sourceDirectory, snapshotFile });
    const snapshot = JSON.parse(await readFile(snapshotFile, "utf8"));
    assert.deepEqual(snapshot.definitions[0].authorization.operationConstraints.invoke.allowedModels, ["first", "second"]);
    assert.deepEqual(snapshot.modelCapabilities, capabilities);
    for (const operationModels of [{ image: { invoke: ["first", "first"] } }, { image: { invoke: [] } }, {}]) {
      await writeFile(capabilitiesFile, JSON.stringify({ ...capabilities, operationModels }));
      await assert.rejects(prepareModelCatalog({ sourceDirectory, snapshotFile }));
      assert.deepEqual(JSON.parse(await readFile(snapshotFile, "utf8")), snapshot);
    }
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test("正本のModel APIだけを取り込み、再実行で正本の変更を反映する", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-model-catalog-"));
  try {
    const sourceDirectory = join(folder, "apis");
    const snapshotFile = join(folder, "generated", "catalog.json");
    await mkdir(sourceDirectory);
    await writeFile(join(sourceDirectory, "z-model.json"), JSON.stringify(definition("z-model")));
    await writeFile(join(sourceDirectory, "a-model.json"), JSON.stringify(definition("a-model")));
    await writeFile(join(sourceDirectory, "tool.json"), JSON.stringify(definition("tool", "tools/test")));
    assert.deepEqual(await prepareModelCatalog({ sourceDirectory, snapshotFile }), { mode: "generated", apiCount: 2 });
    const snapshot = JSON.parse(await readFile(snapshotFile, "utf8"));
    assert.equal(snapshot.schemaVersion, 1);
    assert.deepEqual(snapshot.definitions.map((item: { name: string }) => item.name), ["a-model", "z-model"]);
    await writeFile(join(sourceDirectory, "a-model.json"), JSON.stringify(definition("updated-model")));
    await prepareModelCatalog({ sourceDirectory, snapshotFile });
    assert.match(await readFile(snapshotFile, "utf8"), /updated-model/);
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test("正本を含まないコンテナーでは検証済みスナップショットを再利用する", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-model-catalog-"));
  try {
    const sourceDirectory = join(folder, "missing-apis");
    const snapshotFile = join(folder, "catalog.json");
    await writeFile(snapshotFile, JSON.stringify({ schemaVersion: 1, definitions: [definition("bundled-model")] }));
    assert.deepEqual(await prepareModelCatalog({ sourceDirectory, snapshotFile }), { mode: "bundled", apiCount: 1 });
    await writeFile(snapshotFile, JSON.stringify({ schemaVersion: 0, definitions: [] }));
    await assert.rejects(prepareModelCatalog({ sourceDirectory, snapshotFile }));
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test("正本に不正なJSONがあるときは古いスナップショットへ退避しない", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-model-catalog-"));
  try {
    const sourceDirectory = join(folder, "apis");
    const snapshotFile = join(folder, "catalog.json");
    await mkdir(sourceDirectory);
    await writeFile(snapshotFile, JSON.stringify({ schemaVersion: 1, definitions: [definition("old-model")] }));
    await writeFile(join(sourceDirectory, "broken.json"), "{");
    await assert.rejects(prepareModelCatalog({ sourceDirectory, snapshotFile }));
    assert.match(await readFile(snapshotFile, "utf8"), /old-model/);
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test("公開モデルの既定値を配備と同じファイルから解決し、接続先や認証変数を解決しない", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-public-models-"));
  try {
    const sourceDirectory = join(folder, "apis"); const snapshotFile = join(folder, "catalog.json");
    await mkdir(sourceDirectory);
    const bindings = { VOICE_LIVE_MODEL: "gpt-6.1-sol", VOICE_LIVE_CALLS_MODEL: "gpt-6.1-sol", VOICE_LIVE_API_VERSION: "2026-04-10", VOICE_LIVE_CALLS_API_VERSION: "2026-01-01-preview" };
    await writeFile(join(folder, "public-bindings.json"), JSON.stringify({ schemaVersion: 1, bindings }));
    await writeFile(join(sourceDirectory, "voice.json"), JSON.stringify({ ...definition("voice"), backendUrl: "__VOICE_LIVE_WS_BASE_URL__", websocket: { queryParameters: { model: "__VOICE_LIVE_MODEL__" } } }));
    await prepareModelCatalog({ sourceDirectory, snapshotFile });
    const snapshot = JSON.parse(await readFile(snapshotFile, "utf8"));
    assert.equal(snapshot.definitions[0].websocket.queryParameters.model, "gpt-6.1-sol");
    assert.equal(snapshot.definitions[0].backendUrl, "__VOICE_LIVE_WS_BASE_URL__");
    await writeFile(join(folder, "public-bindings.json"), JSON.stringify({ schemaVersion: 1, bindings: { ...bindings, SECRET: "forbidden" } }));
    await assert.rejects(prepareModelCatalog({ sourceDirectory, snapshotFile }));
  } finally { await rm(folder, { recursive: true, force: true }); }
});

/** 対応版だけを切り替えられる、公開Documentスキーマの合成例です。 */
function documentSchema(versions: unknown) {
  return { schemas: { DocumentAnalysisResult: { properties: { analyzeResult: { properties: { apiVersion: { enum: versions } } } } } } };
}

test("Documentの単一対応版を公開スキーマから同梱し、正本の変更を反映する", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-document-contract-"));
  try {
    const schemaFile = join(folder, "schema.json"), snapshotFile = join(folder, "generated", "contract.json");
    await writeFile(schemaFile, JSON.stringify(documentSchema(["2026-01-01"])));
    assert.deepEqual(await prepareDocumentContract({ schemaFile, snapshotFile }), { apiVersion: "2026-01-01" });
    assert.deepEqual(JSON.parse(await readFile(snapshotFile, "utf8")), { apiVersion: "2026-01-01" });
    await writeFile(schemaFile, JSON.stringify(documentSchema(["2026-02-01"])));
    await prepareDocumentContract({ schemaFile, snapshotFile });
    assert.deepEqual(JSON.parse(await readFile(snapshotFile, "utf8")), { apiVersion: "2026-02-01" });
    for (const versions of [[], ["2026-01-01", "2026-02-01"], [null], [" "], "2026-01-01"]) {
      await writeFile(schemaFile, JSON.stringify(documentSchema(versions)));
      await assert.rejects(prepareDocumentContract({ schemaFile, snapshotFile }));
      assert.deepEqual(JSON.parse(await readFile(snapshotFile, "utf8")), { apiVersion: "2026-02-01" });
    }
    await writeFile(schemaFile, "{");
    await assert.rejects(prepareDocumentContract({ schemaFile, snapshotFile }));
  } finally { await rm(folder, { recursive: true, force: true }); }
});

test("Documentの正本を含まないDockerでは同梱物を使い、不正な同梱物は拒否する", async () => {
  const folder = await mkdtemp(join(tmpdir(), "egakumi-document-contract-"));
  try {
    const schemaFile = join(folder, "missing-source", "schema.json"), snapshotFile = join(folder, "contract.json");
    await writeFile(snapshotFile, JSON.stringify({ apiVersion: "2026-01-01" }));
    assert.deepEqual(await prepareDocumentContract({ schemaFile, snapshotFile }), { apiVersion: "2026-01-01" });
    const existingSource = join(folder, "existing-source");
    await mkdir(existingSource);
    await assert.rejects(prepareDocumentContract({ schemaFile: join(existingSource, "missing-schema.json"), snapshotFile }));
    for (const snapshot of [{}, { apiVersion: "" }, { apiVersion: 123 }, { apiVersion: "2026-01-01", unexpected: true }]) {
      await writeFile(snapshotFile, JSON.stringify(snapshot));
      await assert.rejects(prepareDocumentContract({ schemaFile, snapshotFile }));
    }
  } finally { await rm(folder, { recursive: true, force: true }); }
});
