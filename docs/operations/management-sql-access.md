# 管理VMから本人のEntra IDでSQLを保守する

SQLの保守では、管理VMに接続する担当者のMicrosoft Entra IDを使います。Azure RBACによるVMへのログインとSQL Database内の権限は、別々に付与・回収します。管理画面や共有SQLパスワードの開放は不要です。VM接続の準備は[管理VMの一時アクセス](management-vm-access.md)を参照してください。

作業開始前に、依頼番号、担当者本人のテナントとObject ID、対象のDB、必要なオブジェクトと権限、終了予定時刻、付与・回収を行うDBAを保護された運用記録に残します。DBは Core の `gatewayFoundation.databaseId` と `portal.databaseId` を管理 client の構築済み DB 一覧で照合します。別名 `credentials` は Credential Broker の DB、`portal` は Portal の DB です。両方が必要なら DB ごとに承認、付与、回収を行います。

## 初回構築時のSQLユーザー

共用SQLサーバーのEntra管理者は構築時に指定するDBAグループです。GatewayとPortalの配備では、承認済み経路から接続するDBAが対象DBの移行用IDに作業中だけ権限を付与します。通常保守では、DBA が作業者本人に必要な操作だけを許可します。 [Gateway配備](../setup/11-deploy-gateway.md) · [Portal配備](../setup/12-deploy-portal.md)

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

付与後、Windows管理VMのSSMSでサーバーの標準SQLホスト名と対象DBを指定し、本人のMicrosoft Entra認証で接続します。`SELECT DB_NAME(), USER_NAME();` で接続先を確認し、許可したテーブルの読み取り、承認外のテーブルと他方DBの拒否を確認します。 [Windows管理クライアント](management-client.md)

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
