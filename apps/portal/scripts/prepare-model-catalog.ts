import { mkdir, readFile, readdir, rename, writeFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { z } from "zod";

const identifier = z.string().regex(/^[A-Za-z0-9_.:-]{1,160}$/);
const modelList = z.array(identifier).min(1).refine((models) => new Set(models).size === models.length);
const constraintSchema = z.looseObject({
  kind: z.string().optional(),
  model: z.string().optional(),
  allowedModels: modelList.optional(),
  embeddingDimensionsByModel: z.record(identifier, z.unknown()).optional(),
  modelSettings: z.record(identifier, z.looseObject({ backendUrlTemplate: z.string().optional() })).optional(),
});
const definitionSchema = z.object({
  name: z.string().min(1),
  path: z.string().startsWith("models/"),
  operations: z.array(z.object({
    name: z.string().min(1), displayName: z.string(), method: z.string(), urlTemplate: z.string(),
  }).passthrough()).min(1),
  authorization: z.object({ operationConstraints: z.record(z.string(), constraintSchema) }).passthrough(),
  websocket: z.looseObject({
    allowedModels: modelList.optional(),
    defaultModel: identifier.optional(),
    session: z.looseObject({ models: modelList }).optional(),
    queryParameters: z.record(z.string(), z.string()).optional(),
  }).optional(),
}).passthrough();
const capabilityEntrySchema = z.object({
  apiIds: z.array(identifier).min(1), operationIds: z.array(identifier).min(1), modelId: identifier,
  maxOutputTokens: z.number().int().min(1).safe().nullable(), limitKind: z.enum(["documented", "dynamic", "unsupported", "unverified"]),
  sourceUrls: z.array(z.url().refine((value) => { const url = new URL(value); return url.protocol === "https:" && !url.username && !url.password; })).min(1),
  checkedAt: z.string().regex(/^\d{4}-\d{2}-\d{2}$/), numericMaxOutputTokens: z.number().int().positive().optional(), supportsMaximumOutput: z.boolean().optional(),
}).strict().refine((entry) => entry.limitKind === "documented" ? entry.maxOutputTokens !== null : entry.maxOutputTokens === null)
  .refine((entry) => entry.numericMaxOutputTokens === undefined || entry.maxOutputTokens !== null && entry.numericMaxOutputTokens <= entry.maxOutputTokens);
const capabilitiesSchema = z.object({ schemaVersion: z.literal(1), entries: z.array(capabilityEntrySchema) }).strict().superRefine((document, context) => {
  const seen = new Set<string>();
  for (const entry of document.entries) for (const api of entry.apiIds) for (const operation of entry.operationIds) {
    const key = `${api}/${operation}/${entry.modelId}`; if (seen.has(key)) context.addIssue({ code: "custom", message: "Duplicate model capability target" }); seen.add(key);
  }
});
const capabilitySourceSchema = capabilitiesSchema.safeExtend({
  operationModels: z.record(identifier, z.record(identifier, modelList).refine((operations) => Object.keys(operations).length > 0)).optional(),
}).superRefine(({ entries, operationModels }, context) => {
  if (!operationModels) return;
  for (const entry of entries) for (const api of entry.apiIds) for (const operation of entry.operationIds) {
    if (operationModels[api]?.[operation]) context.addIssue({ code: "custom", message: "Operation models already have capability entries" });
  }
});
const snapshotSchema = z.object({
  schemaVersion: z.literal(1),
  definitions: z.array(definitionSchema).min(1),
  modelCapabilities: capabilitiesSchema.optional(),
});
const portalRoot = fileURLToPath(new URL("../", import.meta.url));
const publicBindingKeys = ["VOICE_LIVE_MODEL", "VOICE_LIVE_CALLS_MODEL", "VOICE_LIVE_API_VERSION", "VOICE_LIVE_CALLS_API_VERSION"] as const;
const publicBindingsSchema = z.object({ schemaVersion: z.literal(1), bindings: z.record(z.enum(publicBindingKeys), z.string().regex(/^[a-zA-Z0-9._-]{1,80}$/)) }).strict();
const documentContractSchema = z.object({ apiVersion: z.string().refine((value) => value.trim().length > 0) }).strict();

/** カタログ生成元と出力先です。検証時は一時フォルダーに差し替えられます。 */
export type ModelCatalogPaths = { sourceDirectory?: string; snapshotFile?: string; publicBindingsFile?: string; capabilitiesFile?: string };
/** 公開Document契約の読取先と、Portalへ同梱する小さな生成物の出力先です。 */
export type DocumentContractPaths = { schemaFile?: string; snapshotFile?: string };

/** モデル固有の契約が全候補を表す操作は、その定義順で掲載します。 */
function catalogModels(constraint: z.infer<typeof constraintSchema>, entries: string[], listed?: string[]) {
  if (constraint.kind === "textEmbeddings") return Object.keys(constraint.embeddingDimensionsByModel ?? {});
  const settings = constraint.modelSettings ?? {};
  if (Object.values(settings).some((setting) => "backendUrlTemplate" in setting)) return Object.keys(settings);
  return entries.length ? entries : [...(listed ?? [])];
}

/** PythonのGateway展開と同じ正本から、従来のスナップショット形式へ候補と出力上限を展開します。 */
export function applyModelCapabilities(definitions: z.infer<typeof definitionSchema>[], capabilities: z.infer<typeof capabilitySourceSchema>) {
  const result = structuredClone(definitions);
  for (const api of result) for (const [operation, constraint] of Object.entries(api.authorization.operationConstraints)) {
    const entries = new Map(capabilities.entries
      .filter((entry) => entry.apiIds.includes(api.name) && entry.operationIds.includes(operation))
      .map((entry) => [entry.modelId, entry]));
    const websocket = api.websocket;
    if (websocket?.defaultModel && !websocket.allowedModels) {
      if (!entries.has(websocket.defaultModel)) throw new Error("WebSocket default model is missing from the catalog");
      websocket.allowedModels = [...entries.keys()];
    }
    if (!constraint.allowedModels && ["bodyModel", "statelessResponses", "textEmbeddings", "pathModel", "rerank"].includes(constraint.kind ?? "")) {
      const models = catalogModels(constraint, [...entries.keys()], capabilities.operationModels?.[api.name]?.[operation]);
      if (!models.length) throw new Error("Missing operation model catalog");
      if (Object.keys(constraint.modelSettings ?? {}).some((model) => !models.includes(model))) {
        throw new Error("Model settings have no matching catalog entry");
      }
      constraint.allowedModels = models;
    }
    if (!entries.size) continue;
    const models = constraint.allowedModels ?? (constraint.model ? [constraint.model] :
      websocket?.allowedModels ?? websocket?.session?.models ?? [websocket?.queryParameters?.model]);
    const values = models.map((model) => {
      const entry = model && entries.get(model);
      if (!entry) throw new Error("A published model has no verified capability entry");
      return entry;
    });
    // 能力表は操作にまとめ、モデル別の設定差分や別名へ複製しません。
    constraint.maxOutputTokensByModel = Object.fromEntries(values.map((entry) => [entry.modelId, entry.maxOutputTokens]));
    constraint.outputTokenLimitKinds = Object.fromEntries(values.map((entry) => [entry.modelId, entry.limitKind]));
    const maximum = values.map((entry) => entry.maxOutputTokens).filter((value): value is number => value !== null);
    constraint.maxOutputTokens = maximum.length ? Math.max(...maximum) : null;
  }
  return result;
}

/** ファイルの不存在だけを識別し、権限不足等で古い情報へ退避しないようにします。 */
function isMissing(error: unknown): boolean {
  return error instanceof Error && "code" in error && error.code === "ENOENT";
}

/** 内容が変わった生成物だけを書き換え、開発・ビルドのたびの不要な更新を省きます。 */
async function writeSnapshot(snapshotFile: string, value: unknown): Promise<void> {
  const serialized = `${JSON.stringify(value, null, 2)}\n`;
  let previous: string | undefined;
  try { previous = await readFile(snapshotFile, "utf8"); }
  catch (error) { if (!isMissing(error)) throw error; }
  if (previous !== serialized) {
    await mkdir(dirname(snapshotFile), { recursive: true });
    const temporary = `${snapshotFile}.${process.pid}.tmp`;
    await writeFile(temporary, serialized, "utf8");
    await rename(temporary, snapshotFile);
  }
}

/**
 * 公開Documentスキーマの単一版を、Portalの結果検査と仕様表示へ渡します。
 * @remarks 正本のないDocker内だけは同梱物を使い、不正な正本から旧値へ退避しません。
 */
export async function prepareDocumentContract(paths: DocumentContractPaths = {}) {
  const schemaFile = paths.schemaFile ?? resolve(portalRoot, "../api-gateway/schemas/document-analysis.json");
  const snapshotFile = paths.snapshotFile ?? resolve(portalRoot, "lib/generated/document-analysis-contract.json");
  let schema;
  try { schema = JSON.parse(await readFile(schemaFile, "utf8")); }
  catch (error) {
    if (!isMissing(error)) throw error;
    try { await readdir(dirname(schemaFile)); }
    catch (directoryError) {
      if (!isMissing(directoryError)) throw directoryError;
      return documentContractSchema.parse(JSON.parse(await readFile(snapshotFile, "utf8")));
    }
    // 通常チェックアウトで正本ファイルだけが欠落した場合、旧値ではビルドしません。
    throw error;
  }
  const versions = z.array(documentContractSchema.shape.apiVersion).length(1).parse(
    schema.schemas.DocumentAnalysisResult.properties.analyzeResult.properties.apiVersion.enum,
  );
  const snapshot = { apiVersion: versions[0] };
  await writeSnapshot(snapshotFile, snapshot);
  return snapshot;
}

/**
 * Gatewayの正本から、Portalのビルド範囲内へカタログのスナップショットを生成します。
 * @remarks Dockerでは配備スクリプトが同じスナップショットを同梱します。
 * 正本のないコンテナー内だけは、同梱内容を検査して再利用します。
 * @returns 生成したか再利用したかと、含まれるModel API数。
 */
export async function prepareModelCatalog(paths: ModelCatalogPaths = {}) {
  const sourceDirectory = paths.sourceDirectory ?? resolve(portalRoot, "../api-gateway/apis");
  const snapshotFile = paths.snapshotFile ?? resolve(portalRoot, "lib/generated/model-api-definitions.json");
  let files: string[];
  try {
    files = await readdir(sourceDirectory);
  } catch (error) {
    if (!isMissing(error)) throw error;
    const snapshot = snapshotSchema.parse(JSON.parse(await readFile(snapshotFile, "utf8")));
    return { mode: "bundled" as const, apiCount: snapshot.definitions.length };
  }

  const definitions = [];
  let publicBindings: Partial<Record<typeof publicBindingKeys[number], string>> = {};
  try { publicBindings = publicBindingsSchema.parse(JSON.parse(await readFile(paths.publicBindingsFile ?? resolve(sourceDirectory, "../public-bindings.json"), "utf8"))).bindings; }
  catch (error) { if (!isMissing(error)) throw error; }
  for (const file of files.filter((name) => name.endsWith(".json")).sort()) {
    const raw: unknown = JSON.parse(await readFile(resolve(sourceDirectory, file), "utf8"), (_key, value: unknown) => {
      if (typeof value !== "string") return value;
      const key = publicBindingKeys.find((name) => value === `__${name}__`);
      return key ? publicBindings[key] ?? value : value;
    });
    if (raw && typeof raw === "object" && "path" in raw && typeof raw.path === "string" && raw.path.startsWith("models/")) {
      definitions.push(definitionSchema.parse(raw));
    }
  }
  let capabilities: z.infer<typeof capabilitySourceSchema> | undefined;
  try { capabilities = capabilitySourceSchema.parse(JSON.parse(await readFile(paths.capabilitiesFile ?? resolve(sourceDirectory, "../model-capabilities.json"), "utf8"))); }
  catch (error) { if (!isMissing(error) || !paths.sourceDirectory) throw error; }
  const snapshot = snapshotSchema.parse({
    schemaVersion: 1,
    definitions: applyModelCapabilities(definitions, capabilities ?? { schemaVersion: 1, entries: [] }),
    modelCapabilities: capabilities && { schemaVersion: capabilities.schemaVersion, entries: capabilities.entries },
  });
  if (new Set(snapshot.definitions.map((definition) => definition.name)).size !== snapshot.definitions.length) {
    throw new Error("Model API names must be unique");
  }
  await writeSnapshot(snapshotFile, snapshot);
  return { mode: "generated" as const, apiCount: snapshot.definitions.length };
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  try {
    const catalog = await prepareModelCatalog();
    const document = await prepareDocumentContract();
    console.log(JSON.stringify({ ...catalog, documentApiVersion: document.apiVersion }));
  }
  catch {
    console.error("Portal contract preparation failed: verify Gateway definitions and contracts or the bundled snapshots.");
    process.exitCode = 1;
  }
}
