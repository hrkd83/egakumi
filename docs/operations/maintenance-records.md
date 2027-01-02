# 維持管理資料の世代管理

[初回保管と非公開化](../setup/18-verify-deployment.md#finalize-construction) · [変更前後の共通確認](common.md) · [管理VMへの接続](management-vm-access.md#付与と接続)

第18章の `finalize` が、構築に使用したローカルPCから維持管理資料を保存し、読み戻して照合します。構築用アクセスを終了した後は、管理VMで最新世代を復元してから作業します。作業後に入力や配備記録が変わったら、新しい世代を保存して照合します。

## 保管先と権限

基盤配備で作成する `rg-<stem>-maint` の専用ストレージアカウント `st<compact>ops` に、`maintenance` コンテナーがあります。`<stem>` は環境名と製品名をハイフンで結び、`<compact>` はそこからハイフンを除いた値です。1世代を1個のBlobに保存します。このコンテナーは維持管理資料だけに使います。

- [第05章の権限設定](../setup/05-build-infra.md#maintenance-access)に従い、本人に対象Storageアカウントと子の `construction-complete` コンテナーの設定をAzure管理APIから読み取る権限を付与します。運用時はこのコンテナーのメタデータで第18章の終了とAPIMの世代を確認します。
- Blobデータの権限は `maintenance` コンテナーに限定します。復元・照合を担当する人には `Storage Blob Data Reader`、新しい世代を書き込む人には `Storage Blob Data Contributor` を付与します。
- 本人のAzure CLIでテナントとサブスクリプションを選択します。運用時はStorageのパブリックネットワークアクセスが無効で、標準のBlobホスト名が管理VMから対象のPrivate EndpointのIPに解決されることを確認します。CLIはMicrosoft Entra IDで認証し、HTTPSで接続します。
- 書き込み権限を持つ担当者はCLIの外からBlobを変更・削除できるため、権限の付与期間と対象者を制限します。SHA-256による照合は破損・世代差異の検出に使います。基盤配備でBlobのバージョン管理と、Blob・コンテナーの30日間の論理削除を有効にします。[環境の撤去](teardown.md#撤去する)ではこのStorageも削除されます。撤去完了まで作業に必要なファイルを保持します。撤去後の `params` と `state` の退避は不要です。

## 保管する記録

[保管・復元CLI](../../scripts/operations/maintenance_records.py)は、同じチェックアウトの `.local/<environment>/` から次のファイルを選びます。入力の標準プロファイル、基盤の所有情報とAPIMの構築識別子、Foundryとアプリの配備結果を確認します。すべての記録に環境識別子があるわけではないため、実際の変更結果は各配備手順でも照合します。

| 対象 | 取り扱い |
| --- | --- |
| `params.local.json`、`state/latest.json` | 配備入力・基盤記録として必須。`params.local.json` は[構築用の送信元](construction-access.md#source-ips)を指定した場合も原本全体を保管します。運用時に復元しても一時許可は再開されません。標準設定とモデル一覧は対応する版の公開資材から読み込みます。 |
| `state/foundry-deployment.json`、`state/gateway-deployment.json`、`state/portal-deployment.json` | 配備済みの記録が必要です。Portalは公開ヘルスの確認結果も照合します。 |
| `state/pii-app-deployment.json`、`state/pii-rest-deployment.json` | [PII 専用中継](../setup/15-deploy-gateway.md#pii-relay)のアプリと APIM の接続設定の記録は全環境で必須です。両方の `targetVerified: true` を確認します。 |
| `state/credential-provider-federation.json`、`state/pii-websocket-deployment.json`、`state/portal-api-auth-key.json` | 対象の機能に応じて必須です。Responses WebSocket を有効にした場合は `websocket` の配備記録も確認します。Portalの鍵は世代と版付き参照だけを保管します。 |
| 公開DNS・入口の初期設定、証明書・本文監査・Broker・PII・Portalのビルド、監査Capture、GatewayのAPI公開と再開、管理クライアントの記録 | CLIが列挙したファイルが存在する場合に保管します。 |

秘密入力、認証キャッシュ、`.azure/`、`generated/`、ロック、構築用の一時許可と終了記録、配備計画、`state/operations/` の詳細履歴、`evidence/` は含めません。秘密は承認済みの秘密保管先で管理し、受入・復旧に必要な個別記録は閲覧権限と保存期間を定めます。構築時の `state/construction-access.json` は構築PCに残ります。

## 管理VMで最新版を復元する

本人接続後、同じ版の資材を用意し、リポジトリ直下で実行します。初回は対象環境の記録がまだないチェックアウトを使います。構築時と同じ環境名と製品名を指定すると、本人のAzure CLIが選択しているテナントとサブスクリプションから保管先を特定します。

```powershell
$env:DEPLOY_ENVIRONMENT = '<ENVIRONMENT_NAME>'
$env:DEPLOY_PRODUCT = '<PRODUCT_NAME>'
python -I -B scripts/operations/maintenance_records.py restore --environment "$env:DEPLOY_ENVIRONMENT" --product "$env:DEPLOY_PRODUCT"
python -I -B scripts/operations/maintenance_records.py verify --environment "$env:DEPLOY_ENVIRONMENT"
```

各行の終了コードが `0` で、同じ世代番号が表示されることを確認し、[共通確認](common.md#対象環境と記録を確認する)へ進みます。復元先に同じ内容のファイルがある場合は再利用します。内容が異なる場合は上書きせず停止します。手元の未保存分を保全し、別の新しいチェックアウトで最新世代を復元して、実際の配備と変更履歴を照合してください。

## 更新後に保存する

同じ環境への変更が完了したら、作業に使用した管理VMのチェックアウトで実行します。すでに復元した入力から製品名を取得します。

```powershell
python -I -B scripts/operations/maintenance_records.py save --environment "$env:DEPLOY_ENVIRONMENT"
python -I -B scripts/operations/maintenance_records.py verify --environment "$env:DEPLOY_ENVIRONMENT"
```

各行の終了コードと世代番号を確認します。`state/maintenance-generation.json` に取得・保存した世代番号と照合値が残ります。これを手作業で変更しません。変更がなければ同じ世代を再確認します。

- **別の担当者が先に保存した場合**は、手元の変更を保全し、最新世代と実際の配備を照合します。複数端末のAzure変更は自動的に排他されないため、事前に作業順を調整してください。
- **保存中に通信が切れた場合**は、同じチェックアウトの内容を保持したまま、接続回復後に同じ保存手順を再実行します。CLIは最新世代を読み、内容が一致すれば再利用します。新しい世代のBlobには [条件付き作成](https://learn.microsoft.com/ja-jp/rest/api/storageservices/specifying-conditional-headers-for-blob-service-operations) を使います。
- **復元中に通信や書き込みに失敗した場合**は、保護領域の空き容量と所有者限定の権限を確認し、同じ復元手順を再実行します。新規復元では `params.local.json` を最後に配置します。照合が終わるまで配備には進みません。
