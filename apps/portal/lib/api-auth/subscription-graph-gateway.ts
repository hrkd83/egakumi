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
const epochSeconds = z.number().positive().max(253402300799);
const storedChallenge = z.strictObject({
  origin: z.string(), transactionId: hex, pollSecret: hex, provisionalConnectionSession: session,
  loginUrl: z.string().max(2048), expiresAt: z.int().positive(),
});
/** 本人照合後にのみ保存するセッションの世代と期限です。期限の単位はUnix秒です。 */
export const graphSessionMetadata = z.object({
  protocolVersion: z.literal(2), sessionId: hex, generation: z.int().positive(),
  expiresAt: epochSeconds, absoluteExpiresAt: epochSeconds, idleExpiresAt: epochSeconds, nextRotationAt: epochSeconds,
  connectionSession: z.never().optional(), candidateSession: z.never().optional(),
  provisionalConnectionSession: z.never().optional(), pollSecret: z.never().optional(),
});

/** 業務応答のヘッダー、または実行前409で受け取る次世代の候補です。 */
export const graphSessionRotation = z.object({
  rotationId: hex, candidateSession: session, fromGeneration: z.int().positive(),
  generation: z.int().positive(), expiresAt: epochSeconds,
});

/** 保存済み候補は送信済みの可能性があるため、再開時には候補で確定を確認します。 */
export const graphTrialSession = z.strictObject({
  current: session, metadata: graphSessionMetadata, rotation: graphSessionRotation.optional(),
}).refine(({ current, metadata, rotation }) =>
  current.split(".")[1] === metadata.sessionId && metadata.expiresAt === Math.min(metadata.idleExpiresAt, metadata.absoluteExpiresAt) &&
  (!rotation || (rotation.candidateSession !== current && rotation.candidateSession.split(".")[1] === metadata.sessionId &&
    rotation.fromGeneration === metadata.generation && rotation.generation === metadata.generation + 1)));

/** 同じ試用画面とPortalログインの間だけ再利用する、サーバー専用の本人接続です。 */
export type GraphTrialSession = z.infer<typeof graphTrialSession>;
const guid = z.guid();

const connectionRequired = z.object({ error: z.object({ code: z.literal("ConnectionRequired") }) });
const startSchema = z.object({
  authentication: z.object({
    status: z.literal("need_login"), protocolVersion: z.literal(2), transactionId: hex, pollSecret: hex,
    provisionalConnectionSession: session, expiresIn: z.int().min(60).max(600), loginUrl: z.string(), statusUrl: z.string().optional(),
  }),
});
const stateSchema = z.discriminatedUnion("status", [
  z.object({ status: z.literal("pending"), protocolVersion: z.literal(2).optional() }),
  graphSessionMetadata.extend({ status: z.literal("complete"), tenantId: guid, ownerId: guid }),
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

/** 固定したGatewayとの通信結果です。更新ヘッダーと本文はサーバー内でのみ検証します。 */
export type GraphExchange = { upstreamStatus?: number; headers?: Headers; body?: unknown };

/** 読み取りはGET、保存済み候補の確定だけはPOSTで実行します。 */
async function exchange(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, path: string, headers: Headers,
  commit?: string): Promise<GraphExchange> {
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
      method: commit ? "POST" : "GET", body: commit, headers, signal, cache: "no-store", redirect: "error", credentials: "omit",
    });
    try {
      // 403の詳細は確定の復旧と本人接続への追加認証要求だけで必要です。429なども更新ヘッダーは保持します。
      if (response.status !== 200 && response.status !== 409 &&
        !(response.status === 403 && headers.has("X-Core-Connection-Session"))) {
        return { upstreamStatus: response.status, headers: response.headers };
      }
      const body: unknown = JSON.parse(await readLimitedAuthBody(response.body, 65_536, signal));
      return { upstreamStatus: response.status, headers: response.headers, body };
    } catch { return { upstreamStatus: response.status, headers: response.headers }; }
    finally {
      // 分岐されたストリームの破棄は別の読み手を待つため、HTTP結果の返却を止めない。
      void response.body?.cancel().catch(() => undefined);
    }
  } catch { return {}; }
}

/** サーバーで保持する本人接続だけを固定のGraph GETに添えます。 */
export function requestSubscriptionProfile(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, current?: string) {
  const headers = new Headers();
  if (current) headers.set("X-Core-Connection-Session", session.parse(current));
  return exchange(gateway, subject, GRAPH_TOOL_PATH, headers);
}

/** 候補をあらかじめ保存し、初回は現行値、送信済みなら候補の証明で確定します。 */
export function commitGraphRotation(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject,
  proof: string, rotation: z.infer<typeof graphSessionRotation>) {
  const headers = new Headers({ "X-Core-Connection-Session": session.parse(proof), "Content-Type": "application/json" });
  const { rotationId, candidateSession, fromGeneration } = rotation;
  return exchange(gateway, subject, "/auth/connections/session/commit", headers, JSON.stringify({ rotationId, candidateSession, fromGeneration }));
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
  const reply = await requestSubscriptionProfile(gateway, subject);
  if (reply.upstreamStatus !== 409) return graphResult(reply, subject);
  if (!connectionRequired.safeParse(reply.body).success) return failure(409);
  const challenge = subscriptionGraphChallenge(gateway, reply.body);
  return { status: "sign_in_required", upstreamStatus: 409, ...(challenge && { challenge }) };
}

/** Gatewayの本人接続要求から、保存・表示可能な取引だけを選別します。 */
export function subscriptionGraphChallenge(gateway: SubscriptionGraphGateway, body: unknown) {
  const parsed = startSchema.safeParse(body);
  if (!parsed.success || !connectionRequired.safeParse(body).success) return null;
  const { transactionId, pollSecret, provisionalConnectionSession, expiresIn, statusUrl, loginUrl } = parsed.data.authentication;
  if (statusUrl !== undefined && statusUrl !== gateway.origin + statusPath(transactionId)) return null;
  const challenge = readStoredSubscriptionGraphChallenge(gateway.origin, {
    origin: gateway.origin, transactionId, pollSecret, provisionalConnectionSession, loginUrl, expiresAt: Date.now() + expiresIn * 1_000,
  });
  return challenge && !challenge.loginUrl.includes(gateway.key) ? challenge : null;
}

/** 同じ購読の取引を一度照会し、完了したセッションとEntra本人を照合します。 */
export async function pollSubscriptionGraph(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, challenge: SubscriptionGraphChallenge): Promise<SubscriptionGraphPoll> {
  const result = await readGraphTrialStatus(gateway, subject, challenge);
  return result.status === "ready" ? { status: "ready" } : result;
}

/** 本人を確認できた時だけ、試用の継続に必要な世代と期限をサーバーへ返します。 */
export async function readGraphTrialStatus(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, challenge: SubscriptionGraphChallenge):
  Promise<Failure | { status: "pending" | "expired" } | { status: "ready"; active: GraphTrialSession }> {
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
  return { status: "ready", active: { current: challenge.provisionalConnectionSession, metadata: graphSessionMetadata.parse(state) } };
}

/** 呼出側で検証済み取引を原子的に消費した後、Graphの読み取りを1回だけ実行します。 */
export async function resumeSubscriptionGraph(gateway: SubscriptionGraphGateway, subject: SubscriptionGraphSubject, challenge: SubscriptionGraphChallenge): Promise<SubscriptionGraphResult> {
  if (challenge.origin !== gateway.origin || challenge.expiresAt <= Date.now() || !session.safeParse(challenge.provisionalConnectionSession).success) return failure();
  return graphResult(await requestSubscriptionProfile(gateway, subject, challenge.provisionalConnectionSession), subject);
}
