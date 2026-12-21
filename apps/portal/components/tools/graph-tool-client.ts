import {
  GRAPH_FLOW_HEADER, graphToolCompleteSchema, graphToolErrorSchema, graphToolPendingSchema, graphToolSignInSchema,
  type GraphToolFailure, type GraphToolResult,
} from "../../lib/graph-tool-contracts.ts";
import { tryRequestHeaders, type TryCredential } from "../../lib/api-auth/try-credential.ts";

/** 画面に公開できる、固定コードのGraph試用エラーです。 */
export class GraphToolResponseError extends Error {
  readonly failure: GraphToolFailure;
  constructor(failure: GraphToolFailure) { super(failure.error.code); this.name = "GraphToolResponseError"; this.failure = failure; }
}

/** キーを選んだときだけ同一Portalに専用ヘッダーを送り、本人確認の案内は固定Gatewayだけ許可します。 */
export async function executeGraphTool(credential: TryCredential, signal: AbortSignal, gatewayOrigin?: string,
  flowId?: string | null): Promise<GraphToolResult> {
  let response: Response;
  try {
    response = await fetch("/api/tools/graph/profile", {
      method: "POST", credentials: "same-origin", cache: "no-store", redirect: "error",
      headers: tryRequestHeaders(credential, { "Content-Type": "application/json",
        ...(credential.authentication === "subscription" && flowId ? { [GRAPH_FLOW_HEADER]: flowId } : {}) }),
      body: JSON.stringify({ authentication: credential.authentication }), signal: AbortSignal.any([signal, AbortSignal.timeout(45_000)]),
    });
  } catch (error) {
    if (signal.aborted) throw error;
    throw new GraphToolResponseError({ error: { code: "GatewayUnavailable" } });
  }
  const raw: unknown = await response.json().catch(() => null);
  if (response.status === 200) {
    const parsed = graphToolCompleteSchema.safeParse(raw);
    if (parsed.success) return parsed.data;
  }
  if (credential.authentication === "subscription") {
    if (response.status === 409) {
      const parsed = graphToolSignInSchema.safeParse(raw);
      if (parsed.success && new URL(parsed.data.connection.loginUrl).origin === gatewayOrigin &&
        parsed.data.connection.expiresAt > Date.now()) return parsed.data;
    }
    if (response.status === 202 && flowId && graphToolPendingSchema.safeParse(raw).success) return { status: "pending" };
  }
  const parsed = graphToolErrorSchema.safeParse(raw);
  throw new GraphToolResponseError(parsed.success ? parsed.data : { error: { code: response.status === 401 ? "AuthenticationRequired" : "GatewayResponseInvalid" } });
}
