"use client";

import Link from "next/link";
import { ArrowRight, AudioLines, GitBranch, ImageIcon, Layers3, ListOrdered, Play, Radio, Sparkles, type LucideIcon } from "lucide-react";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { usePortalStore } from "@/components/portal-store-provider";
import { ProviderMark } from "@/components/provider-mark";
import { groupTextModels } from "@/lib/text-model-choices";
import { groupRealtimeSeries } from "@/lib/realtime-series";
import type { EmbeddingModel, ImageGenerationModel, ModelCategory, ModelCategoryId, ModelOperation, RealtimeModel, SpeechModel, TextGenerationModel } from "@/lib/model-types";
import type { Dictionary } from "@/lib/i18n/dictionaries";
import type { Locale } from "@/lib/i18n/config";

/** 機能タブを識別するアイコンです。 */
const categoryIcons: Record<ModelCategoryId, LucideIcon> = {
  text: Sparkles, embeddings: Layers3, image: ImageIcon, speech: AudioLines,
  realtime: Radio, rerank: ListOrdered, decision: GitBranch,
};

/** 提供元または音声シリーズのカードにまとめる公開情報です。 */
type ProviderGroup = { id: string; providerId: string; name: string; models: string[]; operations: ModelOperation[]; description?: string };

/** 個別モデルのカードを量産せず、現在のタブの提供元ごとに集約します。 */
function groupProviders(category: ModelCategory, textModels: TextGenerationModel[]): ProviderGroup[] {
  const groups = new Map<string, ProviderGroup>();
  if (category.id === "text") {
    for (const choice of groupTextModels(textModels)) {
      const model = choice.variants[0];
      const group = groups.get(model.providerId) ?? { id: model.providerId, providerId: model.providerId, name: model.provider, models: [], operations: [] };
      group.models.push(choice.label);
      groups.set(group.id, group);
    }
  } else {
    for (const operation of category.operations) {
      const group = groups.get(operation.providerId) ?? { id: operation.providerId, providerId: operation.providerId, name: operation.provider, models: [], operations: [] };
      group.models = [...new Set([...group.models, ...operation.models])];
      group.operations.push(operation);
      groups.set(group.id, group);
    }
  }
  // 音声の表示はAzure AI Speechを先頭にし、ほかの機能は既存の提供順を保ちます。
  const preferredProvider = category.id === "speech" ? "azure-ai-speech" : "openai";
  const ordered = [...groups.values()].sort((left, right) => Number(right.id === preferredProvider) - Number(left.id === preferredProvider));
  if (category.id === "speech") {
    const operationOrder = ["stt", "tts"];
    for (const group of ordered) group.operations.sort((left, right) => operationOrder.indexOf(left.operationId) - operationOrder.indexOf(right.operationId));
  }
  return ordered;
}

/** 用途と提供元・音声シリーズから、使い方ガイド・API仕様の専用ページへ案内します。 */
export function ModelGateway({ categories, models, realtimeModels, dictionary, locale }: { categories: ModelCategory[]; models: TextGenerationModel[]; embeddingModels: EmbeddingModel[]; imageModels: ImageGenerationModel[]; speechModels: SpeechModel[]; realtimeModels: RealtimeModel[]; dictionary: Dictionary; locale: Locale; gatewayOrigin: string | null }) {
  const text = dictionary.modelGateway;
  const categoryId = usePortalStore((state) => state.modelCategory);
  const setCategory = usePortalStore((state) => state.setModelCategory);
  const category = categories.find((item) => item.id === categoryId) ?? categories[0];

  return (
    <div className="mx-auto w-full min-w-0 max-w-[1400px]">
      <section className="mb-7 rounded-2xl border border-[#cbded8] bg-linear-to-br from-[#e8f4ef] via-[#f0f7f4] to-card px-5 py-6 sm:px-8 sm:py-8">
        <div className="max-w-2xl">
          <h1 className="text-[32px] leading-tight font-semibold tracking-[-.045em] text-[#113a34] sm:text-[42px]">Model Gateway</h1>
          <p className="mt-2 max-w-prose text-sm leading-7 text-muted-foreground">{text.description}</p>
        </div>
      </section>

      <Tabs value={category.id} onValueChange={(value) => { if (categories.some((item) => item.id === value)) setCategory(value as ModelCategoryId); }} className="gap-0">
        <div className="mb-7 border-b border-border pb-1">
          <TabsList variant="line" aria-label="Model Gateway" className="h-auto w-full flex-wrap justify-start gap-x-2 gap-y-2 p-0 group-data-horizontal/tabs:h-auto">
            {categories.map((item) => { const Icon = categoryIcons[item.id]; return <TabsTrigger key={item.id} value={item.id} className="h-11 flex-none gap-2 px-2 text-sm data-active:text-primary after:bg-primary"><Icon className="size-4" />{text.categories[item.id]}</TabsTrigger>; })}
          </TabsList>
        </div>
        {categories.map((item) => {
          const providers: ProviderGroup[] = item.id === "realtime"
            ? groupRealtimeSeries(realtimeModels).map((series) => ({
              id: series.id, providerId: series.providerId, name: series.label,
              models: [...new Set(series.models.map((model) => model.modelId))], operations: [],
              description: text.realtimeSeriesDescriptions[series.id],
            }))
            : groupProviders(item, models);
          return <TabsContent key={item.id} value={item.id} className="mt-0 w-full min-w-0">
            <div className="mb-6 flex items-center justify-between gap-4"><p className="text-sm leading-6 text-muted-foreground">{text.descriptions[item.id]}</p><span className="shrink-0 text-sm text-muted-foreground">{providers.length} {item.id === "realtime" ? text.series : text.providers}</span></div>
            <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
              {providers.map((provider) => <article key={provider.id} className="catalog-card group relative flex min-w-0 flex-col rounded-2xl border border-border bg-white p-5 text-left">
                <div className="flex items-center gap-3">
                  <ProviderMark providerId={provider.providerId} className="size-12 rounded-xl" />
                  <div className="min-w-0">
                    <h2 className="text-lg font-semibold tracking-tight"><Link href={`/${locale}/models/${item.id}/${provider.id}`} className="after:absolute after:inset-0 after:rounded-2xl focus-visible:outline-0 focus-visible:after:outline-2 focus-visible:after:outline-offset-2 focus-visible:after:outline-primary">{provider.name}</Link></h2>
                    <p className="text-sm text-muted-foreground">{provider.models.length ? `${provider.models.length} ${text.models}` : `${provider.operations.length} ${text.operations}`}</p>
                  </div>
                </div>
                {provider.description && <p className="mt-2 text-sm leading-7 text-muted-foreground">{provider.description}</p>}
                <div className="mb-5 mt-4 flex flex-wrap gap-1.5">{provider.models.slice(0, 3).map((name) => <span key={name} className="max-w-full truncate rounded-md bg-background px-2 py-1 font-mono text-sm text-muted-foreground">{name}</span>)}{item.id === "speech" && !provider.models.length && provider.operations.map((operation) => <span key={operation.operationId} className="rounded-md bg-background px-2 py-1 font-mono text-sm text-muted-foreground">{operation.operationId.toUpperCase()}</span>)}{provider.models.length > 3 && <span className="px-1 py-1 text-sm text-muted-foreground">{text.moreModels.replace("{count}", String(provider.models.length - 3))}</span>}</div>
                <div className="mt-auto flex items-center justify-between gap-2 border-t border-border/70 pt-3">
                  <span aria-hidden="true" className="flex items-center gap-1.5 text-sm font-medium text-muted-foreground">{dictionary.common.docs}<ArrowRight className="size-3.5" /></span>
                  <Link href={`/${locale}/models/${item.id}/${provider.id}#try`} className="relative inline-flex min-h-9 items-center gap-1.5 rounded-lg bg-accent px-3 text-sm font-semibold text-primary hover:bg-primary hover:text-white focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary"><Play className="size-3.5" aria-hidden="true" />{text.tryModel}<span className="sr-only"> · {provider.name}</span></Link>
                </div>
              </article>)}
            </div>
          </TabsContent>;
        })}
      </Tabs>

    </div>
  );
}
