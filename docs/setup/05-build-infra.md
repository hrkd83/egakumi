# 05. azd upで共用基盤を構築する

前：[04. 構築パラメーター](04-params.md) · [README](../../README.md) · 次：[06. 基盤の構築結果を確認する](06-verify-infra.md)

第04章で検査したparamsを使って、`azd up` で共用基盤を作ります。ネットワーク、APIM、Foundryのアカウントとプロジェクト、Portal用の初期Container App、Portal・Broker用のDB、各用途のマネージドIDとWindows管理VMを配備します。`azd provision` でも同じ工程を実行できます。

この章の`azd up`から基盤リソースの作成と課金が始まります。事前準備で別途作成した公開DNS等の費用は[第02章](02-public-dns.md)で確認します。 [費用の目安](../../README.md#費用を確認する) · [構成と設定項目](../reference/configuration/config-options.md)

承認済み踏み台を使う場合は `management.accessMode=private` と `management.rdpSourceCidrs` を指定します。公開例の `bastion` は、専用のAzure Bastionと承認済みHTTPS接続元を設定します。Windows管理VMへのRDPは選択した踏み台の送信元からVMのプライベートIPへのTCP 3389に限定します。 [Windows管理VMへの接続](../operations/management-vm-access.md)

通常の再配備では、現在の `params.local.json` と構築資材から適用する構成を決めます。前回の容量設定や VM の識別子を一致条件にせず、Azure 上で現在の所有者、依存先、監査の保持設定と収集経路を確認します。同じ実行中に VM が入れ替わった場合、別環境や撤去済みの APIM を選んだ場合、保持を弱める場合は停止します。

再開や[撤去](../operations/teardown.md)には対象を特定する記録が必要です。管理リソースグループの回収記録と保護された配備出力は保管してください。

## 5-1. 実行フォルダと入力を確認する

第01章でcloneしたリポジトリのルート（`azure.yaml`のあるフォルダ）で操作します。新しいターミナルを使う場合は、自社の設定表から第01章の`DEPLOY_*`変数を設定し直してください。

Firewall CA 用の `/27` はVNetの空き範囲から自動で割り当てます。IP計画で配置先を固定する場合は、下の検査を実行する前に、その範囲を指定してください。 [Firewall CA用サブネットの任意指定](../reference/architecture/firewall-ca-lifecycle.md#初回発行)

日本語の監視通知を使う場合、送信専用の `NotificationSenderSubnet` には `network.subnetPrefixes.mail` に明示した `/27` を使います。Firewall CA用とは別の範囲を確保します。[既存の割り当ての照合](04-params.md#notification-existing-network)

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

再配備時は、VNetのアドレス空間と既存の全サブネットの名前・CIDRをAzureの現状と照合します。新たに `mail` を追加する場合も、ほかのサブネットのアドレスは変更しません。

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

<a id="notification-foundation"></a>

### 通知の共用基盤と既存環境の更新

初回は[第04章](04-params.md)で送信ドメイン、保管地域と `network.subnetPrefixes.mail` を確認し、`monitoring.notificationSettings.phase` を `prepare` にします。この段階で専用の Email Communication Services と送信ドメインを登録します。

`monitoring.notificationSettings` を指定した環境では、段階にかかわらず、この章で送信用のサブネット、NSG、ルート、実行環境の通信経路を用意します。[第08章](08-notification-delivery.md)では、リンク先の専用ACS 1ホストへのFirewall許可を追加し、通知ジョブを配備します。新規構築では第08章で定期配信を開始するまで、Azure Monitorで検知状況を確認します。

**専用ACSにリンク済みで定期配信前の環境**では、`phase` を `link` に保ちます。[既存の割り当て](04-params.md#notification-existing-network)と新しい入力を照合し、VNetと全サブネットの既存アドレスを維持します。送信経路または[基盤の出力](../../infra/main.bicep) `notificationPlan` がない旧構成では、同じ環境でこの章の `azd up` を1回実行して差分を適用します。既に送信用のサブネットがあれば、同じ `/27` を使います。

**送信用サブネットと `notificationPlan` がそろっている既存環境**では、この章を再実行する必要はありません。DNS検証と専用ACSへのリンクが済んでいれば[第08章](08-notification-delivery.md)へ進みます。未完了なら先に[第07章](07-notification-dns.md)を完了します。準備済みの環境で標準メールの経路が残っている場合、`azd up` は監視基盤の再配備前に停止します。

**まだ `notificationPlan` がない旧環境**では、[第04章](04-params.md#日本語の監視メールの構築入力を設定する)で通知設定と送信用アドレス範囲を確認してから、この章で基盤を更新します。既存の監視規則を読み取り、アクショングループの指定が残る規則とその規則専用のログ読取権限は増分配備の対象から外します。該当する規則の検知条件・送信先は現状を維持します。公開入口の再開時と Firewall CA の単独再開時も対象を再確認し、一覧を取得できないときは処理を止めます。標準メールの解除は第08章の日本語通知の有効化と同じ操作で行います。

[第06章](06-verify-infra.md)で更新後の基盤と `notificationPlan` を照合します。DNS検証、ACSリンク、イメージの取り込みが済んでいれば、結果を確認して[第08章の個別配備](08-notification-delivery.md)へ進みます。

**再適用は共用基盤全体に影響します。** [実行前後の処理](../../scripts/deployment/lifecycle.py)は監視・監査、証明書、Application Gatewayや公開DNSも対象とし、期限切れのビルド用資源、残ったCapture用一時権限、Firewall CA初回発行用のジョブ・ID・権限も自動回収します。既存の運用資源が維持されることを確認し、意図しない削除、置換、手動設定の上書きがあれば止めてください。

既に日本語の定期配信を開始している場合は `phase` を `live` に保ちます。再適用の前後で監視規則、標準メールの解除状況、稼働中の通知ジョブと配信状態を照合します。標準メールの解除後でも配信状態が `paused` または不明なら、再適用を止めて[第08章の個別配備](08-notification-delivery.md)を再開します。宛先や通知用イメージの更新も第08章で行います。

通知用のサービス名は[命名規則](../reference/configuration/parameters.md#通知用のサービス名)に従いBicepが生成します。既存の同名資源がある場合は、この環境の通知専用であることを確認します。共用ACSなどと名前が衝突する場合は、既存の設定を上書きせず、配備を止めて所有関係を確認します。

### 基盤全体の変更範囲を確認する

Entra アプリを登録済みの環境に再適用する場合は、同じ環境、APIM インスタンス、公開ホスト名を維持します。先行配備で基盤の記録が更新されるため、実行前に [3件の認証用 ID と APIM のフェデレーション設定](../operations/portal-authentication.md)を保護領域に記録します。再配備の前後で [第12章の照合](12-entra-graph.md)と Web 戻り先の比較を行います。既存のマネージド ID が見つからない場合は、同名で作り直す前に停止してください。再作成すると Principal ID が変わります。

この章で PII 入力マスキングの検査記録を保持する Cosmos DB と Private Endpoint を作成します。Broker の実行 ID が検査記録を読み書きし、Azure Language でテキストを検査できる権限も基盤で準備します。既存環境へ初めてこの方式を適用する場合は、同じ環境の基盤をこの章で更新し、更新後の配備記録を使って第15章の Broker、APIM ポリシーの順に反映します。 [第15章の Gateway 配備](15-deploy-gateway.md) · [検査記録の内容](../../apps/credential-broker/README.md#piiの検査記録)

Azure の推奨略称を使い、Azure Cosmos DB for NoSQL のアカウントを `cosno-<stem>-pii`、そのデータベースを `cosmos-<stem>-masking` と命名します。検査記録を保存するコンテナー名は `receipts` です。 [Azure リソース名の推奨される省略形](https://learn.microsoft.com/ja-jp/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations#databases)

`azd up` は、資材に固定されたコンテナーイメージを GitHub Container Registry から Azure の非公開 ACR に取り込み、Firewall の TLS 検査用 CA 証明書の初回発行と中間 CA の定期更新に使います。 [配置と構築順序](../reference/architecture/firewall-ca-lifecycle.md)

ルート CA の自動更新は既定で無効です。[第04章](04-params.md)で対応版と追加権限を確認して `network.firewallRootRotationEnabled` を `true` にした場合、Application Gateway と公開 DNS の構築後、定期ジョブを配備する段階で有効になります。初回発行ジョブでは世代交代を行いません。

証明書と本文監査の専用イメージは、専用サブネットの短命LinuxビルドVMから非公開ACRに登録します。GatewayとPortalのイメージもそれぞれの配備時にこの方式で登録します。Linux上でビルドとローカルイメージIDの照合を済ませてから、その試行専用のマネージドIDにリポジトリを限定した一時書き込み権限を付与します。配備主体には対象ビルド資源の作成・削除、対象サブネットへの接続、`rg-<stem>-id` での試行専用IDの作成・割り当て・削除、条件付きロールの作成・回収が必要です。Firewall CAイメージの取り込みには対象ACRの `Microsoft.ContainerRegistry/registries/importImage/action` が必要です。 [ACRのABACリポジトリ権限](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-abac-repository-permissions)

基盤構築担当者がDNS用サブスクリプションのゾーン一覧とチャレンジ用CNAMEを読み取れること、公開ゾーンのAエイリアスを設定・読み戻しできること、証明書用のACA Jobに既存のUAMIを割り当てられることを確認します。UAMIの割り当てに使える組み込みロールは `Managed Identity Operator` です。`azd up` はゾーンとCNAMEを読み戻し、不足や不一致があれば構築前に停止します。 [DNSの照合結果](02-public-dns.md) · [UAMIの確認結果](03-dns-identity.md)

新規構築時のAzure Monitorの規則は検知と記録に使います。標準メールのアクショングループは作成しません。既存環境では[通知の共用基盤と既存環境の更新](#notification-foundation)に従い、旧メール経路を第08章の切替まで維持します。

`azd up` は基盤リソースを作る前に、必要なリソースプロバイダーと機能の登録を済ませ、Windows管理VMと一時LinuxワーカーのSKU・OSイメージ・追加vCPU枠を確認します。ワーカーのためにホスト暗号化の登録状態も確認します。

`monitoring.notificationSettings.phase` が `prepare`、`link`、`live` のいずれかのときは、同じ処理で `Microsoft.Communication` の登録を確認します。未登録なら登録し、`Registered` になるまで待ちます。`register-providers` で登録だけを先に行う場合も同じ条件です。メール用DNSレコードは初回の基盤構築が終わってから[第07章](07-notification-dns.md)で登録します。

標準プロファイルは、Broker DB を初回に作成する際、対象サブスクリプション・リージョンと選択した SKU の両方で利用可能な場合にゾーン冗長を有効にします。Azure が利用不可と明示した場合は無効で作成し、可否を判定できない場合は配備を停止します。再配備では既存 DB のゾーン冗長設定を確認して維持します。判定は `capacity.json` の `sqlZoneRedundancy` に記録します。ゾーン冗長が要件の環境では、必要に応じて SQL Database の「ゾーン冗長アクセス（Availability Zones）」を申請してください。 [Azure SQL Database のクォータ申請](https://learn.microsoft.com/ja-jp/azure/azure-sql/database/quota-increase-request?view=azuresql#ゾーン冗長アクセス)

監視基盤の配備では、資材が定義した診断設定の分類と転送先を検査します。Azure Policy などが作成する共通基盤への診断設定は、共通基盤側で管理します。 [監査ログの変換範囲](../testing/log-privacy.md#企業共通監査の別workspace)

Firewall CA の初回 Job を起動する前に、ワーカー用 NSG とルート・中間 CA 用 Key Vault の診断設定を作成します。3件の送信先は、構築対象の Log Analytics ワークスペースです。 [Firewall CA の初回発行](../reference/architecture/firewall-ca-lifecycle.md#初回発行)

公開 TLS と Firewall CA の正常終了を記録するルールにはそれぞれ専用のマネージド ID を使います。先行する監視基盤の配備で、構築対象の Log Analytics ワークスペースの `ContainerAppConsoleLogs` に読み取りを限定して付与し、その後に記録用のルールを作成します。日々の更新状況は[第08章](08-notification-delivery.md)の配備後に[証明書日報](../operations/secrets-and-certificates.md#証明書-job-の正常通知を確認する)で確認します。 [ログ検索アラートの読み取り権限](https://learn.microsoft.com/azure/azure-monitor/alerts/alerts-troubleshoot-log#the-query-couldnt-be-validated-since-you-need-permission-for-the-logs)

### 本文監査の初回構築

`azd up` は、監査 Storage と Event Hubs 名前空間を作成してから、Azure CLI の配備者で Capture を設定します。配備者の書き込み権限が不足している場合は、プラットフォーム監査 Storage アカウント1件に、コンテナーとBlobの書き込みだけを許可するCapture配備用ロールを一時付与し、権限の反映を確認してから Capture を配備します。既存の権限で足りる場合はその権限を使います。 [Captureの配備に必要な権限](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)

資材は、Capture の配備が成功・失敗したどちらの場合も、今回付与した割り当てを回収し、削除を読み戻します。中断で回収を確認できなかった場合は、次回の `azd up` が保護された記録と Azure の割り当てを照合して回収します。

本文アーカイブは、Capture の有効化と一時権限の回収を確認してから、保持ポリシーを適用します。Azure は Capture の有効化時に保存先を検査します。保持ポリシーの適用と読み戻しが終わった後に、監査中継に送信権限を付与して配備します。 [Capture の保存先の要件](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)

### SQLの基盤を準備する

共用SQLサーバーのEntra管理者には、構築時に指定したDBAグループを設定します。`azd up` はサーバー、両DB、Private Endpoint、Private DNS、用途別IDを準備します。[配備端末の準備](13-prepare-management-vm.md)でDBAが承認済みのPrivate Endpoint経路から本人認証できることを確認してから、[Gateway配備](15-deploy-gateway.md)と[Portal配備](16-deploy-portal.md)で対象DBごとにSQLユーザーの作成、スキーマ移行、実行用権限の設定を行います。 [SQLのプライベート接続](../reference/architecture/sql-connectivity.md)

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

次：[06. 基盤の構築結果を確認する](06-verify-infra.md)
