import type { EmbeddingModel } from "../../lib/model-types.ts";

/** 通信を行わない検証用の公開モデル情報です。秘密値は含みません。 */
export const smallEmbedding: EmbeddingModel = { id: "text-embedding-3-small", label: "text-embedding-3-small", providerId: "openai", provider: "OpenAI", apiId: "openai-embeddings-v1", operationId: "embeddings", path: "/models/openai-embeddings/v1/embeddings", maxRequestBytes: 262_144, maxInputs: 16, inputTypes: [], embeddingDimensions: { default: 1536, maximum: 1536 } };
/** large固有の既定次元と上限を検証するモデルです。 */
export const largeEmbedding: EmbeddingModel = { ...smallEmbedding, id: "text-embedding-3-large", label: "text-embedding-3-large", embeddingDimensions: { default: 3072, maximum: 3072 } };
/** 実際のAzure配備名とAPI制約に合わせたCohereモデルです。 */
export const cohereEmbedding: EmbeddingModel = { id: "Cohere-Embed-V5-Fast", label: "Cohere-Embed-V5-Fast", providerId: "cohere", provider: "Cohere", apiId: "cohere-inference-v1", operationId: "cohere-embeddings", path: "/models/cohere/v1/embed", maxRequestBytes: 262_144, maxInputs: 16, inputTypes: ["search_document", "search_query", "classification", "clustering"], embeddingDimensions: { default: 2048, maximum: 2048, allowed: [256, 512, 768, 1024, 1536, 2048] } };
