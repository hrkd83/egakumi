import { z } from "zod";

const flowIdSchema = z.string().regex(/^[A-Za-z0-9_-]{43}$/);

/** 接続確認に使う操作だけを選択します。宛先やリクエスト本文はサーバーで決定します。 */
export const subscriptionTestInputSchema = z.union([
  z.strictObject({ target: z.enum(["responses", "graph"]) }),
  z.strictObject({ target: z.literal("graph"), action: z.literal("resume"), flowId: flowIdSchema }),
]);

export type SubscriptionTestTarget = z.infer<typeof subscriptionTestInputSchema>["target"];

/** 本人接続中に元タブへ渡せる案内です。Graph試用と単発の接続テストで共有します。 */
export const connectionSchema = z.strictObject({
  flowId: flowIdSchema,
  expiresAt: z.number().int().positive(),
  loginUrl: z.string().refine((value) => {
    try {
      const url = new URL(value);
      return url.href === value && url.protocol === "https:" && !url.username && !url.password && !url.search &&
        url.pathname === "/auth/connections/browser/launch" && /^#transactionId=[a-f0-9]{64}&launch=[a-f0-9]{64}$/.test(url.hash);
    } catch { return false; }
  }),
});

/** サーバーでGatewayの宛先と本人を確認した、短命のブラウザー用ログイン案内です。 */
export type SubscriptionTestConnection = z.infer<typeof connectionSchema>;

/** キーや上流本文を含まない、接続確認の結果です。 */
export const subscriptionTestResultSchema = z.strictObject({
  status: z.enum(["connected", "sign_in_required", "pending", "expired", "identity_mismatch", "rejected",
    "rate_limited", "unavailable", "invalid", "portal_sign_in_required"]),
  upstreamStatus: z.number().int().min(100).max(599).optional(),
  connection: connectionSchema.optional(),
  retryable: z.literal(true).optional(),
}).refine((result) => !result.connection || (result.status === "sign_in_required" && result.upstreamStatus === 409))
  .refine((result) => !result.retryable || result.status === "rate_limited" || result.status === "unavailable");

export type SubscriptionTestResult = z.infer<typeof subscriptionTestResultSchema>;

/** 画面には結果と、そのHTTP状態を返した接続先だけを渡します。 */
export type SubscriptionTestDisplayResult = {
  status: SubscriptionTestResult["status"] | "timeout" | "network";
  portalStatus?: number;
  upstreamStatus?: number;
  connection?: SubscriptionTestConnection;
  retryable?: true;
};

/** Portalへの要求の失敗と、Portalが中継したGatewayの応答を区別します。 */
export async function readSubscriptionTestResponse(response: Response): Promise<SubscriptionTestDisplayResult> {
  if (response.status === 504) return { status: "timeout", portalStatus: 504 };

  const parsed = subscriptionTestResultSchema.safeParse(await response.json().catch(() => null));
  if (!response.ok) {
    const status = parsed.success ? parsed.data.status : "unavailable";
    return {
      status: status === "portal_sign_in_required" || status === "invalid" ||
        status === "expired" || status === "identity_mismatch" ? status : "unavailable",
      portalStatus: response.status,
    };
  }
  if (!parsed.success) return { status: "unavailable" };
  if (parsed.data.connection && parsed.data.connection.expiresAt <= Date.now()) return { status: "expired" };
  if (parsed.data.upstreamStatus === 504) return { ...parsed.data, status: "timeout" };
  return parsed.data;
}

/** 認証待ちと再試行可能な通信障害の間だけ、元タブで取引を継続します。 */
export function nextSubscriptionConnection(
  current: SubscriptionTestConnection | null, result: SubscriptionTestDisplayResult,
): SubscriptionTestConnection | null {
  if (result.connection) return result.connection;
  if (result.status === "pending" || result.status === "network" || result.retryable ||
    (result.status === "timeout" && result.portalStatus === 504)) return current;
  return null;
}
