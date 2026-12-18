import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { test } from "node:test";
import {
  DummyDriver, Kysely, MssqlAdapter, MssqlIntrospector, MssqlQueryCompiler, sql,
  type CompiledQuery, type DatabaseConnection, type QueryResult,
} from "kysely";
import { SubscriptionGraphStore } from "../lib/api-auth/subscription-graph-store.ts";
import { ApiAuthStore } from "../lib/api-auth/store.ts";
import { createLocalSqlTestDatabase, localSqlTest } from "./helpers/local-sql.ts";

const origin = "https://gateway.example.invalid";
const settings = { gatewayOrigin: origin, secret: "synthetic-better-auth-secret-for-test-purposes" };
const key = "synthetic-test-subscription-key";
const hex = () => randomBytes(32).toString("hex");
const subject = () => ({ tenantId: randomUUID(), objectId: randomUUID(), sessionId: randomUUID() });
const challenge = () => {
  const transactionId = hex();
  return {
    origin, transactionId, pollSecret: hex(), provisionalConnectionSession: "cs2." + hex() + "." + hex(),
    loginUrl: origin + "/auth/connections/browser/launch#transactionId=" + transactionId + "&launch=" + hex(),
    expiresAt: Date.now() + 300_000,
  };
};

/** SQL Server向けのクエリを生成し、合成データで応答します。 */
function testDatabase(execute: (query: CompiledQuery) => unknown[]) {
  class RecordingDriver extends DummyDriver {
    override async acquireConnection(): Promise<DatabaseConnection> {
      return {
        async executeQuery<R>(query: CompiledQuery): Promise<QueryResult<R>> {
          return { rows: execute(query) as R[] };
        },
        async *streamQuery<R>(): AsyncIterableIterator<QueryResult<R>> { yield { rows: [] }; },
      };
    }
  }
  return new Kysely<Record<string, unknown>>({ dialect: {
    createDriver: () => new RecordingDriver(), createAdapter: () => new MssqlAdapter(),
    createQueryCompiler: () => new MssqlQueryCompiler(), createIntrospector: (db) => new MssqlIntrospector(db),
  } });
}

test("API認証ヘルスはSQL 011・012の両方とGraph取引テーブルの読み取りを必要とする", async (context) => {
  let versions = [11];
  let readable = false;
  const database = testDatabase(({ sql }) => {
    if (sql.includes("dbo.portalSchemaVersions")) return versions.map((version) => ({ version }));
    if (sql.includes("dbo.portalSubscriptionGraphFlow")) {
      assert.match(sql, /^SELECT TOP\(0\)/);
      if (!readable) throw new Error("Graph table unavailable");
    }
    return [];
  });
  context.after(() => database.destroy());
  const store = new ApiAuthStore(database);
  await assert.rejects(store.assertReady(), { code: "ApiAuthenticationUnavailable", status: 503 });
  versions = [12];
  await assert.rejects(store.assertReady(), { code: "ApiAuthenticationUnavailable", status: 503 });
  versions = [11, 12];
  await assert.rejects(store.assertReady(), /Graph table unavailable/);
  readable = true;
  await store.assertReady();
});

/** SQL境界の値を検査し、別の行から暗号文が返った場合の認証付き復号も実行します。 */
test("SQLパラメーターに購読キー・生のflowId・CM秘密が含まれず、本人・キー・取引が変わると暗号文を開けない", async () => {
  const session = subject(), pending = challenge();
  const commands: CompiledQuery[] = [];
  let stored: Buffer;
  const database = testDatabase((query) => {
    commands.push(query);
    if (query.sql.startsWith("INSERT")) {
      stored = Buffer.from(query.parameters.find(Buffer.isBuffer)!);
      return [{}];
    }
    if (query.sql.startsWith("UPDATE")) return [{ challengeCiphertext: stored }];
    return [];
  });
  const store = new SubscriptionGraphStore(database, settings);
  try {
    const handle = await store.create(session, key, pending);
    assert.match(handle, /^[A-Za-z0-9_-]{43}$/);
    const first = await store.claim(session, key, handle);
    assert.equal(first.status, "claimed");
    assert.deepEqual(first.pending, pending);
    await assert.rejects(store.claim({ ...session, objectId: randomUUID() }, key, handle), /Invalid Graph transaction/);
    await assert.rejects(store.claim(session, "another-synthetic-key", handle), /Invalid Graph transaction/);
    await assert.rejects(store.claim(session, key, randomBytes(32).toString("base64url")), /Invalid Graph transaction/);
    const last = await store.create(session, key, pending);
    assert.notEqual(last, handle);
    const inserts = commands.filter((command) => command.sql.startsWith("INSERT"));
    assert.notDeepEqual(inserts[0].parameters.find(Buffer.isBuffer), inserts[1].parameters.find(Buffer.isBuffer));
    const secrets = [settings.secret, key, handle, last, pending.pollSecret, pending.provisionalConnectionSession, pending.loginUrl];
    for (const { sql: statement, parameters } of commands) {
      for (const value of [statement, ...parameters]) {
        const bytes = Buffer.isBuffer(value) ? value : Buffer.from(String(value));
        assert.ok(secrets.every((secret) => !bytes.includes(Buffer.from(secret))));
      }
    }
  } finally { await database.destroy(); }
});

/** 実行用の最小権限でSQL期限・本人隔離・並行照会・再開の一回消費を確認します。 */
test("SQLの有効な本人セッションとリースだけがGraph取引を照会・消費できる", localSqlTest, async (context) => {
  const { admin: builder, runtime } = await createLocalSqlTestDatabase(context);
  const session = subject(), userId = randomUUID();
  await sql`INSERT dbo.portalUser(id,name,email,createdAt,updatedAt,entraTenantId,entraObjectId)
    VALUES(${userId},'Example User','fixture@example.invalid',SYSUTCDATETIME(),SYSUTCDATETIME(),${session.tenantId},${session.objectId})`.execute(builder);
  await sql`INSERT dbo.portalSession(id,expiresAt,token,createdAt,updatedAt,userId)
    VALUES(${session.sessionId},DATEADD(hour,1,SYSUTCDATETIME()),${hex()},SYSUTCDATETIME(),SYSUTCDATETIME(),${userId})`.execute(builder);
  const store = new SubscriptionGraphStore(runtime, settings);
  const pending = challenge(), handle = await store.create(session, key, pending);
  for (const changed of ["tenantId", "objectId", "sessionId"] as const) {
    assert.deepEqual(await store.claim({ ...session, [changed]: randomUUID() }, key, handle), { status: "expired" });
  }
  assert.deepEqual(await store.claim(session, "other-synthetic-key", handle), { status: "expired" });
  const claims = await Promise.all([store.claim(session, key, handle), store.claim(session, key, handle)]);
  const acquired = claims.find((entry) => entry.status === "claimed");
  assert.ok(acquired && claims.some((entry) => entry.status === "busy"));
  assert.deepEqual(acquired.pending, pending);
  assert.equal(await store.consume(session, key, handle, randomUUID()), false);
  assert.equal(await store.release(session, key, handle, acquired.lease), true);
  assert.deepEqual(await store.claim(session, key, handle), { status: "busy" });
  // SQL時計でポーリング待機を進め、古いリースが新しい照会を消費できないことを確認します。
  await sql`UPDATE dbo.portalSubscriptionGraphFlow SET availableAt=SYSUTCDATETIME()`.execute(builder);
  const fresh = await store.claim(session, key, handle);
  assert.equal(fresh.status, "claimed");
  assert.equal(await store.consume(session, key, handle, acquired.lease), false);
  const consumed = await Promise.all([store.consume(session, key, handle, fresh.lease), store.consume(session, key, handle, fresh.lease)]);
  assert.equal(consumed.filter(Boolean).length, 1);
  assert.deepEqual(await store.claim(session, key, handle), { status: "expired" });

  const expired = await store.create(session, key, pending);
  await sql`UPDATE dbo.portalSubscriptionGraphFlow SET expiresAt=DATEADD(second,-1,SYSUTCDATETIME())`.execute(builder);
  assert.deepEqual(await store.claim(session, key, expired), { status: "expired" });
  const signedOut = await store.create(session, key, pending);
  await sql`DELETE FROM dbo.portalSession WHERE id=${session.sessionId}`.execute(builder);
  assert.deepEqual(await store.claim(session, key, signedOut), { status: "expired" });
});
