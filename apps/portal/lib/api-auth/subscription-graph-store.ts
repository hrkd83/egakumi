import "server-only";

import { createCipheriv, createDecipheriv, createHmac, hkdfSync, randomBytes, randomUUID } from "node:crypto";
import { Kysely, sql } from "kysely";
import { getAuthDatabase } from "../auth-database.ts";
import { getAuthEnvironment } from "../auth-environment.ts";
import { getPublicModelGatewayOrigin } from "../model-public-config.ts";
import type { ApiAuthSession } from "./session.ts";
import { activeSession } from "./store.ts";
import {
  readStoredSubscriptionGraphChallenge, SUBSCRIPTION_GRAPH_POLL_INTERVAL_MS, type SubscriptionGraphChallenge,
} from "./subscription-graph-gateway.ts";

type Database = Kysely<Record<string, unknown>>;
type Settings = { secret: string; gatewayOrigin: string };
type Claim = { status: "claimed"; pending: SubscriptionGraphChallenge; lease: string } | { status: "busy" | "expired" };
const flowPattern = /^[A-Za-z0-9_-]{43}$/;
const cipherPurpose = Buffer.from("egakumi/portal/subscription-graph/challenge/v1");

/** 本人・配備・購読キーと元タブのランダムな取引IDが一致する場合だけ、同じSQL行を参照します。 */
function lookup(settings: Settings, session: ApiAuthSession, key: string, flowId: string): string {
  return createHmac("sha256", settings.secret).update(JSON.stringify([
    "egakumi/portal/subscription-graph/lookup/v1", settings.gatewayOrigin,
    session.sessionId, session.tenantId, session.objectId, flowId, key,
  ])).digest("hex");
}

/** 秘密鍵はサーバーの認証秘密と、SQLへ保存しない元タブの取引IDから導出します。 */
function challengeKey(secret: string, flowId: string) {
  return Buffer.from(hkdfSync("sha256", secret, Buffer.from(flowId, "base64url"), cipherPurpose, 32));
}

/** SQLには取引のCM応答だけを暗号化し、入力された購読キーを含めません。 */
function seal(settings: Settings, flowId: string, hash: string, pending: SubscriptionGraphChallenge) {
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
  const challenge = readStoredSubscriptionGraphChallenge(settings.gatewayOrigin, JSON.parse(plaintext.toString("utf8")));
  if (!challenge) throw new Error("Invalid Graph transaction");
  return challenge;
}

/** 複数のPortalインスタンスで共有する、単発Graphテストの期限付き取引です。 */
export class SubscriptionGraphStore {
  private readonly database: Database;
  private readonly settings: Settings;

  constructor(database: Database, settings: Settings) {
    this.database = database;
    this.settings = settings;
  }

  /** 有効なPortalセッションへCM取引を保存してから、元タブにだけ返すIDを発行します。 */
  async create(session: ApiAuthSession, key: string, pending: SubscriptionGraphChallenge): Promise<string> {
    const challenge = readStoredSubscriptionGraphChallenge(this.settings.gatewayOrigin, pending);
    if (!challenge) throw new Error("Invalid Graph transaction");
    const flowId = randomBytes(32).toString("base64url");
    const hash = lookup(this.settings, session, key, flowId);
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
  async claim(session: ApiAuthSession, key: string, flowId: string): Promise<Claim> {
    if (!flowPattern.test(flowId)) return { status: "expired" };
    const hash = lookup(this.settings, session, key, flowId);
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
      return { status: "claimed", pending: unseal(this.settings, flowId, hash, rows[0].challengeCiphertext), lease };
    } catch {
      await this.consume(session, key, flowId, lease);
      throw new Error("Invalid Graph transaction");
    }
  }

  /** 認証待ちまたは再試行可能な失敗後、同じ取引を一定間隔をおいて照会できます。 */
  async release(session: ApiAuthSession, key: string, flowId: string, lease: string): Promise<boolean> {
    const hash = lookup(this.settings, session, key, flowId);
    const { rows } = await sql`UPDATE dbo.portalSubscriptionGraphFlow SET leaseId=NULL,
      availableAt=DATEADD(millisecond,${SUBSCRIPTION_GRAPH_POLL_INTERVAL_MS},SYSUTCDATETIME())
      OUTPUT inserted.bindingHash WHERE ${this.activeFlow(session, hash)} AND leaseId=CAST(${lease} AS uniqueidentifier)
        AND availableAt>SYSUTCDATETIME()`.execute(this.database);
    return rows.length === 1;
  }

  /** 完了時はGraphの再実行前に取引を原子的に消費し、古いリース・再送は受け付けません。 */
  async consume(session: ApiAuthSession, key: string, flowId: string, lease: string): Promise<boolean> {
    const hash = lookup(this.settings, session, key, flowId);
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
