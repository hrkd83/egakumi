# 管理VMから本人のEntra IDでSQLを保守する

SQLの保守では、管理VMに接続する担当者のMicrosoft Entra IDを使います。Azure RBACによるVMへのログインとSQL Database内の権限は、別々に付与・回収します。管理画面や共有SQLパスワードの開放は不要です。VM接続の準備は[管理VMの一時アクセス](management-vm-access.md)を参照してください。

作業開始前に、依頼番号、担当者本人のテナントとObject ID、対象のDB、必要なオブジェクトと権限、終了予定時刻、付与・回収を行うDBAを保護された運用記録に残します。DBは Core の `gatewayFoundation.databaseId` と `portal.databaseId` を管理 client の構築済み DB 一覧で照合します。別名 `credentials` は Credential Broker の DB、`portal` は Portal の DB です。両方が必要なら DB ごとに承認、付与、回収を行います。

## 初回構築でアプリごとのSQLユーザーを作る

Core の構築後、Gateway や Portal の配備前に、承認された DBA が本人の Entra ID で管理 VM に接続します。SQL 論理サーバーの管理者を `sqlAdministration.entraDbaGroupId` と同じ Entra グループに設定し、Entra 専用認証と Private Endpoint を有効にするのは Core の責務です。DBA は作業時にそのグループの権限を得ます。 [Azure SQL の Entra 認証](https://learn.microsoft.com/azure/azure-sql/database/authentication-aad-overview)

| 管理 client の DB 別名 | Core の構築出力 |
| --- | --- |
| `credentials` | `gatewayFoundation.databaseName`、`gatewayFoundation.schemaIdentity.name` と `clientId` |
| `portal` | `portal.databaseName`、`portal.schemaIdentity.name` と `clientId` |

各 DB について、対応する構築出力を次のバッチに設定し、保護ファイルに保存します。SID にはスキーマ用 UAMI の **Client ID** を使います。バッチは構築DBと `dbo` を照合し、同じ名前と SID の再実行を許可し、既存ユーザーの不一致で停止します。対象 DB 内の `db_owner` はスキーマ更新と実行用 SQL ユーザーの最小権限付与に使用します。 [Azure SQL の CREATE USER](https://learn.microsoft.com/sql/t-sql/statements/create-user-transact-sql?view=azuresqldb-current)

```sql
SET XACT_ABORT ON;
SET NOCOUNT ON;
DECLARE @database sysname = N'<CONSTRUCTED_DB_NAME>';
DECLARE @migration sysname = N'<SCHEMA_IDENTITY_NAME>';
DECLARE @client_id nvarchar(128) = N'<SCHEMA_IDENTITY_CLIENT_ID>';
DECLARE @sid binary(16) = CONVERT(binary(16), TRY_CONVERT(uniqueidentifier, @client_id));
DECLARE @expected_user sysname = CASE
    WHEN @database LIKE N'sqldb-%-credentials' THEN
        N'id-' + SUBSTRING(@database, 7, LEN(@database) - 18) + N'-credential-schema'
    WHEN @database LIKE N'sqldb-%-portal' THEN
        N'id-' + SUBSTRING(@database, 7, LEN(@database) - 13) + N'-portal-schema'
    END;
IF DB_NAME() <> @database OR @expected_user IS NULL OR USER_NAME() <> N'dbo'
    THROW 51000, 'Connect to the selected application database as the DBA.', 1;
IF @migration <> @expected_user OR @migration LIKE N'%[^A-Za-z0-9_-]%'
    OR LEN(@client_id) <> 36 OR @sid IS NULL OR @sid = 0x00000000000000000000000000000000
    THROW 51000, 'Use the schema identity from the selected Core output.', 1;
IF EXISTS (SELECT 1 FROM sys.database_principals WHERE (name=@migration OR sid=@sid)
    AND (name<>@migration OR sid<>@sid OR type<>'E'))
    THROW 51000, 'The existing schema database principal differs.', 1;
DECLARE @statement nvarchar(400);
IF USER_ID(@migration) IS NULL
BEGIN
    SET @statement = N'CREATE USER ' + QUOTENAME(@migration) + N' WITH SID=' + CONVERT(varchar(34), @sid, 1) + N', TYPE=E;';
    EXEC sys.sp_executesql @statement;
END;
IF NOT EXISTS (SELECT 1 FROM sys.database_role_members
    WHERE role_principal_id=DATABASE_PRINCIPAL_ID(N'db_owner') AND member_principal_id=USER_ID(@migration))
BEGIN
    SET @statement = N'ALTER ROLE [db_owner] ADD MEMBER ' + QUOTENAME(@migration) + N';';
    EXEC sys.sp_executesql @statement;
END;
SELECT N'ready' AS [status];
```

管理 client の `--operator-object-id` には DBA 本人の Object ID を指定します。DB ごとに異なる保護入力と出力を使い、`ready` を確認します。管理 VM の接続とファイル配置は[保守操作の手順](management-client.md)に従います。

```bash
/opt/core/maintenance/venv/bin/python -I -B /opt/core/maintenance/management_client.py \
  --operator-object-id '<DBA_OBJECT_ID>' --output '<PROTECTED_RESULT_FILE>' \
  sql-query --database '<DATABASE_ALIAS>' --query-file '<PROTECTED_BOOTSTRAP_SQL_FILE>'
```

通常の再配備では同じ DB 内ユーザーを使います。初回の確認では、両方のスキーマ初期化と再実行が成功し、各 ID が相手側の DB と `master` で管理操作を行えないことを確認します。アプリの実行 ID と Broker 回収 ID にはジョブが必要なオブジェクト権限だけを付与します。ジョブの実行を許された担当者は実行テンプレートを変更できるため、スキーマジョブの開始・変更権限と UAMI の割当権限は配備担当に限定します。 [Container Apps Jobs のアクセス権](https://learn.microsoft.com/azure/container-apps/jobs?tabs=azure-resource-manager)

## 必要なテーブル権限を付与する

DBAは、作業前に担当者本人が対象DBへ接続できないことを確認します。既存のSQLユーザーやEntraグループ経由で接続できる場合は、既存権限を確認してから保守作業を開始します。次は承認された1テーブルの読み取りだけを付与する例です。書き込みやストアドプロシージャ実行は、承認された対象だけへSQL権限を個別に付与します。担当者の識別にはユーザーのObject IDから作ったSQL SIDを使います。アプリ・マネージドIDのSQL SIDにはClient IDを使います。[SQLのCREATE USERとEntraのSID仕様](https://learn.microsoft.com/en-us/sql/t-sql/statements/create-user-transact-sql?view=azuresqldb-current#k-create-a-contained-database-user-from-a-microsoft-entra-principal-without-validation)

復元や誤付与を防ぐため、承認されたDB名・作業名・Object IDを作業記録と照合し、同じDBに同名または同SIDのユーザーがすでにいる場合は停止します。変数を設定したSQL本文は運用環境の保護領域で取り扱います。

```sql
SET XACT_ABORT ON;

DECLARE @expected_db sysname = N'<CONSTRUCTED_DB_NAME>';
DECLARE @task_user sysname = N'<WORK_SQL_USER_NAME>';
DECLARE @operator_object_id nvarchar(4000) = N'<OPERATOR_ENTRA_OBJECT_ID>';
DECLARE @schema_name sysname = N'<APPROVED_SCHEMA>';
DECLARE @table_name sysname = N'<APPROVED_TABLE>';
DECLARE @operator_guid uniqueidentifier = TRY_CONVERT(uniqueidentifier, @operator_object_id);
DECLARE @operator_sid binary(16) = CONVERT(binary(16), @operator_guid);
DECLARE @target nvarchar(517) = QUOTENAME(@schema_name) + N'.' + QUOTENAME(@table_name);

IF DB_NAME() <> @expected_db OR DB_NAME() = N'master'
    THROW 51000, 'Connect to the approved application database.', 1;
IF LEN(@operator_object_id) <> 36 OR @operator_guid IS NULL
    OR @operator_sid = 0x00000000000000000000000000000000
    THROW 51000, 'Use the approved operator object ID.', 1;
IF OBJECT_ID(@target, N'U') IS NULL
    THROW 51000, 'The approved table does not exist.', 1;

BEGIN TRANSACTION;
IF EXISTS (SELECT 1 FROM sys.database_principals WHERE name = @task_user OR sid = @operator_sid)
    THROW 51000, 'Review the existing principal before granting access.', 1;

DECLARE @create nvarchar(max) =
    N'CREATE USER ' + QUOTENAME(@task_user) + N' WITH SID = '
    + CONVERT(varchar(34), @operator_sid, 1) + N', TYPE = E;';
EXEC sys.sp_executesql @create;

DECLARE @grant nvarchar(max) =
    N'GRANT SELECT ON OBJECT::' + @target + N' TO ' + QUOTENAME(@task_user) + N';';
EXEC sys.sp_executesql @grant;
COMMIT TRANSACTION;
```

付与後、担当者は管理VMで本人のAzure CLIセッションを用意し、管理クライアントの `sql-query` を本人のEntra IDで実行します。最初の接続で `SELECT DB_NAME(), USER_NAME();` を実行し、対象DB名と作業用SQLユーザー名を確認します。テーブルの読み取り権限は `SELECT TOP (0)` で照合できます。許可したテーブルへの読み取りが成功し、承認外のテーブルへの同じ操作は拒否されることを確認します。他方の構築DBへの権限も付与していない場合は、そちらへの接続拒否を確認します。 [管理クライアントの引数と保護ファイル](management-client.md#保護された入出力で保守コマンドを実行する)

## 回収して再接続の拒否を確認する

作業が終わったら、担当者はSQLクライアントの接続を閉じます。DBAは同じDB名、作業用SQLユーザー名、本人のObject IDを照合して、その作業のSQLユーザーを削除します。所有オブジェクトなどで回収できなければ、DBAが依存を確認して承認範囲内で解消します。終了予定時刻を過ぎた場合も、回収を作業完了まで遅らせる運用は採りません。

```sql
SET XACT_ABORT ON;

DECLARE @expected_db sysname = N'<CONSTRUCTED_DB_NAME>';
DECLARE @task_user sysname = N'<WORK_SQL_USER_NAME>';
DECLARE @operator_object_id nvarchar(4000) = N'<OPERATOR_ENTRA_OBJECT_ID>';
DECLARE @operator_guid uniqueidentifier = TRY_CONVERT(uniqueidentifier, @operator_object_id);
DECLARE @operator_sid binary(16) = CONVERT(binary(16), @operator_guid);

IF DB_NAME() <> @expected_db OR DB_NAME() = N'master'
    THROW 51000, 'Connect to the approved application database.', 1;
IF LEN(@operator_object_id) <> 36 OR @operator_guid IS NULL
    OR @operator_sid = 0x00000000000000000000000000000000
    THROW 51000, 'Use the approved operator object ID.', 1;

BEGIN TRANSACTION;
IF NOT EXISTS (
    SELECT 1 FROM sys.database_principals WHERE name = @task_user AND sid = @operator_sid AND type = 'E'
)
    THROW 51000, 'Review the expected work principal before removing access.', 1;

DECLARE @drop nvarchar(max) = N'DROP USER ' + QUOTENAME(@task_user) + N';';
EXEC sys.sp_executesql @drop;
COMMIT TRANSACTION;
```

DBAは対象DBに作業用ユーザーと残存セッションがないことを確認します。担当者が閉じられなかった接続が残る場合は、接続先DBと本人のセッションをDBAが確認して、該当セッションだけを終了します。VMログインを回収する前に、回収後の新規SQL接続が拒否されることを確認します。実施時刻と結果は保護された運用記録に残します。[Azure SQLのアクティブセッション終了手順](https://learn.microsoft.com/en-us/azure/azure-sql/database/ransomware-recovery-contain?view=azuresql#action-2-revoke-all-active-sessions-for-suspicious-accounts)
