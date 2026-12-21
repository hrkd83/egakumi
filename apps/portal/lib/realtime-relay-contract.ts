import { timingSafeEqual } from "node:crypto";
import { z } from "zod";
import type { GatewayActor } from "./api-auth/gateway-credential.ts";
import type { RealtimeModel } from "./model-types.ts";
import { realtimeInputSchema } from "./realtime-request.ts";
import { subscriptionKeySchema, tryAuthenticationFields } from "./api-auth/try-credential.ts";
import type { PortalBearer } from "./api-auth/service.ts";
import { MAX_RUNTIME_STRING_CHARACTERS } from "./model-runtime-limits.ts";

/** 公開する双方向接続はこのパスだけです。URLへキーや本人情報は含めません。 */
export const REALTIME_RELAY_PATH = "/api/models/realtime/socket";
/** 認可済みの接続情報です。この値はloopback内だけで使い、ブラウザーへ送信しません。 */
export type RealtimeRelayContext = { actor: GatewayActor; model: RealtimeModel; gatewayOrigin: string; portalOrigin: string } & (
  | { bearer: PortalBearer; authentication?: "bearer" }
  | { bearer?: never; authentication: "subscription"; actor: GatewayActor & { sessionId: string } }
);
/** ブラウザーは接続開始時だけ試用するモデルを選べます。任意URLや上流イベントを指定できません。 */
const relayStart = realtimeInputSchema.extend({ type: z.literal("start"), sdp: z.string().min(20).max(MAX_RUNTIME_STRING_CHARACTERS).optional() });
/** 購読キーは同一オリジンの開始フレームにだけ許可します。 */
export const realtimeRelayStartSchema = z.discriminatedUnion("authentication", [
  relayStart.extend({ authentication: z.literal("bearer") }),
  relayStart.extend({ authentication: z.literal("subscription"), subscriptionKey: subscriptionKeySchema }),
]);
/** loopback の本人確認には購読キーを渡しません。 */
export const realtimeRelayAuthorizationSchema = relayStart.extend(tryAuthenticationFields);

/** 内部認可口の証明を定時間で照合し、未設定・長さ違い・推測値を拒否します。 */
export function verifyRealtimeInternalProof(expected: string | undefined, actual: string | null | undefined): boolean {
  if (!expected || !/^[a-f0-9]{64}$/.test(expected) || !actual || !/^[a-f0-9]{64}$/.test(actual)) return false;
  return timingSafeEqual(Buffer.from(expected), Buffer.from(actual));
}
