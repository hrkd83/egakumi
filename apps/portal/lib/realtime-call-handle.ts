import "server-only";

import { z } from "zod";

/** 通話停止用の状態です。Entra では API 接続の世代、購読では同じセッションとキーに束縛して封印します。 */
export const realtimeCallSchema = z.strictObject({
  version: z.literal(2), modelId: z.string().min(1).max(200),
  callId: z.string().regex(/^[A-Za-z0-9_-]{1,160}$/),
  ticket: z.string().regex(/^[A-Za-z0-9_.-]{1,4096}$/), expiresAt: z.number().int().positive(),
});

export type RealtimeCall = z.infer<typeof realtimeCallSchema>;
