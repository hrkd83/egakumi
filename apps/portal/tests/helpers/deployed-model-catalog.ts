let sequence = 0;

/** サーバー側モジュールの読込中だけ合成配備を指定し、元の環境変数を復元します。 */
export async function withModelAvailability<T>(availability: unknown, load: () => Promise<T>): Promise<T> {
  const original = process.env.PORTAL_MODEL_AVAILABILITY;
  try {
    if (availability === undefined) delete process.env.PORTAL_MODEL_AVAILABILITY;
    else process.env.PORTAL_MODEL_AVAILABILITY = JSON.stringify(availability);
    return await load();
  } finally {
    if (original === undefined) delete process.env.PORTAL_MODEL_AVAILABILITY;
    else process.env.PORTAL_MODEL_AVAILABILITY = original;
  }
}

/** モジュールのキャッシュを共有せずに配備ごとのカタログを取得します。 */
export function loadDeployedCatalog(availability?: unknown) {
  const source = new URL(`../../lib/model-catalog.ts?fixture=${++sequence}`, import.meta.url);
  return withModelAvailability(availability, () => import(source.href) as Promise<typeof import("../../lib/model-catalog.ts")>);
}

/** 同じ配備を二つの方式で公開した場合の、実環境から独立した合成設定です。 */
export const textAvailability = {
  schemaVersion: 1, apis: { "openai-inference-v1": {
    "chat-completions": ["gpt-6.3-astra"], "responses-create": ["gpt-6.3-astra"],
  } },
  responses: [{ name: "gpt-6.3-astra", model: "gpt-6.3-astra", version: "test", maxOutputTokens: 512 }],
};
