/** 画像生成パネルとコード例で利用できる公開操作です。各操作の配備名はFoundryの能力表から取得します。 */
export const imageGenerationRoutes = [
  { apiId: "openai-images-v1", operationId: "image-generate", providerId: "openai", provider: "OpenAI", path: "/models/openai-images/v1/generations" },
  { apiId: "blackforest-images-v1", operationId: "flux2-flex-generate", providerId: "black-forest-labs", provider: "Black Forest Labs", path: "/models/blackforestlabs/v1/flux-2-flex/generations" },
  { apiId: "blackforest-images-v1", operationId: "flux2-pro-generate", providerId: "black-forest-labs", provider: "Black Forest Labs", path: "/models/blackforestlabs/v1/flux-2-pro/generations" },
] as const;

/** 画像生成で利用するAPIと操作の組合せです。 */
export type ImageGenerationRoute = typeof imageGenerationRoutes[number];

/** 実行時とコード例で同じ照合を行い、別の操作や画像編集用パスへの送信を防ぎます。 */
export function isImageGenerationRoute(model: Pick<ImageGenerationRoute, "apiId" | "operationId"> & { path: string }): boolean {
  return imageGenerationRoutes.some(({ apiId, operationId, path }) =>
    model.apiId === apiId && model.operationId === operationId && model.path === path);
}
