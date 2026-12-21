import "server-only";

import { createCipheriv, createDecipheriv, createHmac, hkdfSync, randomBytes, randomUUID } from "node:crypto";
import { Kysely, sql } from "kysely";
import { getAuthDatabase } from "../auth-database.ts";
import { getAuthEnvironment } from "../auth-environment.ts";
import { containsModelCredential } from "../model-credential.ts";
import { getPublicModelGatewayOrigin } from "../model-public-config.ts";
import type { ApiAuthSession } from "./session.ts";
import { activeSession } from "./store.ts";

type Database = Kysely<Record<string, unknown>>;
type Settings = { secret: string; gatewayOrigin: string };
type Operation = "document" | "realtime";
const purpose = "egakumi/portal/subscription-operation/v1";
const maxBytes = 65_536;

/** セッションの物理削除を待たず、SQL の時刻でログインの終了を判定します。 */
function sessionEnded(session: ApiAuthSession) {
  return sql`NOT EXISTS(SELECT 1 FROM dbo.portalSession
    WHERE id=CAST(${session.sessionId} AS varchar(36)) AND expiresAt>SYSUTCDATETIME())`;
}

/** Portal本人・セッション・配備・用途・入力キーのすべてを元タブの参照に結び付けます。 */
function binding(settings: Settings, session: ApiAuthSession, key: string, kind: Operation, handle: string) {
  if (!key || !/^[A-Za-z0-9_-]{43}$/.test(handle)) throw new Error("Invalid operation reference");
  const hash = createHmac("sha256", settings.secret).update(JSON.stringify([
    purpose, settings.gatewayOrigin, session.sessionId, session.tenantId, session.objectId, kind, handle, key,
  ])).digest("hex");
  const cipherKey = Buffer.from(hkdfSync("sha256", settings.secret, Buffer.from(handle, "base64url"), purpose, 32));
  return { hash, cipherKey };
}

/** 購読キーで開始した操作のチケットを暗号化し、Portalの複数インスタンスから参照します。 */
export class SubscriptionOperationStore {
  private readonly database: Database;
  private readonly settings: Settings;

  constructor(database: Database, settings: Settings) {
    this.database = database;
    this.settings = settings;
  }

  /** SQLには操作の暗号文と照合値を置き、購読キーや元タブの参照は保存しません。 */
  async sealOperation(session: ApiAuthSession, key: string, kind: Operation, state: unknown, expiresAt: number): Promise<string> {
    const handle = randomBytes(32).toString("base64url");
    const { hash, cipherKey } = binding(this.settings, session, key, kind, handle);
    const raw = JSON.stringify(state);
    if (!raw || Buffer.byteLength(raw) > maxBytes || containsModelCredential(state, key, raw) ||
        !Number.isSafeInteger(expiresAt) || expiresAt <= Date.now()) throw new Error("Invalid operation");
    const iv = randomBytes(12);
    const cipher = createCipheriv("aes-256-gcm", cipherKey, iv);
    cipher.setAAD(Buffer.from(hash, "hex"));
    const data = Buffer.concat([cipher.update(raw, "utf8"), cipher.final()]);
    const ciphertext = Buffer.concat([Buffer.from([1]), iv, cipher.getAuthTag(), data]);
    const expiry = new Date(expiresAt);
    const { rows } = await sql`INSERT dbo.portalSubscriptionOperation(bindingHash,sessionId,operationCiphertext,expiresAt)
      OUTPUT inserted.bindingHash
      SELECT CAST(${hash} AS char(64)),s.id,${ciphertext},LEAST(${expiry},s.expiresAt,DATEADD(day,1,SYSUTCDATETIME()))
      FROM dbo.portalSession s WHERE s.id=CAST(${session.sessionId} AS varchar(36)) AND EXISTS(${activeSession(session)})
        AND ${expiry}>SYSUTCDATETIME()`.execute(this.database);
    if (rows.length !== 1) throw new Error("Operation could not be created");
    return handle;
  }

  /** ログインと期限を毎回SQLで確認し、取得側が用途別のスキーマで復号結果を検証します。 */
  async openOperation(session: ApiAuthSession, key: string, kind: Operation, handle: string): Promise<unknown> {
    const { hash, cipherKey } = binding(this.settings, session, key, kind, handle);
    const { rows } = await sql<{ operationCiphertext: Uint8Array }>`SELECT operationCiphertext
      FROM dbo.portalSubscriptionOperation WHERE ${this.activeOperation(session, hash)}`.execute(this.database);
    const data = rows[0]?.operationCiphertext;
    if (!data || data.length < 30 || data.length > maxBytes + 29 || data[0] !== 1) throw new Error("Operation unavailable");
    const cipher = createDecipheriv("aes-256-gcm", cipherKey, data.subarray(1, 13));
    cipher.setAAD(Buffer.from(hash, "hex"));
    cipher.setAuthTag(data.subarray(13, 29));
    const plaintext = Buffer.concat([cipher.update(data.subarray(29)), cipher.final()]);
    return JSON.parse(plaintext.toString("utf8"));
  }

  /** 確認済みの通話停止は再送せず、同時に届く終了要求のうち一つだけが送信を担当します。 */
  async stopRealtimeCall(session: ApiAuthSession, key: string, handle: string, send: () => Promise<boolean>,
    options?: { cleanup: true }): Promise<boolean> {
    const { hash } = binding(this.settings, session, key, "realtime", handle);
    const active = this.activeOperation(session, hash, options?.cleanup);
    const lease = randomUUID();
    const { rows } = await sql`UPDATE dbo.portalSubscriptionOperation
      SET stopLease=CAST(${lease} AS uniqueidentifier),stopLeaseUntil=DATEADD(second,20,SYSUTCDATETIME())
      OUTPUT inserted.bindingHash WHERE ${active} AND stopConfirmed=0
        AND (stopLeaseUntil IS NULL OR stopLeaseUntil<=SYSUTCDATETIME())`.execute(this.database);
    if (!rows.length) {
      const result = await sql<{ stopConfirmed: boolean }>`SELECT stopConfirmed FROM dbo.portalSubscriptionOperation
        WHERE ${active}`.execute(this.database);
      if (result.rows.length) return result.rows[0].stopConfirmed;
      // 操作行が先に削除された場合も、元のストリームが保持する同じ通話だけを終了します。
      if (!options?.cleanup) return false;
      const ended = await sql`SELECT 1 WHERE ${sessionEnded(session)}`.execute(this.database);
      return ended.rows.length === 1 && send();
    }
    let confirmed = false;
    try {
      confirmed = await send();
      return confirmed;
    } finally {
      await sql`UPDATE dbo.portalSubscriptionOperation SET stopLease=NULL,stopLeaseUntil=NULL,stopConfirmed=${confirmed ? 1 : 0}
        WHERE bindingHash=CAST(${hash} AS char(64)) AND stopLease=CAST(${lease} AS uniqueidentifier)`.execute(this.database);
    }
  }

  /** 元の通話の自動回収だけは、ログイン終了後も残った操作行の停止リースと確認結果を使います。 */
  private activeOperation(session: ApiAuthSession, hash: string, cleanup = false) {
    const valid = sql`expiresAt>SYSUTCDATETIME() AND EXISTS(${activeSession(session)})`;
    return sql`bindingHash=CAST(${hash} AS char(64)) AND sessionId=CAST(${session.sessionId} AS varchar(36))
      AND (${cleanup ? sql`(${valid}) OR ${sessionEnded(session)}` : valid})`;
  }
}

let store: SubscriptionOperationStore | undefined;

/** 本人Bearerの追加認可がないときも、Portalログイン用SQLと固定Gatewayで操作を管理します。 */
export function getSubscriptionOperationStore(): SubscriptionOperationStore {
  if (store) return store;
  const gatewayOrigin = getPublicModelGatewayOrigin();
  if (!gatewayOrigin) throw new Error("Gateway is not configured");
  return store = new SubscriptionOperationStore(new Kysely(getAuthDatabase()), { gatewayOrigin, secret: getAuthEnvironment().secret });
}
