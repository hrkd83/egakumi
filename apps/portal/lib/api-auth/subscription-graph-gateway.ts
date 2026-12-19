import "server-only";
import { z } from "zod";
import { GRAPH_TOOL_PATH } from "../graph-tool-contracts.ts";
import { readLimitedAuthBody } from "./settings.ts";

/** 手入力のキーと構築時の固定接続先は、本人接続の取引内だけで使います。 */
export type SubscriptionGraphGateway = {
  origin: string; keyHeader: string; key: string; fetch?: typeof fetch; signal?: AbortSignal;
};
/** サインイン済みPortalセッションが確認したEntra本人です。 */
export type SubscriptionGraphSubject = { tenantId: string; objectId: string };
/** 同じPortalセッションに束縛し、暗号化して一時保管するv2の取引です。 */
export type SubscriptionGraphChallenge = {
  origin: string; transactionId: string; pollSecret: string; provisionalConnectionSession: string;
  loginUrl: string; expiresAt: number;
};
export const SUBSCRIPTION_GRAPH_POLL_INTERVAL_MS = 2_000;

type Failure = { status: "rejected" | "rate_limited" | "unavailable" | "identity_mismatch"; upstreamStatus?: number };
export type SubscriptionGraphResult = Failure | { status: "connected"; upstreamStatus: 200 };
export type SubscriptionGraphStart = SubscriptionGraphResult |
  { status: "sign_in_required"; upstreamStatus: 409; challenge?: SubscriptionGraphChallenge };
export type SubscriptionGraphPoll = Failure | { status: "pending" | "ready" | "expired" };

const hex = z.string().length(64).regex(/^[0-9a-f]+$/);
const session = z.string().length(133).regex(/^cs2\.[0-9a-f]{64}\.[0-9a-f]{64}$/);
const storedChallenge = z.strictObject({
  origin: z.string(), transactionId: hex, pollSecret: hex, provisionalConnectionSession: session,
  loginUrl: z.string().max(2048), expiresAt: z.int().positive(),
});
const guid = z.guid();
const epochSeconds = z.number().positive().max(253402300799);
const connectionRequired = z.object({ error: z.object({ code: z.literal("ConnectionRequired") }) });
const startSchema = z.object({
  authentication: z.object({
    status: z.literal("need_login"), protocolVersion: z.literal(2), transactionId: hex, pollSecret: hex,
    provisionalConnectionSession: session, expiresIn: z.int().min(60).max(600), loginUrl: z.string(), statusUrl: z.string().optional(),
  }),
});
const stateSchema = z.discriminatedUnion("status", [
  z.object({ status: z.literal("pending"), protocolVersion: z.literal(2).optional() }),
  z.object({
    status: z.literal("complete"), protocolVersion: z.literal(2), sessionId: hex, generation: z.int().min(1),
    tenantId: guid, ownerId: guid, expiresAt: epochSeconds, absoluteExpiresAt: epochSeconds,
    idleExpiresAt: epochSeconds, nextRotationAt: epochSeconds,
    connectionSession: z.never().optional(), candidateSession: z.never().optional(),
    provisionalConnectionSession: z.never().optional(), pollSecret: z.never().optional(),
  }),
]);
const profileSchema = z.object({ id: guid });
const reservedHeaders = new Set(["authorization", "host", "content-type", "cookie", "accept", "x-core-l7-ingress",
  "x-ms-client-request-id", "x-appgw-trace-id", "x-gateway-audit-id", "x-core-caller-id", "x-core-subscription-id", "x-pii-masking"]);

function statusPath(transactionId: string) {
  return "/auth/connections/status?transactionId=" + transactionId;
}

/** 復号した取引の型と起動先を照合し、ブラウザーに渡せるURLを検査済みの項目から再構成します。 */
export function readStoredSubscriptionGraphChallenge(origin: string, value: unknown): SubscriptionGraphChallenge | null {
  const parsed = storedChallenge.safeParse(value);
  if (!parsed.success || parsed.data.origin !== origin) return null;
  const target = URL.parse(origin);
  if (!target || target.protocol !== "https:" || target.port || target.origin !== origin) return null;
  const { transactionId, pollSecret, provisionalConnectionSession, loginUrl } = parsed.data;
  const launchPrefix = origin + "/auth/connections/browser/launch#";
  if (!loginUrl.startsWith(launchPrefix)) return null;
  const fields = new URLSearchParams(loginUrl.slice(launchPrefix.length));
  const launch = fields.get("launch");
  if (fields.size !== 2 || fields.get("transactionId") !== transactionId || !launch || !hex.safeParse(launch).success) return null;
  const [, sessionId, secret] = provisionalConnectionSession.split(".");
  if (new Set([sessionId, secret, transactionId, pollSecret, launch]).size !== 5) return null;
  return { ...parsed.data, loginUrl: launchPrefix + new URLSearchParams({ transactionId, launch }) };
}

/** 取得先・ヘッダーを固定し、資格情報、上流本文、通信例外を結果に返しません。 */
async function exchange(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, path: string, headers: Headers) {
  try {
    const origin = new URL(gateway.origin);
    const keyHeader = gateway.keyHeader.toLowerCase();
    if (origin.protocol !== "https:" || origin.port || origin.origin !== gateway.origin ||
      !/^[a-z0-9-]{1,128}$/.test(keyHeader) || reservedHeaders.has(keyHeader) || keyHeader.startsWith("x-core-connection-") ||
      !gateway.key || /[^!-~]/.test(gateway.key) || !guid.safeParse(subject.tenantId).success || !guid.safeParse(subject.objectId).success) {
      return {};
    }
    headers.set("accept", "application/json");
    headers.set(keyHeader, gateway.key);
    const signal = gateway.signal ?? AbortSignal.timeout(90_000);
    // Next.jsにGET応答の複製をさせないよう、signalはfetchの第2引数で渡す。
    const response = await (gateway.fetch ?? fetch)(origin.origin + path, {
      method: "GET", headers, signal, cache: "no-store", redirect: "error", credentials: "omit",
    });
    try {
      if (response.status !== 200 && response.status !== 409) return { upstreamStatus: response.status };
      const body: unknown = JSON.parse(await readLimitedAuthBody(response.body, 65_536, signal));
      return { upstreamStatus: response.status, body };
    } catch { return { upstreamStatus: response.status }; }
    finally {
      // 分岐されたストリームの破棄は別の読み手を待つため、HTTP結果の返却を止めない。
      void response.body?.cancel().catch(() => undefined);
    }
  } catch { return {}; }
}

function failure(upstreamStatus?: number): Failure {
  const status = upstreamStatus === 401 || upstreamStatus === 403 ? "rejected" : upstreamStatus === 429 ? "rate_limited" : "unavailable";
  return upstreamStatus === undefined ? { status } : { status, upstreamStatus };
}

function graphResult(reply: Awaited<ReturnType<typeof exchange>>, subject: SubscriptionGraphSubject): SubscriptionGraphResult {
  if (reply.upstreamStatus !== 200) return failure(reply.upstreamStatus);
  const profile = profileSchema.safeParse(reply.body);
  if (!profile.success) return failure(200);
  return profile.data.id.toLowerCase() === subject.objectId.toLowerCase()
    ? { status: "connected", upstreamStatus: 200 } : { status: "identity_mismatch", upstreamStatus: 200 };
}

/** Graph初回要求の409から、同じGatewayの一回限りのブラウザー起動先を抽出します。 */
export async function beginSubscriptionGraph(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject): Promise<SubscriptionGraphStart> {
  const reply = await exchange(gateway, subject, GRAPH_TOOL_PATH, new Headers());
  if (reply.upstreamStatus !== 409) return graphResult(reply, subject);
  if (!connectionRequired.safeParse(reply.body).success) return failure(409);
  const required = { status: "sign_in_required", upstreamStatus: 409 } as const;
  const parsed = startSchema.safeParse(reply.body);
  if (!parsed.success) return required;
  const { transactionId, pollSecret, provisionalConnectionSession, expiresIn, statusUrl, loginUrl } = parsed.data.authentication;
  if (statusUrl !== undefined && statusUrl !== gateway.origin + statusPath(transactionId)) return required;
  const challenge = readStoredSubscriptionGraphChallenge(gateway.origin, {
    origin: gateway.origin, transactionId, pollSecret, provisionalConnectionSession, loginUrl, expiresAt: Date.now() + expiresIn * 1_000,
  });
  return challenge && !challenge.loginUrl.includes(gateway.key) ? { ...required, challenge } : required;
}

/** 同じ購読の取引を一度照会し、完了したセッションとEntra本人を照合します。 */
export async function pollSubscriptionGraph(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, challenge: SubscriptionGraphChallenge): Promise<SubscriptionGraphPoll> {
  if (challenge.expiresAt <= Date.now()) return { status: "expired" };
  if (challenge.origin !== gateway.origin || !hex.safeParse(challenge.transactionId).success ||
    !hex.safeParse(challenge.pollSecret).success || !session.safeParse(challenge.provisionalConnectionSession).success) return failure();
  const reply = await exchange(gateway, subject, statusPath(challenge.transactionId), new Headers({ "X-Core-Connection-Poll": challenge.pollSecret }));
  if (reply.upstreamStatus !== 200) return failure(reply.upstreamStatus);
  const parsed = stateSchema.safeParse(reply.body);
  if (!parsed.success) return failure(200);
  const state = parsed.data;
  if (state.status === "pending") return { status: "pending" };
  if (state.sessionId !== challenge.provisionalConnectionSession.split(".")[1] ||
    state.expiresAt !== Math.min(state.absoluteExpiresAt, state.idleExpiresAt)) return failure(200);
  if (state.expiresAt * 1_000 <= Date.now()) return { status: "expired" };
  if (state.tenantId.toLowerCase() !== subject.tenantId.toLowerCase() || state.ownerId.toLowerCase() !== subject.objectId.toLowerCase()) {
    return { status: "identity_mismatch", upstreamStatus: 200 };
  }
  return { status: "ready" };
}

/** 呼出側で検証済み取引を原子的に消費した後、Graphの読み取りを1回だけ実行します。 */
export async function resumeSubscriptionGraph(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, challenge: SubscriptionGraphChallenge): Promise<SubscriptionGraphResult> {
  if (challenge.origin !== gateway.origin || challenge.expiresAt <= Date.now() || !session.safeParse(challenge.provisionalConnectionSession).success) return failure();
  const headers = new Headers({ "X-Core-Connection-Session": challenge.provisionalConnectionSession });
  return graphResult(await exchange(gateway, subject, GRAPH_TOOL_PATH, headers), subject);
}
