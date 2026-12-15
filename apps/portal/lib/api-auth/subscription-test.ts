import "server-only";
import { z } from "zod";
import { GRAPH_TOOL_PATH } from "../graph-tool-contracts.ts";
import { getTextGenerationModels } from "../model-catalog.ts";
import { buildTextGenerationRequest, getTextGenerationEndpoint } from "../model-integration.ts";
import { getPublicModelGatewayOrigin } from "../model-public-config.ts";
import { getMinimumTextOutputTokens } from "../model-request.ts";
import { isAllowedPortalQuery } from "../portal-query.ts";
import { readLimitedAuthBody } from "./settings.ts";
import { subscriptionTestInputSchema, type SubscriptionTestResult, type SubscriptionTestTarget } from "./subscription-test-contract.ts";

/** 本人のサインインと、構築済みGatewayへの接続を試験できる境界です。 */
type Dependencies = {
  signedIn: () => Promise<boolean>;
  readPortalOrigin: () => string;
  environment?: Readonly<Record<string, string | undefined>>;
  fetch?: typeof fetch;
};

const connectionRequired = z.object({ error: z.object({ code: z.literal("ConnectionRequired") }) });
const resultHeaders = { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff" };

function result(status: SubscriptionTestResult["status"], httpStatus: number, upstreamStatus?: number): Response {
  return Response.json({ status, upstreamStatus }, { status: httpStatus, headers: resultHeaders });
}

/** 更新・ログインを行わず、選択されたAPIに1回の固定リクエストを組み立てます。 */
function probeRequest(target: SubscriptionTestTarget, origin: string, headers: Headers, signal: AbortSignal): Request {
  const options: RequestInit = { headers, redirect: "error", credentials: "omit", cache: "no-store", signal };
  if (target === "graph") return new Request(new URL(GRAPH_TOOL_PATH, origin), options);

  const model = getTextGenerationModels().find((item) => item.operationId === "responses-create");
  if (!model) throw new Error("Responses unavailable");
  const body = buildTextGenerationRequest(model, {
    message: "Reply with OK.", stream: false,
    maxOutputTokens: model.maxOutputTokens === null ? null : getMinimumTextOutputTokens(model),
  });
  headers.set("Content-Type", "application/json");
  return new Request(getTextGenerationEndpoint(model, origin), { ...options, method: "POST", body: JSON.stringify(body) });
}

/** 入力された購読キーだけで接続を確認し、上流の本文・認証案内・ヘッダーは公開しません。 */
export async function handleSubscriptionTest(request: Request, dependencies: Dependencies): Promise<Response> {
  try {
    const site = request.headers.get("sec-fetch-site");
    if (request.method !== "POST" || request.headers.get("origin") !== dependencies.readPortalOrigin() ||
        (site !== null && site !== "same-origin")) return result("invalid", 403);
    if (!await dependencies.signedIn()) return result("portal_sign_in_required", 401);
    if (!isAllowedPortalQuery(request) || request.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase() !== "application/json") {
      return result("invalid", 400);
    }
    const key = request.headers.get("api-key");
    if (!key) return result("invalid", 400);
    let target: SubscriptionTestTarget;
    try {
      const data = await readLimitedAuthBody(request.body, 256, AbortSignal.any([request.signal, AbortSignal.timeout(10_000)]));
      target = subscriptionTestInputSchema.parse(JSON.parse(data)).target;
    } catch { return result("invalid", 400); }

    const environment = dependencies.environment ?? process.env;
    const origin = getPublicModelGatewayOrigin(environment);
    if (!origin) return result("unavailable", 503);
    const keyHeader = environment.PORTAL_GATEWAY_KEY_HEADER ?? "api-key";
    const headers = new Headers({ Accept: "application/json" });
    headers.set(keyHeader, key);
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(90_000)]);
    const upstream = await (dependencies.fetch ?? fetch)(probeRequest(target, origin, headers, signal));
    try {
      const status = upstream.status;
      if (status === 200) return result("connected", 200, status);
      if (target === "graph" && status === 409) {
        try {
          const details = await readLimitedAuthBody(upstream.body, 32_768, signal);
          if (connectionRequired.safeParse(JSON.parse(details)).success) return result("sign_in_required", 200, status);
        } catch { /* 未知の応答やキャンセルは本人接続の確認済みにしません。 */ }
      }
      if (status === 401 || status === 403) return result("rejected", 200, status);
      if (status === 429) return result("rate_limited", 200, status);
      return result("unavailable", 200, status);
    } finally { await upstream.body?.cancel().catch(() => undefined); }
  } catch { return result("unavailable", 503); }
}
