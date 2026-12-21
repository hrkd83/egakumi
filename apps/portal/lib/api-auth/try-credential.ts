import { z } from "zod";

/** 操作の本文には方式だけを含め、手入力したキーは同一オリジンの要求ヘッダーに分離します。 */
export const tryAuthenticationFields = { authentication: z.enum(["bearer", "subscription"]) };
export const tryCredentialSchema = z.strictObject(tryAuthenticationFields);
export type TryAuthentication = z.infer<typeof tryCredentialSchema>["authentication"];

/** 空白や重複ヘッダーを受け付けず、キーの有効性・購読範囲はGatewayで判定します。 */
export const subscriptionKeySchema = z.string().min(1).max(1024).regex(/^[\x21-\x2b\x2d-\x7e]+$/);

/** 試用中の画面でのみ扱う入力です。Bearerの実値はサーバーに留めます。 */
export type TryCredential = { authentication: "bearer" } | { authentication: "subscription"; subscriptionKey: string };

/** 固定のPortal APIに送るヘッダーを生成します。API用のBearerはブラウザーから送りません。 */
export function tryRequestHeaders(credential: TryCredential, extra: Record<string, string> = {}): Record<string, string> {
  return credential.authentication === "subscription"
    ? { ...extra, "api-key": subscriptionKeySchema.parse(credential.subscriptionKey) }
    : { ...extra };
}

/** JSON試用で秘密を本文・URLに混ぜず、リダイレクト先への転送を禁止します。 */
export function tryJsonRequest(credential: TryCredential, input: object, signal?: AbortSignal): RequestInit {
  return {
    method: "POST", credentials: "same-origin", cache: "no-store", redirect: "error", signal,
    headers: tryRequestHeaders(credential, { "Content-Type": "application/json" }),
    body: JSON.stringify({ ...input, authentication: credential.authentication }),
  };
}
