# 05. azd upで共用基盤を構築する

前：[04. 構築パラメーター](04-params.md) · [README](../../README.md) · 次：[06. 基盤の構築結果を確認する](06-verify-infra.md)

第04章で検査したparamsを使って、`azd up` で共用基盤を作ります。ネットワーク、APIM、Foundryのアカウントとプロジェクト、Portal用の初期Container App、Portal・Broker用のDB、各用途のマネージドIDとWindows管理VMを配備します。`azd provision` でも同じ工程を実行できます。

全環境で [第04章の `network.subnetPrefixes.pii`](04-params.md#responses-websocket-preparation) に指定した `/26` に PII 専用中継の内部環境を作ります。専用アプリの配備と APIM の内部接続の準備は[第15章](15-deploy-gateway.md#pii-relay)で行います。

Responses WebSocket も使う場合は、`gateway.responsesWebSocketEnabled=true` で初回の `azd up` を実行し、監査中継の転送を準備します。第15章での開通時に基盤を再配備する必要はありません。

この章の`azd up`から基盤リソースの作成と課金が始まります。事前準備で別途作成した公開DNS等の費用は[第02章](02-public-dns.md)で確認します。 [費用の目安](../../README.md#費用を確認する) · [構成と設定項目](../reference/configuration/config-options.md)

承認済み踏み台を使う場合は `management.accessMode=private` と `management.rdpSourceCidrs` を指定します。公開例の `bastion` は、専用のAzure Bastionと承認済みHTTPS接続元を設定します。Windows管理VMへのRDPは選択した踏み台の送信元からVMのプライベートIPへのTCP 3389に限定します。 [Windows管理VMへの接続](../operations/management-vm-access.md)

通常の再配備では、現在の `params.local.json` と構築資材から適用する構成を決めます。前回の容量設定や VM の識別子を一致条件にせず、Azure 上で現在の所有者、依存先、監査の保持設定と収集経路を確認します。同じ実行中に VM が入れ替わった場合、別環境や撤去済みの APIM を選んだ場合、保持を弱める場合は停止します。

再開や[撤去](../operations/teardown.md)には対象を特定する記録が必要です。管理リソースグループの回収記録と保護された配備出力は保管してください。

従来の手順で構築を始めた環境は、[第13章の移行時の引き継ぎ](13-prepare-management-vm.md#existing-handoff)で作業PCに記録を集約してから再配備します。維持管理資料の専用ストレージがない環境では、構築用アクセスの状態確認やSQL接続確認も実行できません。

## 5-1. 実行フォルダと入力を確認する

第01章でcloneしたリポジトリのルート（`azure.yaml`のあるフォルダ）で操作します。新しいターミナルを使う場合は、自社の設定表から第01章の`DEPLOY_*`変数を設定し直してください。

Firewall CA 用の `/27` はVNetの空き範囲から自動で割り当てます。IP計画で配置先を固定する場合は、下の検査を実行する前に、その範囲を指定してください。 [Firewall CA用サブネットの任意指定](../reference/architecture/firewall-ca-lifecycle.md#初回発行)

構築中にAzure DNS、ACME、非公開ACR、Key Vaultへ到達できる経路を確保します。 [基盤の通信要件](../reference/architecture/network-communication-requirements.md)

```sh
cd '<任意のクローン先ディレクトリ>'
umask 077
export DEPLOY_LOCAL_DIRECTORY="$(pwd)/.local/${DEPLOY_ENVIRONMENT}"
export DEPLOY_PARAMS_FILE="$DEPLOY_LOCAL_DIRECTORY/params.local.json"
export WORKFORCE_CONFIG="$DEPLOY_PARAMS_FILE"
export BICEP_CLI="${BICEP_CLI:-${AZURE_CONFIG_DIR:-$HOME/.azure}/bin/bicep}"

git status --short --branch
python3 scripts/deployment/lifecycle.py validate
```

WindowsのPowerShellでは、第01章で設定した環境変数を使います。

```powershell
$env:DEPLOY_PARAMS_FILE = Join-Path $PWD ".local/$env:DEPLOY_ENVIRONMENT/params.local.json"
$env:WORKFORCE_CONFIG = $env:DEPLOY_PARAMS_FILE
git status --short --branch
python -B scripts/deployment/lifecycle.py validate
```


`valid: true` と、出力された5つのリソースグループ名が構築対象の環境名・製品名に対応していることを確認します。続けて、第04章で記入したDNS用サブスクリプション、検証専用ゾーン、UAMIとCNAMEの宛先を控えと照合します。 [DNSの入力項目](04-params.md#証明書検証の公開dns設定)

検証出力の `subnets` には、params の `network.subnetPrefixes` のキーごとに、Azure に作成されるサブネット名 `name` と CIDR `addressPrefix` が表示されます。名称は対応表、CIDR は決定した IP 計画と照合します。 [サブネット名と params のキーの対応表](../reference/configuration/parameters.md#公開例のvnet割り当て)

再配備時は、VNetのアドレス空間と既存の全サブネットの名前・CIDRをAzureの現状と照合します。

## 5-2. Azure CLIとazdの両方へログインする

```sh
az login --tenant "$DEPLOY_TENANT_ID"
az account set --subscription "$DEPLOY_SUBSCRIPTION_ID"
az account show --query '{subscriptionId:id,tenantId:tenantId}' -o json

azd auth login --tenant-id "$DEPLOY_TENANT_ID"
azd auth login --check-status
```

WindowsのPowerShellの場合

```powershell
az login --tenant $env:DEPLOY_TENANT_ID
az account set --subscription $env:DEPLOY_SUBSCRIPTION_ID
az account show --query '{subscriptionId:id,tenantId:tenantId}' -o json
azd auth login --tenant-id $env:DEPLOY_TENANT_ID
azd auth login --check-status
```


`az` と `azd` の両方に同じ配備者アカウントでログインし、Tenant／Subscriptionがparamsと一致することを確認します。`DEPLOY_LOCATION`はネットワーク等の配置先で、Foundryの配置先はparamsの別項目です。

## 5-3. azd環境を作る

初めて使うcloneで、新しいazd環境を作成します。azd環境名はparamsの`environmentName`と同じ値にします。

```sh
azd env new "$DEPLOY_ENVIRONMENT"
azd env set AZURE_TENANT_ID "$DEPLOY_TENANT_ID"
azd env set AZURE_SUBSCRIPTION_ID "$DEPLOY_SUBSCRIPTION_ID"
azd env set AZURE_LOCATION "$DEPLOY_LOCATION"
```

WindowsのPowerShellの場合

```powershell
azd env new $env:DEPLOY_ENVIRONMENT
azd env set AZURE_TENANT_ID $env:DEPLOY_TENANT_ID
azd env set AZURE_SUBSCRIPTION_ID $env:DEPLOY_SUBSCRIPTION_ID
azd env set AZURE_LOCATION $env:DEPLOY_LOCATION
```


同じcloneの作業を再開する場合は、既存環境を確認して`azd env select "$DEPLOY_ENVIRONMENT"`を使います。別環境の値を上書きしません。選択と入力は`.azure/`へ保存されますが、ローカルparams・secretの代わりにはなりません。

<a id="foundation-deployment"></a>

## 5-4. azd upを実行する

進捗は `azd up` の出力か Azure ポータルの「デプロイ」で確認します。同じ環境の操作ロックを使うコマンドは、照会も含めて後処理の終了まで並行して実行しないでください。

基盤配備後の `postprovision` は、別の処理が環境ロックを保持している場合だけ、約30秒を目安にロックの取得を再試行します。配備名と生成したARM入力の照合には、さらに時間がかかる場合があります。待機前後で両方が一致すれば、公開入口、DNS、Firewall CAの定期更新までを同じロック内で一度だけ処理し、成否にかかわらず生成入力を回収します。

待機時間を超えた場合や待機中に配備名・入力が変わった場合は、後処理を開始せず、別の処理が使う可能性のある入力を残します。ロックファイルは削除しません。並行した作業の終了と配備履歴を確認し、今回の未使用の生成入力だけを[手順に従って回収](../operations/teardown.md)してから、同じ環境で `azd up` を再実行します。

初期構築の途中で再配備する場合、`azd up` は 5-5 で開いた一時許可を構築記録と照合し、自動で回収してから基盤を配備します。SQL の構築用ファイアウォール規則を削除してから公開アクセスを無効にします。事前に手動で `close` を実行する必要はありません。再配備後も作業PCから直接接続する場合は 5-5 に進みます。配備が中断した場合も、自動で再公開しません。

<a id="notification-foundation"></a>

### Azure Monitorの監視と通知を構築する

`azd up` は `rg-<stem>-monitor` にアクショングループ `ag-<stem>-ops` を作成し、[第04章](04-params.md)の `monitoring.operatorEmailAddresses` をメール受信者に設定します。各監視規則はこのグループに直接通知します。通知はMicrosoftの標準メールです。構築中からアラートが届く場合があります。

`Microsoft.Dashboard` を[プロバイダー登録](../operations/deployment.md#リソースプロバイダーの登録)の対象に含め、監視グループに Azure Monitor 組み込みの Grafana ダッシュボード `dash-<stem>-health` の枠を用意します。**初回は空の状態で構いません。** Gateway と Portal の配備後に[第17章](17-deploy-dashboard.md)で画面を設定します。基盤を再配備しても既存の画面定義は上書きしません。

調査用の[共有ブック](../operations/azure-monitor.md#共有ブックで調査する) `日次点検 - <stem>` はこの章で作成・更新します。後続の章で配備するアプリやジョブは、初回稼働まで系列が空になるか取得エラーが表示されることがあります。

**配備中にメールアドレスの確認を求められたら、[第07章](07-notification-recipients.md)に従って対応します。** 受信を待つ間も基盤の配備と[第06章](06-verify-infra.md)の照合を進められます。[第08章](08-notification-test.md)で標準メールの受信を別途確認します。

再適用時にはAzure上の通知先・監視条件と今回の入力の差分を確認します。通知先だけの変更には[運用手順](../operations/platform-settings.md#監視通知先条件を更新しログを点検する)を使えます。

**再適用は共用基盤全体に影響します。** [実行前後の処理](../../scripts/deployment/lifecycle.py)は監視・監査、証明書、Application Gatewayや公開DNSも対象とし、期限切れのビルド用資源、残ったCapture用一時権限、Firewall CA初回発行用のジョブ・ID・権限も自動回収します。既存の運用資源が維持されることを確認し、意図しない削除、置換、手動設定の上書きがあれば止めてください。

### 基盤全体の変更範囲を確認する

Entra アプリを登録済みの環境に再適用する場合は、同じ環境、APIM インスタンス、公開ホスト名を維持します。先行配備で基盤の記録が更新されるため、実行前に [3件の認証用 ID と APIM のフェデレーション設定](../operations/portal-authentication.md)を保護領域に記録します。再配備の前後で [第12章の照合](12-entra-graph.md)と Web 戻り先の比較を行います。既存のマネージド ID が見つからない場合は、同名で作り直す前に停止してください。再作成すると Principal ID が変わります。

この章で PII 入力マスキングの検査記録を保持する Cosmos DB と Private Endpoint を作成します。検査記録の読み書きと Azure Language でのテキスト検査に使う専用中継の実行 ID と権限は第15章で配備します。 [第15章の Gateway 配備](15-deploy-gateway.md#pii-relay) · [検査記録の内容](../../apps/pii-relay/README.md#pii-の検査記録)

Azure の推奨略称を使い、Azure Cosmos DB for NoSQL のアカウントを `cosno-<stem>-pii`、そのデータベースを `cosmos-<stem>-masking` と命名します。検査記録を保存するコンテナー名は `receipts` です。 [Azure リソース名の推奨される省略形](https://learn.microsoft.com/ja-jp/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations#databases)

`azd up` は、資材に固定されたコンテナーイメージを GitHub Container Registry から Azure の非公開 ACR に取り込み、Firewall の TLS 検査用 CA 証明書の初回発行と中間 CA の定期更新に使います。 [配置と構築順序](../reference/architecture/firewall-ca-lifecycle.md)

ルート CA の自動更新は既定で無効です。[第04章](04-params.md)で対応版と追加権限を確認して `network.firewallRootRotationEnabled` を `true` にした場合、Application Gateway と公開 DNS の構築後、定期ジョブを配備する段階で有効になります。初回発行ジョブでは世代交代を行いません。

証明書と本文監査の専用イメージは、専用サブネットの短命LinuxビルドVMから非公開ACRに登録します。GatewayとPortalのイメージもそれぞれの配備時にこの方式で登録します。Linux上でビルドとローカルイメージIDの照合を済ませてから、その試行専用のマネージドIDにリポジトリを限定した一時書き込み権限を付与します。配備主体には対象ビルド資源の作成・削除、対象サブネットへの接続、`rg-<stem>-id` での試行専用IDの作成・割り当て・削除、条件付きロールの作成・回収が必要です。Firewall CAイメージの取り込みには対象ACRの `Microsoft.ContainerRegistry/registries/importImage/action` が必要です。 [ACRのABACリポジトリ権限](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-abac-repository-permissions)

基盤構築担当者がDNS用サブスクリプションのゾーン一覧とチャレンジ用CNAMEを読み取れること、公開ゾーンのAエイリアスを設定・読み戻しできること、証明書用のACA Jobに既存のUAMIを割り当てられることを確認します。UAMIの割り当てに使える組み込みロールは `Managed Identity Operator` です。`azd up` はゾーンとCNAMEを読み戻し、不足や不一致があれば構築前に停止します。 [DNSの照合結果](02-public-dns.md) · [UAMIの確認結果](03-dns-identity.md)

`azd up` は基盤リソースを作る前に、必要なリソースプロバイダーと機能の登録を済ませ、Windows管理VMと一時LinuxワーカーのSKU・OSイメージ・追加vCPU枠を確認します。ワーカーのためにホスト暗号化の登録状態も確認します。

標準プロファイルは、Broker DB を初回に作成する際、対象サブスクリプション・リージョンと選択した SKU の両方で利用可能な場合にゾーン冗長を有効にします。Azure が利用不可と明示した場合は無効で作成し、可否を判定できない場合は配備を停止します。再配備では既存 DB のゾーン冗長設定を確認して維持します。判定は `capacity.json` の `sqlZoneRedundancy` に記録します。ゾーン冗長が要件の環境では、必要に応じて SQL Database の「ゾーン冗長アクセス（Availability Zones）」を申請してください。 [Azure SQL Database のクォータ申請](https://learn.microsoft.com/ja-jp/azure/azure-sql/database/quota-increase-request?view=azuresql#ゾーン冗長アクセス)

監視基盤の配備では、資材が定義した診断設定の分類と転送先を検査します。Azure Policy などが作成する共通基盤への診断設定は、共通基盤側で管理します。 [監査ログの変換範囲](../testing/log-privacy.md#企業共通監査の別workspace)

Firewall CA の初回 Job を起動する前に、ワーカー用 NSG とルート・中間 CA 用 Key Vault の診断設定を作成します。3件の送信先は、構築対象の Log Analytics ワークスペースです。 [Firewall CA の初回発行](../reference/architecture/firewall-ca-lifecycle.md#初回発行)

公開TLSとFirewall CAの更新失敗、期限の接近、定期実行結果の未着をログ検索アラートで監視します。正常時の実行結果は[証明書の運用手順](../operations/secrets-and-certificates.md)に従って確認します。

### 本文監査の初回構築

`azd up` は、監査 Storage と Event Hubs 名前空間を作成してから、Azure CLI の配備者で Capture を設定します。配備者の書き込み権限が不足している場合は、プラットフォーム監査 Storage アカウント1件に、コンテナーとBlobの書き込みだけを許可するCapture配備用ロールを一時付与し、権限の反映を確認してから Capture を配備します。既存の権限で足りる場合はその権限を使います。 [Captureの配備に必要な権限](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)

資材は、Capture の配備が成功・失敗したどちらの場合も、今回付与した割り当てを回収し、削除を読み戻します。中断で回収を確認できなかった場合は、次回の `azd up` が保護された記録と Azure の割り当てを照合して回収します。

本文アーカイブは、Capture の有効化と一時権限の回収を確認してから、保持ポリシーを適用します。Azure は Capture の有効化時に保存先を検査します。保持ポリシーの適用と読み戻しが終わった後に、監査中継に送信権限を付与して配備します。 [Capture の保存先の要件](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)

### SQLの基盤を準備する

共用SQLサーバーのEntra管理者には、構築時に指定したDBAグループを設定します。`azd up` はサーバー、両DB、Private Endpoint、Private DNS、用途別IDを準備します。アプリやジョブは初回から非公開経路を使います。[第13章](13-prepare-management-vm.md)で作業PCからDBA本人の接続を確認し、[Gateway配備](15-deploy-gateway.md)と[Portal配備](16-deploy-portal.md)で対象DBごとにSQLユーザーの作成、スキーマ移行、実行用権限の設定を行います。 [SQLのプライベート接続](../reference/architecture/sql-connectivity.md)

### 基盤構築を実行する

Windows管理VMの初回作成に使うランダムな初期パスワードは、保護された生成ARM入力にのみ渡します。初期化でローカルアカウントを無効化し、後処理で入力を削除します。保守は本人のMicrosoft Entra IDで行います。 [Windows管理VMの復旧](../operations/management-vm-access.md)

```sh
azd up --environment "$DEPLOY_ENVIRONMENT"
echo "終了コード: $?"
```

WindowsのPowerShellの場合

```powershell
azd up --environment $env:DEPLOY_ENVIRONMENT
Write-Output "終了コード: $LASTEXITCODE"
```

<a id="construction-access"></a>

## 5-5. 初期構築中だけ作業PCからの接続を許可する

`azd up` の終了コード `0` を確認します。基盤の配備だけではSQLのパブリックアクセスは有効になりません。作業PCからSQL Private Endpointへ接続できる場合は、SQLの一時許可を省略します。**運用移行後の再配備では、この節の操作は不要です。**

作業PCで[ODBC Driver 18とpyodbc](13-prepare-management-vm.md#13-2-配備ツールを確認する)を確認します。構築先のEntra DBAグループに所属し、対象リソースのネットワーク設定を変更できる本人でAzure CLIにサインインします。

[第04章](04-params.md#construction-sources)の `params.local.json` で `constructionAccess.sourceIps` を指定した場合は、選択した各サービスに同じ一覧を適用します。許可する範囲は列挙した公開IPv4とCIDRだけです。省略時はSQLとHTTPSで別々に送信元を自動検出します。NATやプロキシを共有する場合は同じ外向きIPの他端末にも通信経路が開きます。 [送信元の指定と自動検出](../operations/construction-access.md#source-ips)

既定の対象はSQLだけです。Foundryのモデル配備はAzure管理APIを使うため、推論用エンドポイントの公開は不要です。作業PCからFoundryや監査Blobへ直接接続する場合だけ、[対象サービスの選択](../operations/construction-access.md)に従います。`--service` を指定すると列挙した対象だけを許可するため、SQLも必要な場合は `--service sql` も指定します。HTTPSの自動検出を使う場合は[専用Blobと診断ログの前提](#maintenance-access)を先に確認します。

**既設のSQLを一時許可する場合**は、公開を有効にする前にDBAが管理VMなどからPrivate Endpoint経由で各DBに接続し、`SELECT COUNT(*) FROM sys.database_firewall_rules` が各DBで `0` になることを確認します。既存の許可がある場合や確認できない場合は、SQLの `open` を保留します。

以下はPowerShellの例です。POSIXでは `python` を `python3`、`$env:DEPLOY_PARAMS_FILE` を `$DEPLOY_PARAMS_FILE` に読み替えます。対象を確認してから `--execute` を付けた行を実行し、`status` で実際の設定を確認します。

```powershell
python -I -B scripts/operations/construction_access.py open --config "$env:DEPLOY_PARAMS_FILE"
python -I -B scripts/operations/construction_access.py open --config "$env:DEPLOY_PARAMS_FILE" --execute
python -I -B scripts/operations/construction_access.py status --config "$env:DEPLOY_PARAMS_FILE"
```

通知やEntraの作業待ち、長時間の中断、送信元・対象サービスの変更の前には、次のコマンドで一時許可を閉じ、`status` で確認します。再開時は接続が必要になった時点でこの節の `open` からやり直します。第18章では `finalize` で[構築用アクセスを終了](18-verify-deployment.md#finalize-construction)します。

```powershell
python -I -B scripts/operations/construction_access.py close --config "$env:DEPLOY_PARAMS_FILE" --execute
python -I -B scripts/operations/construction_access.py status --config "$env:DEPLOY_PARAMS_FILE"
```

<a id="maintenance-access"></a>

## 5-6. 維持管理資料の保管先と担当者の権限を確認する

`azd up` で `rg-<stem>-maint` に専用ストレージアカウント `st<compact>ops` と `maintenance` コンテナーを作成します。`<stem>` は環境名と製品名をハイフンで結んだ値、`<compact>` はそこからハイフンを除いた値です。標準ホスト名 `<STORAGE_ACCOUNT_NAME>.blob.core.windows.net` が作業PCでは公開IP、管理VMでは専用のPrivate EndpointのIPに解決されることを確認します。作業PCからの書き込みは[第18章の `finalize`](18-verify-deployment.md#finalize-construction)が一時的に許可して回収します。

以下は権限付与担当者の操作です。ここで対象と手順を確認し、担当者が作業する時間に合わせて権限を付与します。Blob内の資料へのアクセス権とは別に、対象ストレージアカウントとコンテナーの設定をAzure管理APIで読み取れることを確認します。第18章の実行者には、ネットワーク設定の変更と構築終了を示すコンテナーの作成権限が必要です。

**HTTPSの送信元を自動検出する場合だけ**、`rg-<stem>-monitor` のLog Analyticsワークスペース `log-<stem>` で `StorageBlobLogs` を検索する権限が必要です。`constructionAccess.sourceIps` を指定する場合は、この検索権限は不要です。

1. Azureポータルで対象サブスクリプションと `rg-<stem>-maint` を確認し、`st<compact>ops` の **データ ストレージ → コンテナー → maintenance → アクセス制御 (IAM)** を開きます。対象スコープの末尾が `/blobServices/default/containers/maintenance` であることを確認します。
2. **アクセスの確認** で、担当者本人の直接付与・グループ経由・上位スコープからの継承を確認します。保存する本人に必要な権限がない場合は、**追加 → ロールの割り当ての追加** で `Storage Blob Data Contributor` を選択します。**ユーザー、グループ、またはサービス プリンシパル** で対象テナントの本人を選び、Object IDを照合してこのコンテナーだけに割り当てます。復元・照合だけを行う人には `Storage Blob Data Reader` を使います。
3. **ロールの割り当て** で対象者、ロール、スコープが **このリソース** であることを確認します。第18章で保存する本人と管理VMで復元する本人が異なる場合は、それぞれの作業に必要な権限を付与します。割り当ての反映を待ってから本人がAzure CLIでサインインします。
4. 保存・照合後に今回限りの付与を回収し、対象の割り当てが残っていないことを確認します。運用時も管理VMに接続する本人に必要な間だけ付与します。アカウントキーやSASは使いません。

[Blobデータへのアクセス権を割り当てる](https://learn.microsoft.com/ja-jp/azure/storage/blobs/assign-azure-role-data-access) · [維持管理資料の世代管理](../operations/maintenance-records.md)

次：[06. 基盤の構築結果を確認する](06-verify-infra.md)
