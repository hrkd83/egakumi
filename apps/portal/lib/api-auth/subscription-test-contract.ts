import { z } from "zod";

/** 接続確認に使う操作だけを選択します。宛先やリクエスト本文はサーバーで決定します。 */
export const subscriptionTestInputSchema = z.strictObject({
  target: z.enum(["responses", "graph"]),
});

export type SubscriptionTestTarget = z.infer<typeof subscriptionTestInputSchema>["target"];

/** キーや上流本文を含まない、接続確認の結果です。 */
export const subscriptionTestResultSchema = z.strictObject({
  status: z.enum(["connected", "sign_in_required", "rejected", "rate_limited", "unavailable", "invalid", "portal_sign_in_required"]),
  upstreamStatus: z.number().int().min(100).max(599).optional(),
});

export type SubscriptionTestResult = z.infer<typeof subscriptionTestResultSchema>;
