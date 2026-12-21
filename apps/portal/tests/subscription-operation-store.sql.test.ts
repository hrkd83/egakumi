import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { test } from "node:test";
import { sql, type CompiledQuery } from "kysely";
import { SubscriptionOperationStore } from "../lib/api-auth/subscription-operation-store.ts";
import { ApiAuthStore } from "../lib/api-auth/store.ts";
import { createLocalSqlTestDatabase, localSqlTest } from "./helpers/local-sql.ts";
import { testDatabase } from "./helpers/recording-sql.ts";

const settings = { gatewayOrigin: "https://gateway.example.invalid", secret: "synthetic-test-only-operation-secret" };
const key = "synthetic-subscription-document-key";
const subject = () => ({ sessionId: randomUUID(), tenantId: randomUUID(), objectId: randomUUID() });
const state = { ticket: "synthetic-ticket.synthetic-signature", operationId: randomUUID() };

test("SQLには暗号化した操作だけを置き、本人・セッション・購読キー・用途・配備・参照の一致を要求する", async (context) => {
  const session = subject();
  const statements: CompiledQuery[] = [];
  let saved: Buffer;
  const database = testDatabase((query) => {
    statements.push(query);
    if (query.sql.startsWith("INSERT")) {
      saved = Buffer.from(query.parameters.find(Buffer.isBuffer)!);
      return [{}];
    }
    // SQLが別の行を返したと仮定し、認証付き復号でも同じ紐付けを検査します。
    return [{ operationCiphertext: saved }];
  });
  context.after(() => database.destroy());
  const store = new SubscriptionOperationStore(database, settings);
  const expiry = Date.now() + 600_000;
  await assert.rejects(store.sealOperation(session, key, "document", { ...state, nested: [key] }, expiry));
  await assert.rejects(store.sealOperation(session, key, "document", state, Date.now()));
  assert.equal(statements.length, 0);
  const handle = await store.sealOperation(session, key, "document", state, expiry);
  assert.match(handle, /^[A-Za-z0-9_-]{43}$/);
  assert.deepEqual(await store.openOperation(session, key, "document", handle), state);
  for (const field of ["sessionId", "tenantId", "objectId"]) {
    await assert.rejects(store.openOperation({ ...session, [field]: randomUUID() }, key, "document", handle));
  }
  await assert.rejects(store.openOperation(session, "other-synthetic-key", "document", handle));
  await assert.rejects(store.openOperation(session, key, "realtime", handle));
  await assert.rejects(store.openOperation(session, key, "document", randomBytes(32).toString("base64url")));
  const other = new SubscriptionOperationStore(database, { ...settings, gatewayOrigin: "https://other.example.invalid" });
  await assert.rejects(other.openOperation(session, key, "document", handle));
  for (const { sql: command, parameters } of statements) {
    assert.match(command, /dbo\.portalSession/);
    assert.match(command, /dbo\.portalUser/);
    assert.match(command, /SYSUTCDATETIME/);
    for (const parameter of [command, ...parameters]) {
      const bytes = Buffer.isBuffer(parameter) ? parameter : Buffer.from(String(parameter));
      assert.ok([settings.secret, key, handle, state.ticket].every((item) => !bytes.includes(item)));
    }
  }
});

test("通話の停止が競合しても送信は一度で、ログアウト後の回収は元のストリームに限る", async (context) => {
  let busy = false, confirmed = false, signedOut = false, sends = 0;
  const database = testDatabase(({ sql: command, parameters }) => {
    if (command.includes("OUTPUT inserted.bindingHash")) {
      if (busy || confirmed || signedOut) return [];
      busy = true;
      return [{}];
    }
    if (command.startsWith("UPDATE")) { busy = false; confirmed = parameters[0] === 1; return []; }
    if (command.startsWith("SELECT stopConfirmed")) return signedOut ? [] : [{ stopConfirmed: confirmed }];
    if (command.startsWith("SELECT 1 WHERE NOT EXISTS")) return signedOut ? [{}] : [];
    throw new Error("Unexpected operation");
  });
  context.after(() => database.destroy());
  const session = subject(), handle = randomBytes(32).toString("base64url");
  const store = new SubscriptionOperationStore(database, settings);
  const send = async () => { sends++; return true; };
  assert.equal(await store.stopRealtimeCall(session, key, handle, async () => false), false);
  assert.equal(await store.stopRealtimeCall(session, key, handle, async () => {
    assert.equal(await store.stopRealtimeCall(session, key, handle, send), false);
    return send();
  }), true);
  assert.equal(await store.stopRealtimeCall(session, key, handle, send), true);
  assert.equal(sends, 1);
  const otherCall = randomBytes(32).toString("base64url");
  signedOut = true;
  assert.equal(await store.stopRealtimeCall(session, key, otherCall, send), false);
  assert.equal(sends, 1);
  assert.equal(await store.stopRealtimeCall(session, key, otherCall, send, { cleanup: true }), true);
  assert.equal(sends, 2);
});

test("期限切れのセッション行が残っても元の通話を回収し、確認済みの停止は再送しない", async (context) => {
  const session = subject(), handle = randomBytes(32).toString("base64url");
  let retained = true, confirmed = false, sends = 0;
  const database = testDatabase(({ sql: command, parameters }) => {
    // Portal の行は存在し、期限だけが過ぎています。SQL 時刻で有効期限を判定する条件だけが成立します。
    const expired = /NOT EXISTS\(SELECT 1 FROM dbo\.portalSession\s+WHERE id=.+? AND expiresAt>SYSUTCDATETIME\(\)\)/.test(command);
    if (command.includes("OUTPUT inserted.bindingHash")) return retained && expired && !confirmed ? [{}] : [];
    if (command.startsWith("UPDATE")) { confirmed = parameters[0] === 1; return []; }
    if (command.startsWith("SELECT stopConfirmed")) return retained && expired ? [{ stopConfirmed: confirmed }] : [];
    if (command.startsWith("SELECT 1 WHERE NOT EXISTS")) return expired ? [{}] : [];
    throw new Error("Unexpected operation");
  });
  context.after(() => database.destroy());
  const store = new SubscriptionOperationStore(database, settings);
  const send = async () => { sends++; return true; };
  assert.equal(await store.stopRealtimeCall(session, key, handle, send), false);
  assert.equal(sends, 0);
  assert.equal(await store.stopRealtimeCall(session, key, handle, send, { cleanup: true }), true);
  assert.equal(await store.stopRealtimeCall(session, key, handle, send, { cleanup: true }), true);
  assert.equal(sends, 1);
  // 別の通話で、定期回収が先に暗号化操作の行を削除した場合も確認します。
  retained = false;
  const other = randomBytes(32).toString("base64url");
  assert.equal(await store.stopRealtimeCall(session, key, other, send), false);
  assert.equal(await store.stopRealtimeCall(session, key, other, send, { cleanup: true }), true);
  assert.equal(sends, 2);
});

test("SQLの最小権限で操作を参照し、期限切れの回収とログアウト時の削除を確認する", localSqlTest, async (context) => {
  const { admin: schemaDb, runtime } = await createLocalSqlTestDatabase(context);
  const session = subject(), userId = randomUUID();
  await sql`INSERT dbo.portalUser(id,name,email,createdAt,updatedAt,entraTenantId,entraObjectId)
    VALUES(${userId},'Example User','operation@example.invalid',SYSUTCDATETIME(),SYSUTCDATETIME(),${session.tenantId},${session.objectId})`.execute(schemaDb);
  await sql`INSERT dbo.portalSession(id,expiresAt,token,createdAt,updatedAt,userId)
    VALUES(${session.sessionId},DATEADD(hour,1,SYSUTCDATETIME()),${randomUUID()},SYSUTCDATETIME(),SYSUTCDATETIME(),${userId})`.execute(schemaDb);
  const store = new SubscriptionOperationStore(runtime, settings);
  const handle = await store.sealOperation(session, key, "document", state, Date.now() + 60_000);
  assert.deepEqual(await store.openOperation(session, key, "document", handle), state);
  await assert.rejects(store.openOperation(session, "other-synthetic-key", "document", handle));
  await sql`UPDATE dbo.portalSubscriptionOperation SET expiresAt=DATEADD(second,-1,SYSUTCDATETIME())`.execute(schemaDb);
  await assert.rejects(store.openOperation(session, key, "document", handle));
  await new ApiAuthStore(runtime).collectExpired(false);
  assert.equal((await sql`SELECT 1 FROM dbo.portalSubscriptionOperation`.execute(schemaDb)).rows.length, 0);
  const call = await store.sealOperation(session, key, "realtime", state, Date.now() + 60_000);
  let sends = 0;
  const send = async () => { sends++; return true; };
  assert.equal(await store.stopRealtimeCall(session, key, call, send), true);
  assert.equal(await store.stopRealtimeCall(session, key, call, send), true);
  assert.equal(sends, 1);
  const expiring = await store.sealOperation(session, key, "realtime", state, Date.now() + 60_000);
  await sql`UPDATE dbo.portalSession SET expiresAt=DATEADD(second,-1,SYSUTCDATETIME()) WHERE id=${session.sessionId}`.execute(schemaDb);
  await sql`UPDATE dbo.portalSubscriptionOperation SET expiresAt=DATEADD(second,-1,SYSUTCDATETIME())`.execute(schemaDb);
  await assert.rejects(store.openOperation(session, key, "realtime", expiring));
  assert.equal(await store.stopRealtimeCall(session, key, expiring, send), false);
  assert.equal(await store.stopRealtimeCall(session, key, call, send, { cleanup: true }), true);
  assert.equal(sends, 1);
  assert.equal(await store.stopRealtimeCall(session, key, expiring, send, { cleanup: true }), true);
  assert.equal(sends, 2);
  await sql`DELETE dbo.portalSession WHERE id=${session.sessionId}`.execute(schemaDb);
  assert.equal((await sql`SELECT 1 FROM dbo.portalSubscriptionOperation`.execute(schemaDb)).rows.length, 0);
});
