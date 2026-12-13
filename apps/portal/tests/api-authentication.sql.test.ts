import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { test } from "node:test";
import { sql } from "kysely";
import { ApiAuthStore } from "../lib/api-auth/store.ts";
import { createLocalSqlTestDatabase, localSqlTest } from "./helpers/local-sql.ts";

test("初回の接続枠はSQLで本人に一度だけ作られ、解除やログアウト後は再作成できない", localSqlTest, async (context) => {
  const { admin, runtime } = await createLocalSqlTestDatabase(context);
  const tenantId = randomUUID(), objectId = randomUUID(), userId = randomUUID(), sessionId = randomUUID();
  const hash = () => randomBytes(32).toString("hex");
  const binding = { tenantId, objectId, sessionId, hash: hash() };
  await sql`INSERT dbo.portalUser(id,name,email,createdAt,updatedAt,entraTenantId,entraObjectId)
    VALUES(${userId},'Example User','user@example.invalid',SYSUTCDATETIME(),SYSUTCDATETIME(),${tenantId},${objectId})`.execute(admin);
  await sql`INSERT dbo.portalSession(id,expiresAt,token,createdAt,updatedAt,userId)
    VALUES(${sessionId},DATEADD(hour,1,SYSUTCDATETIME()),${hash()},SYSUTCDATETIME(),SYSUTCDATETIME(),${userId})`.execute(admin);

  const store = new ApiAuthStore(runtime);
  const expiry = new Date(Date.now() + 600_000);
  assert.equal(await store.reserveInitialAuthorization({ ...binding, objectId: randomUUID() }, randomUUID(), expiry), undefined);
  assert.equal(await store.reserveInitialAuthorization(binding, randomUUID(), new Date(0)), undefined);
  const attempts = [randomUUID(), randomUUID()];
  const reserved = await Promise.all(attempts.map((attempt) => store.reserveInitialAuthorization(binding, attempt, expiry)));
  assert.equal(reserved.filter(Boolean).length, 1);
  const current = await store.context(binding);
  assert.ok(current);
  const accepted = attempts[reserved.findIndex(Boolean)];
  assert.equal(current.latestAttempt?.toLowerCase(), accepted);
  assert.equal(current.generation, 0);
  assert.equal(current.revision, 0);

  // 解除後の遅い暗号化と、元の認証応答の再試行をいずれも拒否します。
  await store.disconnect(binding);
  assert.equal(await store.saveAuthorization(binding, current, accepted, randomBytes(75), hash(), expiry, expiry), false);
  assert.equal(await store.reserveInitialAuthorization(binding, randomUUID(), expiry), undefined);
  await sql`DELETE FROM dbo.portalSession WHERE id=${sessionId}`.execute(admin);
  assert.equal(await store.context(binding), undefined);
  assert.equal(await store.reserveInitialAuthorization(binding, randomUUID(), expiry), undefined);
});

/** 合成セッションを使い、認証と接続解除のSQL境界を実行ユーザーで確認します。 */
test("API認証取引は一回消費し、解除後は同じ世代と期限切れsnapshotを利用できない", localSqlTest, async (context) => {
  const { admin, runtime } = await createLocalSqlTestDatabase(context);
  const tenantId = randomUUID(), objectId = randomUUID(), userId = randomUUID(), sessionId = randomUUID();
  const hash = () => randomBytes(32).toString("hex");
  const binding = { tenantId, objectId, sessionId, hash: hash() };
  await sql`INSERT dbo.portalUser(id,name,email,createdAt,updatedAt,entraTenantId,entraObjectId)
    VALUES(${userId},'Example User','user@example.invalid',SYSUTCDATETIME(),SYSUTCDATETIME(),${tenantId},${objectId})`.execute(admin);
  await sql`INSERT dbo.portalSession(id,expiresAt,token,createdAt,updatedAt,userId)
    VALUES(${sessionId},DATEADD(hour,1,SYSUTCDATETIME()),${hash()},SYSUTCDATETIME(),SYSUTCDATETIME(),${userId})`.execute(admin);
  const store = new ApiAuthStore(runtime);
  await store.assertReady();
  const attempt = randomUUID(), state = hash(), correlation = hash(), ciphertext = randomBytes(75);
  assert.equal(await store.begin(binding, attempt), 0);
  await store.putTransaction(binding, attempt, 0, state, correlation, ciphertext);
  assert.equal(await store.pendingTransaction(state, hash()), undefined);
  const pending = await store.pendingTransaction(state, correlation);
  assert.equal(pending?.attemptId.toLowerCase(), attempt);
  assert.equal(await store.recordCode(attempt, state, correlation, ciphertext), true);
  assert.equal(await store.recordCode(attempt, state, correlation, ciphertext), false);
  assert.equal(await store.takeTransaction({ ...binding, objectId: randomUUID() }, correlation), undefined);
  assert.equal((await store.takeTransaction(binding, correlation))?.attemptId.toLowerCase(), attempt);
  assert.equal(await store.takeTransaction(binding, correlation), undefined);
  const initial = await store.context(binding);
  assert.ok(initial);
  const validUntil = new Date(initial.now.getTime() + 600_000);
  assert.equal(await store.saveAuthorization(binding, initial, attempt, ciphertext, hash(), validUntil, validUntil), true);
  const operation = randomUUID(), operationHash = hash();
  assert.equal(await store.putOperation(binding, 0, "document", operation, operationHash, ciphertext, validUntil), true);
  assert.deepEqual(Buffer.from((await store.getOperation(binding, 0, "document", operation, operationHash))!), ciphertext);
  assert.equal(await store.getOperation(binding, 0, "realtime", operation, operationHash), undefined);
  const current = await store.context(binding);
  assert.ok(current);
  const lease = randomUUID();
  assert.ok(await store.acquireRefresh(binding, current, lease));
  assert.equal(await store.acquireRefresh(binding, current, randomUUID()), undefined);
  await store.disconnect(binding);
  assert.equal((await store.context(binding))?.generation, 1);
  assert.equal(await store.getOperation(binding, 0, "document", operation, operationHash), undefined);
  assert.equal(await store.saveRefresh(binding, current, lease, ciphertext, validUntil), false);
  assert.equal((await store.claimCallStop(hash(), ciphertext, new Date(initial.now.getTime() - 1000), validUntil)).ciphertext, undefined);
  const cleanup = hash();
  assert.ok((await store.claimCallStop(cleanup, ciphertext, validUntil, validUntil)).ciphertext);
  assert.equal((await store.claimCallStop(cleanup, ciphertext, validUntil, validUntil)).ciphertext, undefined);
  await store.finishCallStop(cleanup, true);
  assert.equal((await store.claimCallStop(cleanup, ciphertext, validUntil, validUntil)).confirmed, true);
});
