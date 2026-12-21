import "server-only";

import { createCipheriv, createDecipheriv, createHmac, hkdfSync, randomBytes, randomUUID } from "node:crypto";
import { Kysely, sql } from "kysely";
import { getAuthDatabase } from "../auth-database.ts";
import { getAuthEnvironment } from "../auth-environment.ts";
import { getPublicModelGatewayOrigin } from "../model-public-config.ts";
import type { ApiAuthSession } from "./session.ts";
import { activeSession } from "./store.ts";
import {
  graphTrialSession, readStoredSubscriptionGraphChallenge, SUBSCRIPTION_GRAPH_POLL_INTERVAL_MS,
  type GraphTrialSession, type SubscriptionGraphChallenge,
} from "./subscription-graph-gateway.ts";

type Database = Kysely<Record<string, unknown>>;
type Settings = { secret: string; gatewayOrigin: string };
type Claim<T> = { status: "claimed"; pending: T; lease: string } | { status: "busy" | "expired" };
type Purpose = "test" | "trial";

/** 同時実行と、期限切れの処理による古い世代の書き戻しを防ぐ試用リースです。 */
export type GraphTrialLease = {
  status: "claimed";
  state: SubscriptionGraphChallenge | GraphTrialSession;
  save: (active: GraphTrialSession) => Promise<void>;
  finish: (action: "wait" | "release" | "remove") => Promise<boolean>;
};
const flowPattern = /^[A-Za-z0-9_-]{43}$/;
const cipherPurpose = Buffer.from("egakumi/portal/subscription-graph/challenge/v1");

/** 本人・配備・購読キーと元タブのランダムな取引IDが一致する場合だけ、同じSQL行を参照します。 */
function lookup(settings: Settings, session: ApiAuthSession, key: string, flowId: string, purpose: Purpose): string {
  return createHmac("sha256", settings.secret).update(JSON.stringify([
    purpose === "trial" ? "egakumi/portal/graph-delegated/trial/v2" : "egakumi/portal/subscription-graph/lookup/v1", settings.gatewayOrigin,
    session.sessionId, session.tenantId, session.objectId, flowId, key,
  ])).digest("hex");
}

/** 秘密鍵はサーバーの認証秘密と、SQLへ保存しない元タブの取引IDから導出します。 */
function challengeKey(secret: string, flowId: string) {
  return Buffer.from(hkdfSync("sha256", secret, Buffer.from(flowId, "base64url"), cipherPurpose, 32));
}

/** SQLには取引のCM応答だけを暗号化し、入力された購読キーを含めません。 */
function seal(settings: Settings, flowId: string, hash: string, pending: SubscriptionGraphChallenge | GraphTrialSession) {
  const iv = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", challengeKey(settings.secret, flowId), iv);
  cipher.setAAD(Buffer.from(hash, "hex"));
  const ciphertext = Buffer.concat([cipher.update(JSON.stringify(pending), "utf8"), cipher.final()]);
  return Buffer.concat([Buffer.from([1]), iv, cipher.getAuthTag(), ciphertext]);
}

/** 保存時の本人・購読キー・取引に結び付かない暗号文と、契約外のCM応答は受け付けません。 */
function unseal(settings: Settings, flowId: string, hash: string, ciphertext: Uint8Array) {
  const data = Buffer.from(ciphertext);
  if (data.length < 30 || data.length > 32_797 || data[0] !== 1) throw new Error("Invalid Graph transaction");
  const cipher = createDecipheriv("aes-256-gcm", challengeKey(settings.secret, flowId), data.subarray(1, 13));
  cipher.setAAD(Buffer.from(hash, "hex"));
  cipher.setAuthTag(data.subarray(13, 29));
  const plaintext = Buffer.concat([cipher.update(data.subarray(29)), cipher.final()]);
  return JSON.parse(plaintext.toString("utf8")) as unknown;
}

/** 単発テストと試用の期限付き取引を別々の索引で共有し、Portalのサインアウト時に一緒に削除します。 */
export class SubscriptionGraphStore {
  private readonly database: Database;
  private readonly settings: Settings;

  constructor(database: Database, settings: Settings) {
    this.database = database;
    this.settings = settings;
  }

  /** 有効なPortalセッションへCM取引を保存してから、元タブにだけ返すIDを発行します。 */
  async create(session: ApiAuthSession, key: string, pending: SubscriptionGraphChallenge, purpose: Purpose = "test"): Promise<string> {
    const challenge = readStoredSubscriptionGraphChallenge(this.settings.gatewayOrigin, pending);
    if (!challenge) throw new Error("Invalid Graph transaction");
    const flowId = randomBytes(32).toString("base64url");
    const hash = lookup(this.settings, session, key, flowId, purpose);
    const ciphertext = seal(this.settings, flowId, hash, challenge);
    const expiry = new Date(challenge.expiresAt);
    await sql`DELETE TOP (64) FROM dbo.portalSubscriptionGraphFlow WHERE expiresAt<=SYSUTCDATETIME()`.execute(this.database);
    const { rows } = await sql`INSERT dbo.portalSubscriptionGraphFlow(bindingHash,sessionId,challengeCiphertext,expiresAt)
      OUTPUT inserted.bindingHash
      SELECT CAST(${hash} AS char(64)),s.id,${ciphertext},LEAST(${expiry},s.expiresAt,DATEADD(minute,10,SYSUTCDATETIME()))
      FROM dbo.portalSession s WHERE s.id=CAST(${session.sessionId} AS varchar(36)) AND EXISTS(${activeSession(session)})
        AND ${expiry}>SYSUTCDATETIME()`.execute(this.database);
    if (rows.length !== 1) throw new Error("Graph transaction could not be created");
    return flowId;
  }

  /** 有効な本人の取引を照会するリースを確保し、同じポーリングを並行実行させません。 */
  async claim(session: ApiAuthSession, key: string, flowId: string): Promise<Claim<SubscriptionGraphChallenge>> {
    return this.acquire(session, key, flowId, "test", (value) => readStoredSubscriptionGraphChallenge(this.settings.gatewayOrigin, value));
  }

  /** 画面に返した取引IDで本人接続を取り出し、同じリースの間だけ保存と解放を許可します。 */
  async claimTrial(session: ApiAuthSession, key: string, flowId: string): Promise<GraphTrialLease | { status: "busy" | "expired" }> {
    const claim = await this.acquire<SubscriptionGraphChallenge | GraphTrialSession>(session, key, flowId, "trial",
      (value) => readStoredSubscriptionGraphChallenge(this.settings.gatewayOrigin, value) ?? graphTrialSession.safeParse(value).data ?? null);
    if (claim.status !== "claimed") return claim;
    const hash = lookup(this.settings, session, key, flowId, "trial");
    return {
      status: "claimed", state: claim.pending,
      save: async (active) => {
        const valid = graphTrialSession.parse(active);
        const ciphertext = seal(this.settings, flowId, hash, valid);
        const expiry = new Date(valid.metadata.expiresAt * 1_000);
        const { rows } = await sql`UPDATE dbo.portalSubscriptionGraphFlow SET challengeCiphertext=${ciphertext},
          expiresAt=LEAST(${expiry},(SELECT expiresAt FROM dbo.portalSession WHERE id=CAST(${session.sessionId} AS varchar(36))))
          OUTPUT inserted.bindingHash WHERE ${this.activeFlow(session, hash)}
            AND leaseId=CAST(${claim.lease} AS uniqueidentifier) AND availableAt>SYSUTCDATETIME() AND ${expiry}>SYSUTCDATETIME()`.execute(this.database);
        if (rows.length !== 1) throw new Error("Graph trial lease expired");
      },
      finish: (action) => action === "remove" ? this.consume(session, key, flowId, claim.lease, "trial") :
        this.release(session, key, flowId, claim.lease, "trial", action === "wait"),
    };
  }

  /** 検証済みの本人と用途に一致する行を、SQL時刻で排他的に取得します。 */
  private async acquire<T>(session: ApiAuthSession, key: string, flowId: string, purpose: Purpose, parse: (value: unknown) => T | null): Promise<Claim<T>> {
    if (!flowPattern.test(flowId)) return { status: "expired" };
    const hash = lookup(this.settings, session, key, flowId, purpose);
    const lease = randomUUID();
    const predicate = this.activeFlow(session, hash);
    const { rows } = await sql<{ challengeCiphertext: Uint8Array }>`UPDATE dbo.portalSubscriptionGraphFlow
      SET leaseId=CAST(${lease} AS uniqueidentifier),availableAt=DATEADD(second,90,SYSUTCDATETIME())
      OUTPUT inserted.challengeCiphertext WHERE ${predicate} AND availableAt<=SYSUTCDATETIME()`.execute(this.database);
    if (!rows.length) {
      const remaining = await sql`SELECT 1 FROM dbo.portalSubscriptionGraphFlow WHERE ${predicate}`.execute(this.database);
      return { status: remaining.rows.length ? "busy" : "expired" };
    }
    try {
      const pending = parse(unseal(this.settings, flowId, hash, rows[0].challengeCiphertext));
      if (!pending) throw new Error("Invalid Graph transaction");
      return { status: "claimed", pending, lease };
    } catch {
      await this.consume(session, key, flowId, lease, purpose);
      throw new Error("Invalid Graph transaction");
    }
  }

  /** 認証待ちまたは再試行可能な失敗後、同じ取引を一定間隔をおいて照会できます。 */
  async release(session: ApiAuthSession, key: string, flowId: string, lease: string, purpose: Purpose = "test", wait = true): Promise<boolean> {
    const hash = lookup(this.settings, session, key, flowId, purpose);
    const { rows } = await sql`UPDATE dbo.portalSubscriptionGraphFlow SET leaseId=NULL,
      availableAt=DATEADD(millisecond,${wait ? SUBSCRIPTION_GRAPH_POLL_INTERVAL_MS : 0},SYSUTCDATETIME())
      OUTPUT inserted.bindingHash WHERE ${this.activeFlow(session, hash)} AND leaseId=CAST(${lease} AS uniqueidentifier)
        AND availableAt>SYSUTCDATETIME()`.execute(this.database);
    return rows.length === 1;
  }

  /** 完了時はGraphの再実行前に取引を原子的に消費し、古いリース・再送は受け付けません。 */
  async consume(session: ApiAuthSession, key: string, flowId: string, lease: string, purpose: Purpose = "test"): Promise<boolean> {
    const hash = lookup(this.settings, session, key, flowId, purpose);
    const { rows } = await sql`DELETE FROM dbo.portalSubscriptionGraphFlow OUTPUT deleted.bindingHash
      WHERE ${this.activeFlow(session, hash)} AND leaseId=CAST(${lease} AS uniqueidentifier)
        AND availableAt>SYSUTCDATETIME()`.execute(this.database);
    return rows.length === 1;
  }

  private activeFlow(session: ApiAuthSession, hash: string) {
    return sql`bindingHash=CAST(${hash} AS char(64)) AND sessionId=CAST(${session.sessionId} AS varchar(36))
      AND expiresAt>SYSUTCDATETIME() AND EXISTS(${activeSession(session)})`;
  }
}

let store: SubscriptionGraphStore | undefined;

/** Portalログインの既存設定だけを使い、CM取引が必要になった時にSQL接続を用意します。 */
export function getSubscriptionGraphStore(): SubscriptionGraphStore {
  if (store) return store;
  const gatewayOrigin = getPublicModelGatewayOrigin();
  if (!gatewayOrigin) throw new Error("Graph gateway is not configured");
  return store = new SubscriptionGraphStore(new Kysely(getAuthDatabase()), { gatewayOrigin, secret: getAuthEnvironment().secret });
}
