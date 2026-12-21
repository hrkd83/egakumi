import "server-only";
import { z } from "zod";
import {
  commitGraphRotation, graphSessionMetadata, graphSessionRotation, graphTrialSession, readGraphTrialStatus,
  requestSubscriptionProfile, subscriptionGraphChallenge, type GraphExchange, type GraphTrialSession, type SubscriptionGraphGateway,
} from "./api-auth/subscription-graph-gateway.ts";
import type { GraphTrialLease, SubscriptionGraphStore } from "./api-auth/subscription-graph-store.ts";
import type { ApiAuthSession } from "./api-auth/session.ts";
import {
  graphToolProfileSchema, graphToolSignInSchema, type GraphToolErrorCode, type GraphToolFailure, type GraphToolResult,
} from "./graph-tool-contracts.ts";

/** 本人確認済みのPortalログインと、その画面の購読キーだけで処理する試用です。 */
type Trial = {
  gateway: SubscriptionGraphGateway;
  session: ApiAuthSession;
  store: Pick<SubscriptionGraphStore, "create" | "claimTrial">;
  flowId: string | null;
};

/** 上流の秘密ヘッダー・任意のエラー詳細を返さない公開応答です。 */
type Reply = { status: number; body: GraphToolResult | GraphToolFailure };
const errorBody = z.object({ error: z.object({ code: z.string() }) });
const committed = graphSessionMetadata.extend({ status: z.literal("updated") });

/** 失敗時には固定コードのみを画面に渡します。 */
function reject(code: GraphToolErrorCode, status: number): Reply {
  return { status, body: { error: { code } } };
}

/** 更新候補の確定結果を照合し、応答を失った場合は保存済みの候補で次回確認します。 */
async function commit(trial: Trial, lease: GraphTrialLease, state: GraphTrialSession, retry: boolean) {
  const { rotation, current, metadata } = state;
  if (!rotation) return state;
  const request = (proof: string) => commitGraphRotation(trial.gateway, trial.session, proof, rotation);
  let reply = await request(retry ? rotation.candidateSession : current);
  if (retry && reply.upstreamStatus === 403 && errorBody.safeParse(reply.body).data?.error.code === "ConnectionNotAuthorized") {
    reply = await request(current);
  }
  let next: GraphTrialSession;
  if (reply.upstreamStatus === 409 && errorBody.safeParse(reply.body).data?.error.code === "SessionRotationExpired") {
    next = { current, metadata };
  } else {
    const updated = committed.safeParse(reply.body).data;
    // 競合時は書き換えず、次の操作が共有SQLから最新世代を取り直します。
    if (reply.upstreamStatus !== 200 || !updated || updated.generation !== rotation.generation ||
      updated.sessionId !== metadata.sessionId || updated.absoluteExpiresAt !== metadata.absoluteExpiresAt) return null;
    const accepted = graphTrialSession.safeParse({ current: rotation.candidateSession, metadata: updated });
    if (!accepted.success) return null;
    next = accepted.data;
  }
  await lease.save(next);
  return next;
}

/** 業務APIが返した期限と更新候補を検証します。ヘッダーの一部だけが届いた場合は確定しません。 */
function updatedSession(state: GraphTrialSession, reply: GraphExchange, required: boolean) {
  const header = (field: string) => reply.headers?.get("X-Core-Connection-" + field);
  const any = (...fields: string[]) => fields.some((field) => header(field) != null);
  const integer = (field: string) => {
    const value = header(field);
    return value && /^[1-9][0-9]*$/.test(value) ? Number(value) : NaN;
  };
  let metadata = state.metadata;
  if (any("Generation", "Idle-Expires-At", "Absolute-Expires-At", "Rotate-After")) {
    const idleExpiresAt = integer("Idle-Expires-At");
    const absoluteExpiresAt = integer("Absolute-Expires-At");
    if (integer("Generation") !== metadata.generation || absoluteExpiresAt !== metadata.absoluteExpiresAt) {
      throw new Error("Inconsistent Graph generation");
    }
    metadata = { ...metadata, idleExpiresAt, nextRotationAt: integer("Rotate-After"), expiresAt: Math.min(idleExpiresAt, absoluteExpiresAt) };
  }
  let rotation;
  if (required) rotation = z.object({ rotation: graphSessionRotation }).parse(reply.body).rotation;
  else if (any("Update", "Update-Id", "Update-From-Generation", "Update-Generation", "Update-Expires-At")) {
    rotation = {
      candidateSession: header("Update"), rotationId: header("Update-Id"), fromGeneration: integer("Update-From-Generation"),
      generation: integer("Update-Generation"), expiresAt: integer("Update-Expires-At"),
    };
  }
  if (metadata === state.metadata && !rotation) return state;
  return graphTrialSession.parse({ current: state.current, metadata, rotation });
}

/** 通常の業務応答は一度だけ返します。実行前の更新要求だけは確定後に一度再送できます。 */
async function readProfile(trial: Trial, lease: GraphTrialLease, active: GraphTrialSession): Promise<GraphExchange> {
  let state = await commit(trial, lease, active, true);
  if (!state) return {};
  for (let attempt = 0; ; attempt++) {
    const reply = await requestSubscriptionProfile(trial.gateway, trial.session, state.current);
    const required = reply.upstreamStatus === 409 && errorBody.safeParse(reply.body).data?.error.code === "SessionUpdateRequired";
    const next = updatedSession(state, reply, required);
    if (next !== state) {
      // ここでの保存は確定の送信記録も兼ね、別インスタンスでも候補から再開できます。
      await lease.save(next);
      // 確定時の障害が起きても業務応答を保ち、次の操作は保存済み候補の確認から始めます。
      state = await commit(trial, lease, next, false).catch(() => null);
    }
    if (!required) return reply;
    if (!state || attempt !== 0) return {};
  }
}

/** Graphの本人属性か、保存済み取引から組み立てたサインイン案内だけを公開します。 */
async function display(trial: Trial, reply: GraphExchange, started: number): Promise<Reply> {
  const { session, gateway, store } = trial;
  const { upstreamStatus, body } = reply;
  if (upstreamStatus === 409) {
    const challenge = subscriptionGraphChallenge(gateway, body);
    if (!challenge) return reject("GatewayResponseInvalid", 502);
    const flowId = await store.create(session, gateway.key, challenge, "trial");
    const connection = { flowId, loginUrl: challenge.loginUrl, expiresAt: challenge.expiresAt };
    return { status: 409, body: graphToolSignInSchema.parse({ status: "sign_in_required", connection }) };
  }
  if (upstreamStatus === 429) return reject("RateLimitExceeded", 429);
  if (upstreamStatus === 401 || upstreamStatus === 403) {
    if (errorBody.safeParse(body).data?.error.code === "ConnectionClaimsRequired") return reject("GraphReauthenticationRequired", 403);
    return reject(upstreamStatus === 403 && trial.flowId ? "GraphAccessDenied" : "SubscriptionRejected", 403);
  }
  if (upstreamStatus !== 200) return reject("GatewayUnavailable", 503);
  const profile = graphToolProfileSchema.safeParse(body).data;
  const identifier = reply.headers?.get("apim-request-id");
  const requestId = identifier && /^[A-Za-z0-9_-]{1,128}$/.test(identifier) ? identifier : undefined;
  if (!profile || [...Object.values(profile), requestId].some((field) => typeof field === "string" &&
    (field.includes(gateway.key) || /[0-9a-f]{64}/.test(field)))) return reject("GatewayResponseInvalid", 502);
  if (profile.id.toLowerCase() !== session.objectId.toLowerCase()) return reject("ConnectionIdentityMismatch", 403);
  return { status: 200, body: { status: "complete", profile, durationMs: Math.max(0, Math.round(performance.now() - started)), requestId } };
}

/** 元タブからの操作ごとに同一の本人・ログイン・キー・取引を確認してからGraphを試用します。 */
export async function runGraphSubscriptionTrial(trial: Trial): Promise<Reply> {
  const { session, gateway, flowId, store } = trial;
  const started = performance.now();
  if (!flowId) return display(trial, await requestSubscriptionProfile(gateway, session), started);
  const lease = await store.claimTrial(session, gateway.key, flowId);
  const expired = reject("GraphConnectionExpired", 409);
  if (lease.status !== "claimed") return lease.status === "busy" ? reject("ApiAuthenticationBusy", 409) : expired;
  let action: "wait" | "release" | "remove" = "release";
  let result: Reply;
  try {
    let state = lease.state;
    if ("provisionalConnectionSession" in state) {
      const poll = await readGraphTrialStatus(gateway, session, state);
      if (poll.status === "ready") {
        state = poll.active;
        // 仮値から本人接続に昇格させ、照会用の秘密を消してから初めて /me を読みます。
        await lease.save(state);
      } else {
        action = ["expired", "identity_mismatch", "rejected"].includes(poll.status) ? "remove" : "wait";
        if (!await lease.finish(action)) return expired;
        if (poll.status === "pending") return { status: 202, body: { status: "pending" } };
        if (poll.status === "identity_mismatch") return reject("ConnectionIdentityMismatch", 403);
        if (poll.status === "rate_limited") return reject("RateLimitExceeded", 429);
        return action === "remove" ? expired : reject("GatewayUnavailable", 503);
      }
    }
    result = await display(trial, await readProfile(trial, lease, state), started);
    if ("error" in result.body) {
      if (result.body.error.code === "ConnectionIdentityMismatch" || result.body.error.code === "SubscriptionRejected") action = "remove";
      else result.body.connectionReady = true;
    } else if (result.body.status === "sign_in_required") {
      action = "remove";
    }
  } catch {
    result = reject("GatewayResponseInvalid", 502);
  }
  return await lease.finish(action) ? result : expired;
}
