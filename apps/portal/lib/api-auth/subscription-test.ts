import "server-only";
import { getTextGenerationModels } from "../model-catalog.ts";
import { buildTextGenerationRequest, getTextGenerationEndpoint } from "../model-integration.ts";
import { getPublicModelGatewayOrigin } from "../model-public-config.ts";
import { getMinimumTextOutputTokens } from "../model-request.ts";
import { isAllowedPortalQuery } from "../portal-query.ts";
import { ApiAuthenticationError, readLimitedAuthBody } from "./settings.ts";
import type { ApiAuthSession } from "./session.ts";
import { beginSubscriptionGraph, pollSubscriptionGraph, resumeSubscriptionGraph, type SubscriptionGraphGateway } from "./subscription-graph-gateway.ts";
import type { getSubscriptionGraphStore } from "./subscription-graph-store.ts";
import { subscriptionTestInputSchema, type SubscriptionTestResult } from "./subscription-test-contract.ts";

type GraphStore = Pick<Awaited<ReturnType<typeof getSubscriptionGraphStore>>, "create" | "claim" | "release" | "consume">;

/** 本人のサインインと、構築済みGatewayへの接続を試験できる境界です。 */
type Dependencies = {
  session: () => Promise<ApiAuthSession | null>;
  graphStore: () => GraphStore;
  readPortalOrigin: () => string;
  environment?: Readonly<Record<string, string | undefined>>;
  fetch?: typeof fetch;
};

const resultHeaders = { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff" };

function result(data: SubscriptionTestResult, httpStatus = 200): Response {
  return Response.json(data, { status: httpStatus, headers: resultHeaders });
}

/** Responsesの接続テスト用に、カタログのモデルへ短い固定入力を送ります。 */
function responsesRequest(origin: string, headers: Headers, signal: AbortSignal): Request {
  const options: RequestInit = { headers, redirect: "error", credentials: "omit", cache: "no-store", signal };
  const model = getTextGenerationModels().find((item) => item.operationId === "responses-create");
  if (!model) throw new Error("Responses unavailable");
  const body = buildTextGenerationRequest(model, {
    message: "Reply with OK.", stream: false,
    maxOutputTokens: model.maxOutputTokens === null ? null : getMinimumTextOutputTokens(model),
  });
  headers.set("Content-Type", "application/json");
  return new Request(getTextGenerationEndpoint(model, origin), { ...options, method: "POST", body: JSON.stringify(body) });
}

/** 取引を本人に結び付けて保存してから、ブラウザーに必要な開始リンクだけを返します。 */
async function beginGraph(gateway: SubscriptionGraphGateway, session: ApiAuthSession, getStore: Dependencies["graphStore"]): Promise<Response> {
  const probe = await beginSubscriptionGraph(gateway, session);
  if (probe.status === "sign_in_required" && probe.challenge) {
    const { challenge } = probe;
    const flowId = await getStore().create(session, gateway.key, challenge);
    return result({ status: "sign_in_required", upstreamStatus: 409,
      connection: { flowId, loginUrl: challenge.loginUrl, expiresAt: challenge.expiresAt } });
  }
  return result({ status: probe.status, upstreamStatus: probe.upstreamStatus });
}

/** 同じ本人と購読キーで取引を照会し、本人確認が完了したGETを一度だけ再開します。 */
async function resumeGraph(gateway: SubscriptionGraphGateway, session: ApiAuthSession, store: GraphStore, flowId: string): Promise<Response> {
  const flow = await store.claim(session, gateway.key, flowId);
  if (flow.status !== "claimed") return result({ status: flow.status === "busy" ? "pending" : "expired" });

  const poll = await pollSubscriptionGraph(gateway, session, flow.pending);
  if (poll.status === "pending") {
    const released = await store.release(session, gateway.key, flowId, flow.lease);
    return result({ status: released ? "pending" : "expired" });
  }
  if (poll.status === "rate_limited" || (poll.status === "unavailable" &&
      (poll.upstreamStatus === undefined || poll.upstreamStatus >= 500))) {
    const released = await store.release(session, gateway.key, flowId, flow.lease);
    return result(released ? { status: poll.status, upstreamStatus: poll.upstreamStatus, retryable: true } : { status: "expired" });
  }
  if (!await store.consume(session, gateway.key, flowId, flow.lease)) return result({ status: "expired" });
  if (poll.status !== "ready") return result({ status: poll.status, upstreamStatus: "upstreamStatus" in poll ? poll.upstreamStatus : undefined });

  const profile = await resumeSubscriptionGraph(gateway, session, flow.pending);
  return result({ status: profile.status, upstreamStatus: profile.upstreamStatus });
}

/** 入力された購読キーで接続を確認します。プロフィールと取引秘密は画面へ返しません。 */
export async function handleSubscriptionTest(request: Request, dependencies: Dependencies): Promise<Response> {
  try {
    const site = request.headers.get("sec-fetch-site");
    if (request.method !== "POST" || request.headers.get("origin") !== dependencies.readPortalOrigin() ||
        (site !== null && site !== "same-origin")) return result({ status: "invalid" }, 403);
    const session = await dependencies.session();
    if (!session) return result({ status: "portal_sign_in_required" }, 401);
    if (!isAllowedPortalQuery(request) || request.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase() !== "application/json") {
      return result({ status: "invalid" }, 400);
    }
    const key = request.headers.get("api-key");
    if (!key) return result({ status: "invalid" }, 400);
    let input;
    try {
      const data = await readLimitedAuthBody(request.body, 256, AbortSignal.any([request.signal, AbortSignal.timeout(10_000)]));
      input = subscriptionTestInputSchema.parse(JSON.parse(data));
    } catch { return result({ status: "invalid" }, 400); }

    const environment = dependencies.environment ?? process.env;
    const origin = getPublicModelGatewayOrigin(environment);
    if (!origin) return result({ status: "unavailable" }, 503);
    const keyHeader = environment.PORTAL_GATEWAY_KEY_HEADER ?? "api-key";
    const signal = AbortSignal.any([request.signal, AbortSignal.timeout(90_000)]);
    if (input.target === "graph") {
      const gateway: SubscriptionGraphGateway = { origin, keyHeader, key, signal, fetch: dependencies.fetch };
      return "action" in input
        ? await resumeGraph(gateway, session, dependencies.graphStore(), input.flowId)
        : await beginGraph(gateway, session, dependencies.graphStore);
    }
    const headers = new Headers({ Accept: "application/json" });
    headers.set(keyHeader, key);
    const upstream = await (dependencies.fetch ?? fetch)(responsesRequest(origin, headers, signal));
    try {
      const status = upstream.status;
      const outcome = status === 200 ? "connected" : status === 401 || status === 403 ? "rejected" :
        status === 429 ? "rate_limited" : "unavailable";
      return result({ status: outcome, upstreamStatus: status });
    } finally { await upstream.body?.cancel().catch(() => undefined); }
  } catch (error) {
    if (error instanceof ApiAuthenticationError && error.code === "ApiAuthenticationRequired") return result({ status: "portal_sign_in_required" }, 401);
    return result({ status: "unavailable" }, 503);
  }
}
