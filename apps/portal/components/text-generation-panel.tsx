"use client";

import { tryJsonRequest } from "@/lib/api-auth/try-credential";
import { TryAuthenticationControl, useTryAuthentication } from "@/components/try-authentication";

import { useFieldIds } from "@/lib/use-field-ids";

import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Check, Copy, LoaderCircle, Play, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { ApiDocumentationLayout, ApiSchemaReference } from "@/components/api-documentation-layout";
import { usePortalStore } from "@/components/portal-store-provider";
import { useStore } from "zustand";
import { modelSelectionScope } from "@/lib/model-selection";
import { createTextPanelStore, getTextPanelView } from "@/lib/text-panel-state";
import { deactivatePanelRequest } from "@/lib/panel-request-lifecycle";
import { getMinimumTextOutputTokens, MAX_TEXT_MESSAGE_CHARACTERS, textGenerationInputSchema } from "@/lib/model-request";
import { ModelResponseError, readModelResponse } from "@/lib/model-response";
import { chooseTextModelVariant, groupTextModels, resolveTextModelVariant, updateTextModelSelection, resolveTextPanelInput, textModelDraft } from "@/lib/text-model-choices";
import {
  SAMPLE_TEXT_PROMPT, INTEGRATION_LANGUAGES, buildTextGenerationRequest,
  getIntegrationExample, getTextGenerationEndpoint, getTextGenerationHeaders,
  getTextGenerationRequestSchema, getTextGenerationResponseSchema,
  type IntegrationLanguage,
} from "@/lib/model-integration";
import type { TextGenerationModel } from "@/lib/model-types";
import type { Dictionary } from "@/lib/i18n/dictionaries";
import type { Locale } from "@/lib/i18n/config";

/** 一覧の取得失敗を『利用可能なキーなし』と取り違えないための表示状態です。 */

/** 読み取り専用のコード例を表示します。例には実際のアクセストークンを含めません。 */
function CodeBlock({ code, title, copyLabel, dictionary }: { code: string; title: string; copyLabel: string; dictionary: Dictionary }) {
  const [copyStatus, setCopyStatus] = useState<"idle" | "copied" | "failed">("idle");
  /** 選択中のコードだけをコピーし、クリップボードへの書込み結果を案内します。 */
  async function copyCode() {
    try { await navigator.clipboard.writeText(code); setCopyStatus("copied"); }
    catch { setCopyStatus("failed"); }
  }
  return <div className="overflow-hidden rounded-xl border border-border bg-[#f8faf9]">
    <div className="flex items-center justify-between gap-3 border-b border-border bg-white px-4 py-2">
      <span className="text-sm font-semibold text-muted-foreground">{title}</span>
      <Button type="button" variant="ghost" size="sm" className="h-7 gap-1.5 text-sm" onClick={copyCode}>{copyStatus === "copied" ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}{copyStatus === "copied" ? dictionary.modelGateway.copied : copyLabel}</Button>
    </div>
    <pre className="whitespace-pre-wrap break-words p-5 font-mono text-[14px] leading-7" aria-label={title}><code>{code}</code></pre>
    {copyStatus === "failed" && <p role="status" className="px-4 pb-3 text-sm text-destructive">{dictionary.modelGateway.copyFailed}</p>}
  </div>;
}

/** 各コード例の表示名です。プログラミング言語名は翻訳せず統一します。 */
const languageNames: Record<IntegrationLanguage, string> = { typescript: "TypeScript", python: "Python", php: "PHP", csharp: "C#", curl: "cURL" };

/** SSEはJSON配列に見せず、受信順のevent/data行として表示します。 */
function formatReceivedBody(raw: Record<string, unknown>, stream: boolean): string {
  if (!stream) return JSON.stringify(raw, null, 2);
  if (!Array.isArray(raw.events)) return "";
  return raw.events.map((entry: { event?: string; data: unknown }) =>
    `${entry.event ? `event: ${entry.event}\n` : ""}data: ${typeof entry.data === "string" ? entry.data : JSON.stringify(entry.data)}\n\n`,
  ).join("");
}

/** 編集したメッセージでAPIを試し、同じ入力の組み込み例と実行結果を提供します。 */
export function TextGenerationPanel({ models, dictionary, locale, gatewayOrigin }: { models: TextGenerationModel[]; dictionary: Dictionary; locale: Locale; gatewayOrigin: string | null }) {
  const fieldId = useFieldIds();
  const text = dictionary.modelGateway;
  const guide = text.integration;
  const scope = modelSelectionScope("text", models[0]?.providerId ?? "");
  const sharedInput = usePortalStore((state) => state.textInput);
  const draft = usePortalStore((state) => state.textModelDrafts[scope]);
  const saveDraft = usePortalStore((state) => state.setTextModelDraft);
  const updateSharedInput = usePortalStore((state) => state.updateTextInput);
  const input = useMemo(() => resolveTextPanelInput(models, draft, sharedInput), [models, draft, sharedInput]);
  const [store] = useState(createTextPanelStore);
  const resetGeneration = useStore(store, (state) => state.resetGeneration);
  const language = usePortalStore((state) => state.integrationLanguage);
  const setLanguage = usePortalStore((state) => state.setIntegrationLanguage);
  const [activeTab, setActiveTab] = useState<"request" | "schema" | "response">("request");
  const generation = useStore(store);
  const { generationStatus: status, generationResult: result, generationFailure: failure, generationCancelled: cancelled } = getTextPanelView(generation, input);
  const begin = useStore(store, (state) => state.beginGeneration);
  const updateResult = useStore(store, (state) => state.updateGeneration);
  const complete = useStore(store, (state) => state.completeGeneration);
  const fail = useStore(store, (state) => state.failGeneration);
  const cancel = useStore(store, (state) => state.cancelGeneration);
  const requestRef = useRef<AbortController | null>(null);
  const modelChoices = groupTextModels(models);
  const model = resolveTextModelVariant(models, input);
  const modelChoice = modelChoices.find((item) => item.id === model?.id);
  const authentication = useTryAuthentication();
  const loading = status === "loading";
  const parsed = textGenerationInputSchema.safeParse({ ...input, modelId: model?.id, operationId: model?.operationId, ...(model?.maxOutputTokens === null ? { maxOutputTokens: undefined } : {}) });
  const valid = parsed.success && model !== undefined && (model.maxOutputTokens === null || typeof input.maxOutputTokens === "number" && input.maxOutputTokens >= getMinimumTextOutputTokens(model) && input.maxOutputTokens <= model.maxOutputTokens);
  const origin = gatewayOrigin ?? "https://gateway.example.com";
  const number = new Intl.NumberFormat(locale);

  useEffect(() => { store.getState().reconcileInput(input); }, [store, input]);

  useEffect(() => () => deactivatePanelRequest(requestRef, (pending) => { if (pending) store.getState().cancelGeneration(); }), [store]);


  /** 共有する比較入力と提供元固有の設定を、別の正本へ保存します。 */
  function updateInput(patch: Partial<typeof input>) {
    if (patch.message !== undefined || patch.stream !== undefined) updateSharedInput({ ...(patch.message !== undefined ? { message: patch.message } : {}), ...(patch.stream !== undefined ? { stream: patch.stream } : {}) });
    if ("modelId" in patch || "operationId" in patch || "maxOutputTokens" in patch) saveDraft(scope, textModelDraft({ ...input, ...patch }));
    resetGeneration();
  }


  /** モデル・方式の変更で古い結果を消します。 */
  function selectModel(next: TextGenerationModel) {
    updateInput(updateTextModelSelection(input, next));
  }

  /** 表示と同じメッセージ・設定を送り、固定のGatewayへ選択した方式で接続します。 */
  async function execute(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (requestRef.current || !model) return;
    store.getState().reconcileInput(input);
    if (!parsed.success || !valid) { fail({ error: { code: "InvalidRequest" } }); return; }
    if (!authentication.credential) { fail({ error: { code: "ApiAuthenticationRequired" } }); return; }
    const controller = new AbortController();
    requestRef.current = controller;
    setActiveTab("response");
    begin(input);
    try {
      const response = await fetch("/api/models/generate", tryJsonRequest(authentication.credential, parsed.data, controller.signal));
      const received = await readModelResponse(response, model, { onStreamUpdate: (partial) => { if (!controller.signal.aborted) updateResult(partial); } });
      if (!controller.signal.aborted) complete(received);
    } catch (error) {
      if (!controller.signal.aborted) fail(error instanceof ModelResponseError ? error.failure : { error: { code: "GenerationFailed" } });
    } finally { if (requestRef.current === controller) requestRef.current = null; }
  }

  /** 受信を中止します。すでに送信したモデル処理の取り消しは保証しません。 */
  function cancelRequest() { requestRef.current?.abort(); requestRef.current = null; cancel(); }

  if (!model) return null;
  const endpoint = getTextGenerationEndpoint(model, origin);
  const payload = valid && parsed.success ? buildTextGenerationRequest(model, parsed.data) : null;
  const requestCode = payload && parsed.success ? (language === "json" ? JSON.stringify(payload, null, 2) : getIntegrationExample(language, model, parsed.data, origin)) : text.errors.InvalidRequest;
  const runtimes = { typescript: guide.typescriptRuntime, python: guide.pythonRuntime, php: guide.phpRuntime, csharp: guide.csharpRuntime, curl: guide.curlRuntime };
  const requestSchema = getTextGenerationRequestSchema(model);
  const responseSchema = getTextGenerationResponseSchema(model, input.stream);
  const contentType = input.stream ? "text/event-stream" : "application/json";

  return <ApiDocumentationLayout locale={locale} value={activeTab} onValueChange={setActiveTab} busy={loading}
    selection={<>
      <div className="grid gap-4 sm:grid-cols-2">
        <div className="space-y-2">
          <label htmlFor={fieldId("integration-model")} className="block text-sm font-medium">{text.model}</label>
          <Select value={model.id} disabled={loading} onValueChange={(modelId) => { const choice = modelChoices.find((item) => item.id === modelId); if (choice) selectModel(chooseTextModelVariant(choice, model.operationId)); }}>
            <SelectTrigger id={fieldId("integration-model")} className="h-10 w-full min-w-0 bg-white text-sm"><SelectValue /></SelectTrigger>
            <SelectContent>{modelChoices.map((item) => <SelectItem key={item.id} value={item.id}>{item.label}</SelectItem>)}</SelectContent>
          </Select>
        </div>
        <div className="space-y-2">
          <label htmlFor={fieldId("integration-api-method")} className="block text-sm font-medium">{guide.apiMethod}</label>
          <Select value={model.operationId} disabled={loading || modelChoice?.variants.length === 1} onValueChange={(operationId) => { const next = modelChoice?.variants.find((item) => item.operationId === operationId); if (next) selectModel(next); }}>
            <SelectTrigger id={fieldId("integration-api-method")} aria-describedby={fieldId("integration-api-method-help")} className="h-10 w-full min-w-0 bg-white text-sm"><SelectValue /></SelectTrigger>
            <SelectContent>{modelChoice?.variants.map((item) => <SelectItem key={item.operationId} value={item.operationId}>{item.operationId === "responses-create" ? "Responses" : "Chat Completions"}</SelectItem>)}</SelectContent>
          </Select>
        </div>
      </div>
      <p id={fieldId("integration-api-method-help")} className="text-sm leading-6 text-muted-foreground">{guide.apiMethodHelp}</p>
    </>}
    settings={
      <form onSubmit={execute} className="space-y-5">
        <TryAuthenticationControl model={authentication} locale={locale} onCredentialChange={resetGeneration} disabled={loading} />

      <div className="grid items-start gap-4 sm:grid-cols-[minmax(0,1fr)_140px]">
        <div className="space-y-2">
          <label htmlFor={fieldId("integration-tokens")} className="block text-sm font-medium">{text.outputTokens}</label>
          {model.maxOutputTokens === null ? <p className="text-sm leading-6 text-muted-foreground">{model.outputTokenLimitKind === "dynamic" ? text.tokenLimitAutomatic : text.tokenLimitUnverified}</p> : <><Input id={fieldId("integration-tokens")} type="number" required min={getMinimumTextOutputTokens(model)} max={model.maxOutputTokens} step={1} disabled={loading} value={typeof input.maxOutputTokens === "number" && Number.isFinite(input.maxOutputTokens) ? input.maxOutputTokens : ""} onChange={(event) => updateInput({ maxOutputTokens: event.target.valueAsNumber })} className="h-10 bg-white text-sm" /><p className="text-sm text-muted-foreground">{text.tokenLimit.replace("{minimum}", number.format(getMinimumTextOutputTokens(model))).replace("{count}", number.format(model.maxOutputTokens))}</p></>}
        </div>
        <div className="space-y-2">
          <span className="block text-sm font-medium">{guide.stream}</span>
          <button type="button" role="switch" aria-checked={input.stream} aria-label={guide.stream} aria-describedby={fieldId("integration-stream-help")} disabled={loading} onClick={() => updateInput({ stream: !input.stream })} className="flex h-10 items-center gap-2 rounded-lg border border-border bg-white px-3 text-sm disabled:opacity-50">
            <span className={`relative h-5 w-9 rounded-full transition-colors ${input.stream ? "bg-primary" : "bg-slate-300"}`} aria-hidden="true"><span className={`absolute left-0 top-0.5 size-4 rounded-full bg-white shadow-sm transition-transform ${input.stream ? "translate-x-[18px]" : "translate-x-0.5"}`} /></span><span className="font-mono">{String(input.stream)}</span>
          </button>
        </div>
      </div>
      <p id={fieldId("integration-stream-help")} className="text-sm leading-6 text-muted-foreground">{guide.streamHelp}</p>
      <div className="space-y-2"><label htmlFor={fieldId("integration-message")} className="block text-sm font-medium">{text.prompt}</label><Textarea id={fieldId("integration-message")} required rows={4} maxLength={MAX_TEXT_MESSAGE_CHARACTERS} disabled={loading} value={input.message} onChange={(event) => updateInput({ message: event.target.value })} placeholder={SAMPLE_TEXT_PROMPT} className="bg-white text-sm leading-7" /></div>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="max-w-lg text-sm leading-6 text-muted-foreground">{guide.fixedNotice}</p>
        <div className="flex items-center gap-2">{loading && <Button type="button" variant="outline" size="sm" onClick={cancelRequest}><Square className="size-3" />{text.cancel}</Button>}<Button type="submit" size="sm" disabled={loading || !valid || !authentication.credential} className="gap-2">{loading ? <LoaderCircle className="size-3.5 animate-spin" /> : <Play className="size-3.5" />}{loading ? guide.running : guide.run}</Button></div>
      </div>
      {!valid && <p role="alert" className="text-sm text-destructive">{text.errors.InvalidRequest}</p>}
    </form>
    }
    request={<div className="space-y-6">
      <p className="text-[15px] leading-8 text-muted-foreground">{model.operationId === "responses-create" ? guide.responsesGuide : guide.chatCompletionsGuide}</p>
<div className="rounded-lg border border-border px-4 py-3"><span className="mr-3 text-sm font-bold text-primary">POST</span><code className="break-all text-sm">{endpoint}</code></div>
        {!gatewayOrigin && <p className="text-sm text-amber-700">{guide.notConfigured}</p>}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-sm font-semibold">{language === "json" ? guide.json : guide.code}</p>
          <Select value={language} onValueChange={(value) => { if (value === "json" || INTEGRATION_LANGUAGES.includes(value as IntegrationLanguage)) setLanguage(value as IntegrationLanguage | "json"); }}><SelectTrigger className="w-48 bg-white text-sm" aria-label={guide.language}><SelectValue /></SelectTrigger><SelectContent><SelectItem value="json">{guide.json}</SelectItem>{INTEGRATION_LANGUAGES.map((item) => <SelectItem key={item} value={item}>{languageNames[item]}</SelectItem>)}</SelectContent></Select>
        </div>
        {language !== "json" && <div className="space-y-1 text-sm leading-6 text-muted-foreground"><p>{guide.keySetup}</p><p>{runtimes[language]}</p>{input.stream && <p>{guide.streamCodeNotice}</p>}</div>}
        <CodeBlock key={`${language}-${model.id}-${input.maxOutputTokens}-${input.stream}`} code={requestCode} title={language === "json" ? guide.json : languageNames[language]} copyLabel={language === "json" ? guide.copyJson : guide.copyCode} dictionary={dictionary} />
        {language === "json" && <CodeBlock code={JSON.stringify(getTextGenerationHeaders(input.stream), null, 2)} title={guide.headers} copyLabel={guide.copyJson} dictionary={dictionary} />}
        <p className="text-sm leading-6 text-muted-foreground">{guide.previewNote}</p>
    </div>}
    schema={<div className="space-y-6">
      <p className="text-sm leading-6 text-muted-foreground">{guide.schemaNotice}{input.stream && <> {guide.sseSchemaNotice}</>}</p>
        <ApiSchemaReference locale={locale} schema={requestSchema} title={guide.requestSchema} /><ApiSchemaReference key={`${model.id}-${model.operationId}-${input.stream}`} locale={locale} schema={responseSchema} title={`${guide.responseSchema} · ${contentType}`} />
    </div>}
    response={<div className="space-y-6" aria-busy={loading}>
      <p className="text-sm leading-6 text-muted-foreground">{guide.requestNotice}</p>
        {failure && <div role="alert" className="space-y-2 rounded-xl border border-destructive/20 bg-destructive/4 p-4 text-sm leading-6 text-destructive"><p>{text.errors[failure.error.code]}</p>{failure.retryAfterSeconds !== undefined && <p>{text.retryAfter.replace("{count}", number.format(failure.retryAfterSeconds))}</p>}{failure.requestId && <p className="break-all text-sm">{text.requestId}: {failure.requestId}</p>}</div>}
        {result ? <>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm text-muted-foreground"><span className="font-mono">{contentType}</span><span>{result.model}</span><span>{(result.durationMs / 1000).toFixed(1)} s</span>{result.usage && <><span>{text.inputTokens}: {number.format(result.usage.inputTokens)} {text.tokens}</span><span>{text.outputTokenUsage}: {number.format(result.usage.outputTokens)} {text.tokens}</span></>}</div>
          <CodeBlock code={formatReceivedBody(result.rawResponse, input.stream)} title={input.stream ? guide.rawEvents : guide.rawJson} copyLabel={guide.copyResponse} dictionary={dictionary} />
          {loading && <p role="status" className="flex items-center gap-2 text-sm text-primary"><LoaderCircle className="size-3.5 animate-spin" />{guide.running}</p>}
          <details className="rounded-xl border border-border px-4 py-3"><summary className="text-sm font-semibold">{guide.generatedText}</summary><div className="mt-3 whitespace-pre-wrap text-sm leading-7">{result.text}</div></details>
          {result.requestId && <p className="break-all font-mono text-sm text-muted-foreground">{text.requestId}: {result.requestId}</p>}
          {["length", "incomplete"].includes(result.finishReason ?? "") && <p className="text-sm text-amber-700">{text.truncated}</p>}
        </> : !failure && <div className="flex min-h-36 items-center justify-center gap-2 rounded-xl border border-dashed border-border px-5 text-center text-sm leading-6 text-muted-foreground">{loading && <LoaderCircle className="size-4 animate-spin" />}{loading ? guide.waiting : cancelled ? text.cancelNotice : guide.emptyResponse}</div>}
    </div>}
  />;
}
