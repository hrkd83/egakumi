import { z } from "zod";
import type { EmbeddingModel, ImageGenerationModel, TextGenerationModel } from "./model-types.ts";

// Portalの入力欄・送信例・実行処理が使う仕様です。モデルの掲載可否は能力表と配備結果が決めます。
const maxTokensChatModels = new Set(["DeepSeek-V4-Flash", "DeepSeek-V4-Pro", "Mistral-Large-3", "grok-4.7"]);

/** 同じ配備名でも、選んだ操作に合う出力トークンの項目名を返します。 */
export function textOutputTokenParameter(operation: TextGenerationModel["operationId"], model: string): TextGenerationModel["outputTokenParameter"] {
  if (operation === "responses-create") return "max_output_tokens";
  return maxTokensChatModels.has(model) ? "max_tokens" : "max_completion_tokens";
}

const dimensions = z.object({
  default: z.number().int().positive(),
  maximum: z.number().int().positive(),
  allowed: z.array(z.number().int().positive()).min(1).optional(),
}).strict().refine((value) => value.default <= value.maximum && (!value.allowed ||
  (new Set(value.allowed).size === value.allowed.length && value.allowed.includes(value.default) &&
   value.allowed.includes(value.maximum) && value.allowed.every((item) => item <= value.maximum))));
const embedV5 = { default: 2048, maximum: 2048, allowed: [256, 512, 768, 1024, 1536, 2048] };
const embeddingOptions = {
  openai: {
    "text-embedding-3-small": { default: 1536, maximum: 1536 },
    "text-embedding-3-large": { default: 3072, maximum: 3072 },
  },
  cohere: {
    "Cohere-Embed-V5-Fast": embedV5,
    "Cohere-Embed-V5-Pro": embedV5,
  },
};

/** 既定の次元数と選択範囲を検査し、未定義のモデルには値を推測しません。 */
export function embeddingDimensionsFor(provider: EmbeddingModel["providerId"], model: string): EmbeddingModel["embeddingDimensions"] {
  const options: Record<string, EmbeddingModel["embeddingDimensions"]> = embeddingOptions[provider];
  if (!Object.hasOwn(options, model)) throw new Error("Embedding dimension contract is missing");
  const value = dimensions.parse(options[model]);
  if (provider === "cohere" && !value.allowed) throw new Error("Cohere dimension choices are missing");
  return value;
}

const restrictedQualityModels = new Set(["gpt-image-2.6-flare", "gpt-image-2.6-sunburst"]);

/** 品質指定を列挙で制限するモデルと、入力例だけを表示するモデルを区別します。 */
export function imageQualityOptions(provider: ImageGenerationModel["providerId"], model: string): Pick<ImageGenerationModel, "qualities" | "qualityRestricted"> {
  if (provider !== "openai") return { qualities: [], qualityRestricted: false };
  const qualityRestricted = restrictedQualityModels.has(model);
  const qualities = qualityRestricted || model.startsWith("gpt-image-2.5")
    ? ["auto", "low", "medium", "high", "xhigh", "max"] : ["low", "medium", "high"];
  return { qualities, qualityRestricted };
}
