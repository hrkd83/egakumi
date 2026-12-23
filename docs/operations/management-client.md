# Windows 管理VMからの保守操作

[運用手順](README.md) · [担当者本人の接続](management-vm-access.md)

## 管理VMから保守データを取得する

Windows 管理 VM で Azure CLI と SQL Server Management Studio（SSMS）を使います。監査 Blob、Key Vault、Azure SQL へは管理 VM から Private Endpoint 経由で接続します。保守対象のリソース ID は、基盤・アプリの配備出力と保護された運用台帳で照合します。

### Azure CLI と SSMS を用意する

VM のセットアップ担当者が、承認した Azure CLI の x64 MSI と SSMS のオフラインレイアウトを準備します。配布面に示されたバージョンと署名を確認し、組織の承認済み経路で Windows VM に配置します。管理者権限で Azure CLI を導入し、SSMS はオフラインレイアウトから `--noWeb` を指定して導入します。導入後は一般ユーザーのセッションを開き、`az version` と SSMS の「ヘルプ → バージョン情報」で確認します。 [Azure CLI の Windows 版](https://learn.microsoft.com/cli/azure/install-azure-cli-windows?pivots=msi) · [SSMS のオフラインインストール](https://learn.microsoft.com/ssms/install/create-offline)

管理 VM の PowerShell で担当者本人がサインインし、承認済みのテナントとサブスクリプションを照合します。

```powershell
az login --tenant '<AZURE_TENANT_ID>' --output none
az account set --subscription '<AZURE_SUBSCRIPTION_ID>'
az account show --query '{userType:user.type,tenant:tenantId,subscription:id}'
```

本人の認証プロファイルは共有せず、入力と出力は承認済みの保存先で保護します。チェックアウト内で実情報を保存する場合は、ルートの `.local/<environment>/` を使います。ファイルの持ち出しや公開が必要な場合は、内容と転送経路を別途承認します。

### 権限の付与と回収

VM ログイン権限と各保守対象の権限を個別に管理します。責任者は対象、作業時間、付与・回収担当を保護記録に記載し、対象資源の権限だけを本人に付与します。手動の Azure RBAC 割当は自動で期限切れにならないため、今回作成した割当 ID を保存し、作業終了時に削除します。SQL は [DB 単位の付与・回収手順](management-sql-access.md)で扱います。権限付与の前後と回収後に対象操作の可否を確認します。 [VM ログインの手順](management-vm-access.md#付与と接続)

| 操作 | ロールとスコープ | 権限の範囲 |
| --- | --- | --- |
| 監査 Blob | `Storage Blob Data Reader` ／ 対象コンテナー | 対象コンテナー内の Blob の読み取り |
| Key Vault の保守 | 作業に必要な Key Vault データロール ／ 承認された対象 | 非秘密の確認にはメタデータ読み取りを使い、値が必要な作業は別に承認 |
| 保存ログ | `Log Analytics Data Reader` ／ 対象 Workspace | 対象テーブルと行を割当条件で指定 |
| ACA App ライブログ | `appLiveLogs` ／ 対象 App | App・revision・replica の参照、Dev API トークン、console・system ログ |
| ACA App exec | `appExec` ／ 対象 App | App・revision・replica の参照、Dev API トークン、対象コンテナーでのコマンド実行 |
| ACA Job ライブログ | `jobLiveLogs` ／ 対象 Job | Job と子資源の参照、Dev API トークン、稼働中の実行ログ |

### Private Endpoint 経由の保守

管理 VM で、対象資源のサービス名が選定した Private Endpoint の IP に解決されることを照合します。SQL は TCP 1433、監査 Blob と Key Vault は HTTPS 443 の疎通を確認します。

Gateway の本文監査では、[対象の要求を絞り込む手順](gateway-audit-investigation.md)で、必要な権限と取得範囲を確認します。承認された監査 Blob を取得する場合は、対象ストレージとコンテナーを照合し、Azure CLI で `--auth-mode login` を指定します。出力には、保護された新規ファイルを指定します。 [Azure CLI の Blob データ操作](https://learn.microsoft.com/azure/storage/blobs/authorize-data-operations-cli)

```powershell
az storage blob download --auth-mode login --account-name '<AUDIT_STORAGE_ACCOUNT>' --container-name '<AUDIT_CONTAINER>' --name '<BLOB_NAME>' --file '<PROTECTED_OUTPUT_FILE>' --only-show-errors --output none
```

Key Vault の証明書メタデータを確認する場合は、配備記録の Vault と対象証明書名を照合します。 [Azure CLI の Key Vault 証明書](https://learn.microsoft.com/cli/azure/keyvault/certificate#az-keyvault-certificate-show)

```powershell
az keyvault certificate show --vault-name '<KEY_VAULT_NAME>' --name '<CERTIFICATE_NAME>' --query 'attributes.enabled' --output tsv
```

SSMS ではサーバーに Azure SQL の元の FQDN を指定し、認証に **Microsoft Entra MFA**、接続先に承認済みのユーザー DB を指定します。暗号化は **Strict** を選び、サーバー証明書を検証します。SQL の更新で結果保存に失敗した場合は、DB の状態を確認してから再実行を判断します。 [SSMS で Azure SQL に接続する](https://learn.microsoft.com/ssms/quickstarts/ssms-connect-query-azure-sql-database)

### 保存ログとライブ調査

日常の保存ログは Azure ポータルの対象 Workspace の **ログ** から照会します。必要なテーブル・行へのアクセスは Azure の割当条件で制御し、KQL で確認対象を絞ります。対象外のログが Workspace の照会と資源別の「ログ」の双方から取得できないことを確認します。 [Log Analytics の粒度別 RBAC](https://learn.microsoft.com/azure/azure-monitor/logs/granular-rbac-log-analytics)

ライブ調査では、台帳の `managementMaintenance.applicationIds` または `managementMaintenance.jobIds` と、基盤の `managementMaintenance.roleDefinitionIds` を照合します。上位スコープからの継承を確認し、承認した App または Job のみに必要な割当を作ります。Azure CLI の `az containerapp logs show`、`az containerapp exec`、`az containerapp job logs show` を使う場合は、利用する拡張と Dev API への到達を先に確認します。Job ログの CLI は `containerapp` 拡張のプレビュー機能です。実行が終了した Job のログは保存ログで確認します。 [Container Apps のログ](https://learn.microsoft.com/azure/container-apps/log-streaming) · [Container Apps の exec](https://learn.microsoft.com/azure/container-apps/container-console) · [Azure CLI の Job ログ](https://learn.microsoft.com/cli/azure/containerapp/job/logs)

拡張が必要な操作では、承認したバージョンの wheel と依存パッケージを準備し、`az extension add --source '<APPROVED_EXTENSION_WHEEL>'` で導入してから確認します。 [Azure CLI 拡張の導入](https://learn.microsoft.com/cli/azure/azure-cli-extensions-overview)

ログや exec の対象は、承認した revision・replica・container に限定します。exec が使う実行 ID や参照可能な秘密を承認時に確認します。作業後は開いたセッションを終了してロールを回収し、対象外の操作と回収後の新規トークン発行が拒否されることを確認します。 [Microsoft.App の操作権限](https://learn.microsoft.com/azure/role-based-access-control/permissions/compute)

### 実環境の確認結果を記録する

対象、割当スコープ、有効な権限、Private Endpoint の名前解決、許可と拒否、残存セッションの扱いを保護された作業票に記録します。最後に、ゲスト内の Azure CLI をログアウトし、RDP セッション終了と本人の VM ログイン割当の回収を確認します。 [回収と実環境での確認](management-vm-access.md#回収と実環境での確認)

### Portal の公開経路とバックエンドを確認する

公開 Portal の `/api/health` とブラウザーのサインインは、環境が許可する接続元で公開 FQDN にアクセスして確認します。Azure ポータルでは対象 Application Gateway の「バックエンド正常性」を照合します。専用ロールで確認する場合は、対象 Application Gateway の読み取りと `Microsoft.Network/applicationGateways/backendhealth/action` が必要です。 [初回構築の受入](../setup/14-verify-deployment.md) · [Application Gateway のバックエンド正常性](https://learn.microsoft.com/azure/application-gateway/application-gateway-backend-health)
