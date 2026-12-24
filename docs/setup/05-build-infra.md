# 05. azd upで共用基盤を構築する

前：[04. 構築パラメーター](04-params.md) · [README](../../README.md) · 次：[06. egakumi-apiを登録](06-entra-api.md)

第04章で検査したparamsを使って、`azd up` で共用基盤を作ります。ネットワーク、APIM、Foundryのアカウントとプロジェクト、Portal用の初期Container App、Portal・Broker用のDB、各用途のマネージドIDとWindows管理VMを配備します。`azd provision` でも同じ工程を実行できます。

この章の`azd up`から基盤リソースの作成と課金が始まります。事前準備で別途作成した公開DNS等の費用は[第02章](02-public-dns.md)で確認します。 [費用の目安](../../README.md#費用を確認する) · [構成と設定項目](../reference/configuration/config-options.md)

承認済み踏み台を使う場合は `management.accessMode=private` と `management.rdpSourceCidrs` を指定します。公開例の `bastion` は、専用のAzure Bastionと承認済みHTTPS接続元を設定します。Windows管理VMへのRDPは選択した踏み台の送信元からVMのプライベートIPへのTCP 3389に限定します。 [Windows管理VMへの接続](../operations/management-vm-access.md)

## 5-1. 実行フォルダと入力を確認する

第01章でcloneしたリポジトリのルート（`azure.yaml`のあるフォルダ）で操作します。新しいターミナルを使う場合は、自社の設定表から第1章の`DEPLOY_*`変数を設定し直してください。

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

## 5-4. azd upを実行する

初回は、[第04章](04-params.md)の送信ドメインと保管地域を確認し、`monitoring.notificationSettings.phase` を `prepare` にします。[5-6](#notification-dns)から再実行するときは、その段階で指定した `link` または `job` を維持します。

通知用のサービス名は[命名規則](../reference/configuration/parameters.md#通知用のサービス名)に従いBicepが生成します。既存の同名資源がある場合は、この環境の通知専用であることを確認します。共用ACSなどと名前が衝突する場合は、既存の設定を上書きせず、配備を止めて所有関係を確認します。

Entra アプリを登録済みの環境に再適用する場合は、同じ環境、APIM インスタンス、公開ホスト名を維持します。先行配備で基盤の記録が更新されるため、実行前に [3件の認証用 ID と APIM のフェデレーション設定](../operations/portal-authentication.md)を保護領域に記録します。再配備の前後で [第09章の照合](09-entra-graph.md)と Web 戻り先の比較を行います。既存のマネージド ID が見つからない場合は、同名で作り直す前に停止してください。再作成すると Principal ID が変わります。

この章で PII 入力マスキングの検査記録を保持する Cosmos DB と Private Endpoint を作成します。Broker の実行 ID が検査記録を読み書きし、Azure Language でテキストを検査できる権限も基盤で準備します。既存環境へ初めてこの方式を適用する場合は、同じ環境の基盤をこの章で更新し、更新後の配備記録を使って第12章の Broker、APIM ポリシーの順に反映します。 [第12章の Gateway 配備](12-deploy-gateway.md) · [検査記録の内容](../../apps/credential-broker/README.md#piiの検査記録)

Azure の推奨略称を使い、Azure Cosmos DB for NoSQL のアカウントを `cosno-<stem>-pii`、そのデータベースを `cosmos-<stem>-masking` と命名します。検査記録を保存するコンテナー名は `receipts` です。 [Azure リソース名の推奨される省略形](https://learn.microsoft.com/ja-jp/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations#databases)

`azd up` は、資材に固定されたコンテナーイメージを GitHub Container Registry から Azure の非公開 ACR に取り込み、Firewall の TLS 検査用 CA 証明書の初回発行と中間 CA の定期更新に使います。 [配置と構築順序](../reference/architecture/firewall-ca-lifecycle.md)

ルート CA の自動更新は既定で無効です。[第04章](04-params.md)で対応版と追加権限を確認して `network.firewallRootRotationEnabled` を `true` にした場合、Application Gateway と公開 DNS の構築後、定期ジョブを配備する段階で有効になります。初回発行ジョブでは世代交代を行いません。

証明書と本文監査の専用イメージは、専用サブネットの短命LinuxビルドVMから非公開ACRに登録します。GatewayとPortalのイメージもそれぞれの配備時にこの方式で登録します。Linux上でビルドとローカルイメージIDの照合を済ませてから、その試行専用のマネージドIDにリポジトリを限定した一時書き込み権限を付与します。配備主体には対象ビルド資源の作成・削除、対象サブネットへの接続、`rg-<stem>-id` での試行専用IDの作成・割り当て・削除、条件付きロールの作成・回収が必要です。Firewall CAイメージの取り込みには対象ACRの `Microsoft.ContainerRegistry/registries/importImage/action` が必要です。 [ACRのABACリポジトリ権限](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-abac-repository-permissions)

基盤構築担当者がDNS用サブスクリプションのゾーン一覧とチャレンジ用CNAMEを読み取れること、公開ゾーンのAエイリアスを設定・読み戻しできること、証明書用のACA Jobに既存のUAMIを割り当てられることを確認します。UAMIの割り当てに使える組み込みロールは `Managed Identity Operator` です。`azd up` はゾーンとCNAMEを読み戻し、不足や不一致があれば構築前に停止します。 [DNSの照合結果](02-public-dns.md) · [UAMIの確認結果](03-dns-identity.md)

監視通知先にAzureから確認メールが届いたら、構築中でも送信から30分以内にリンクとOTPで確認します。異常通知の `ag-<stem>-ops` と証明書の正常通知の `ag-<stem>-cert` が対象です。期限切れの場合はAzureポータルの対象Action Groupの「概要」→「通知」→「再送信」を使います。 [証明書Jobの正常通知](../operations/secrets-and-certificates.md#証明書-job-の正常通知を確認する)

`azd up` は基盤リソースを作る前に、必要なリソースプロバイダーと機能の登録を済ませ、Windows管理VMと一時LinuxワーカーのSKU・OSイメージ・追加vCPU枠を確認します。ワーカーのためにホスト暗号化の登録状態も確認します。

`monitoring.notificationSettings.phase` が `prepare` または `link` のときは、同じ処理で `Microsoft.Communication` の登録を確認します。未登録なら登録し、`Registered` になるまで待ちます。`register-providers` で登録だけを先に行う場合も同じ条件です。DNSレコードはこの段階では作成しません。

標準プロファイルは、Broker DB を初回に作成する際、対象サブスクリプション・リージョンと選択した SKU の両方で利用可能な場合にゾーン冗長を有効にします。Azure が利用不可と明示した場合は無効で作成し、可否を判定できない場合は配備を停止します。再配備では既存 DB のゾーン冗長設定を確認して維持します。判定は `capacity.json` の `sqlZoneRedundancy` に記録します。ゾーン冗長が要件の環境では、必要に応じて SQL Database の「ゾーン冗長アクセス（Availability Zones）」を申請してください。 [Azure SQL Database のクォータ申請](https://learn.microsoft.com/ja-jp/azure/azure-sql/database/quota-increase-request?view=azuresql#ゾーン冗長アクセス)

監視基盤の配備では、資材が定義した診断設定の分類と転送先を検査します。Azure Policy などが作成する共通基盤への診断設定は、共通基盤側で管理します。 [監査ログの変換範囲](../testing/log-privacy.md#企業共通監査の別workspace)

Firewall CA の初回 Job を起動する前に、ワーカー用 NSG とルート・中間 CA 用 Key Vault の診断設定を作成します。3件の送信先は、構築対象の Log Analytics ワークスペースです。 [Firewall CA の初回発行](../reference/architecture/firewall-ca-lifecycle.md#初回発行)

公開 TLS と Firewall CA の正常通知には、それぞれ専用のマネージド ID を使います。先行する監視基盤の配備で、構築対象の Log Analytics ワークスペースの `ContainerAppConsoleLogs` テーブルに読み取りを限定して付与し、その後に通知ルールを作成します。 [ログ検索アラートの読み取り権限](https://learn.microsoft.com/azure/azure-monitor/alerts/alerts-troubleshoot-log#the-query-couldnt-be-validated-since-you-need-permission-for-the-logs)

### 本文監査の初回構築

`azd up` は、監査 Storage と Event Hubs 名前空間を作成してから、Azure CLI の配備者で Capture を設定します。配備者の書き込み権限が不足している場合は、プラットフォーム監査 Storage アカウント1件に、コンテナーとBlobの書き込みだけを許可するCapture配備用ロールを一時付与し、権限の反映を確認してから Capture を配備します。既存の権限で足りる場合はその権限を使います。 [Captureの配備に必要な権限](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)

資材は、Capture の配備が成功・失敗したどちらの場合も、今回付与した割り当てを回収し、削除を読み戻します。中断で回収を確認できなかった場合は、次回の `azd up` が保護された記録と Azure の割り当てを照合して回収します。

本文アーカイブは、Capture の有効化と一時権限の回収を確認してから、保持ポリシーを適用します。Azure は Capture の有効化時に保存先を検査します。保持ポリシーの適用と読み戻しが終わった後に、監査中継に送信権限を付与して配備します。 [Capture の保存先の要件](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)

### SQLの基盤を準備する

共用SQLサーバーのEntra管理者には、構築時に指定したDBAグループを設定します。`azd up` はサーバー、両DB、Private Endpoint、Private DNS、用途別IDを準備します。[配備端末の準備](10-prepare-management-vm.md)でDBAが承認済みのPrivate Endpoint経路から本人認証できることを確認してから、[Gateway配備](12-deploy-gateway.md)と[Portal配備](13-deploy-portal.md)で対象DBごとにSQLユーザーの作成、スキーマ移行、実行用権限の設定を行います。 [SQLのプライベート接続](../reference/architecture/sql-connectivity.md)

```sh
azd up --environment "$DEPLOY_ENVIRONMENT"
echo "終了コード: $?"
```

WindowsのPowerShellの場合

```powershell
azd up --environment $env:DEPLOY_ENVIRONMENT
Write-Output "終了コード: $LASTEXITCODE"
```


Windows管理VMの初回作成に使うランダムな初期パスワードは、保護された生成ARM入力にのみ渡します。初期化でローカルアカウントを無効化し、後処理で入力を削除します。保守は本人のMicrosoft Entra IDで行います。 [Windows管理VMの復旧](../operations/management-vm-access.md)

## 5-5. 基盤構築の完了を確認する

1. 基盤構築コマンドの終了コードが `0` であることと、今回の `postprovision` の成功を確認します。
2. 今回更新された `.local/<environment>/state/latest.json` を開き、5つのリソースグループ、APIM、App Gateway、Foundry 4つと Document Intelligence 専用リソースを対象環境と照合します。`outputs.foundryProjects` で `proj-<stem>-language`、`proj-<stem>-audio`、`proj-<stem>-creative`、`proj-<stem>-workflow` がそれぞれ用途に対応する Foundry の配下にあることを確認します。 [Foundryとプロジェクトの配置](../operations/foundry.md#foundryとプロジェクトの配置) · [リソース名と論理キー](../reference/configuration/capacity/foundry.md)
3. `state/latest.json` の `outputs.gatewayFoundation.graphOboIdentity`、`outputs.gatewayFoundation.credentialOidcIdentity`、`outputs.portal.authIdentity` にある `id`（Resource ID）、`clientId`、`principalId` を、共通テナントの対応するユーザー割り当てマネージドIDと照合します。
4. `state/public-dns.json` で、Gateway・Portal用Aエイリアスが対象のApp GatewayのPublic IPに接続されたことを確認します。`postprovision` は証明書Jobの発行結果とApp Gatewayの配備結果を確認し、各公開名と最も長く一致するAzure公開DNSゾーンにAエイリアスを登録します。既存レコードのTTL・メタデータは保持し、別の接続先や同名CNAMEと競合した場合は停止します。公開HTTPSの疎通は[アプリ配備後の受入確認](14-verify-deployment.md#gatewayとportalの実接続)で確認します。
5. Portal用のContainer AppにMicrosoftのQuickstartイメージが配備されたことを確認します。初期イメージの段階では、App GatewayのPortalバックエンドが異常と表示されることがあります。
6. Azureポータルで監視通知先の確認状態を確認してテスト通知を送り、受信箱への到達を確認します。ARMの `status: Enabled` と、受信先の確認・テスト通知の受信結果を区別します。
7. SQLサーバーのEntra管理者が指定したDBAグループであることと、SQL Private Endpointと両DBの配備を確認します。構築コマンドの終了コードと確認結果を `.local/<environment>/evidence/05/` に記録します。
8. Azure ポータルで対象 VNet の **サブネット** を開き、作成された名前と CIDR を 5-1 の `subnets` 出力と照合します。

### Public IP の診断設定を確認する

基盤の配備後、Azure Firewall、Application Gateway、APIM の管理用、Bastion、Firewall CA Job の NAT 送信用の各 Public IP を Azure ポータルで開きます。資材が作成した診断設定で、送受信量やパケット数などのメトリックを含む `AllMetrics` が有効になり、構築対象の Log Analytics ワークスペース `law-<stem>` に送信する設定になっていることを確認します。 [Azure Public IP のメトリック](https://learn.microsoft.com/azure/azure-monitor/reference/supported-metrics/microsoft-network-publicipaddresses-metrics)

### Firewall CA の診断設定を確認する

Azure ポータルで下表のリソースを開き、**監視** → **診断設定**の `core-audit` で各カテゴリと送信先を照合します。送信先は、`rg-<stem>-monitor` の Log Analytics ワークスペース `law-<stem>` です。確認結果を `.local/<environment>/evidence/05/` に記録します。

| リソースグループ | リソース | 有効なログカテゴリ |
| --- | --- | --- |
| `rg-<stem>-nw` | `nsg-<stem>-inspection` | `NetworkSecurityGroupEvent`、`NetworkSecurityGroupRuleCounter` |
| `rg-<stem>-svc` | `kv-<stem>-rca` | `AuditEvent` |
| `rg-<stem>-svc` | `kv-<stem>-ica` | `AuditEvent` |

### ルート CA の自動更新を選択した場合の確認

1. `firewall-ca-renewal` の配備成功と、出力 `rootRotationActive` が `true` であることを確認します。日次・署名・適用ジョブのイメージがすべて確認済みの版で、`EGAKUMI_CA_ROOT_ROTATION` が `true` になっていることを照合します。
2. 次回の日次ジョブで `rootRotationEnabled` が `true` であり、稼働中のルート CA と中間 CA の期限を取得できたことを確認します。有効なルート CA の残りが910日を超えていれば、切り替えは始まりません。
3. [世代交代の受入試験](../operations/secrets-and-certificates.md#ルート-ca-の自動更新を有効にする前に)は有効化の確認と分けて記録します。中間 CA の短サイクル試験ではルート CA の更新開始日は変わりません。

### 管理経路を確認する

`management.accessMode=bastion` の場合は、`state/latest.json` の `outputs.managementBastion` を使い、AzureポータルでBastionの配備成功と Basic SKU、専用サブネットとその NSG、Standard SKU の静的 Public IP の関連付けを照合します。Bastion の利用者向け HTTPS 443 の許可元が、第04章で設定した CIDR と一致することを確認します。Azure が必要とするサービス通信は Bastion の NSG で許可します。診断設定で `BastionAuditLogs` の送信先が監査用 Log Analytics ワークスペースであることも確認します。 [Bastion の NSG 要件](https://learn.microsoft.com/azure/bastion/bastion-nsg) · [Bastion の監査ログ](https://learn.microsoft.com/azure/bastion/diagnostic-logs)

`management.accessMode=private` の場合は、既設の承認済み踏み台から到達でき、`management.rdpSourceCidrs` が実際の送信元と一致することを確認します。

Bastion の専用NSGでは、`VirtualNetwork` 宛の TCP 22／3389 が許可されていることを確認します。管理VMのNSGでは、選択した踏み台の送信元から実プライベートIP `/32` へのTCP 3389が終端拒否より前に評価されることを確認します。承認済み経路からのRDPと、経路外からの拒否をそれぞれ確認します。 [Windows管理VMへの接続](../operations/management-vm-access.md)

管理VMのパッチ診断は、VMが公開する対応カテゴリだけを基盤のLog Analyticsに送ります。パッチの評価・適用履歴はAzure Update Managerで確認できます。 [パッチ履歴の確認](https://learn.microsoft.com/azure/update-manager/query-logs)

### 本文監査と配備用ロールの回収を確認する

1. `state/latest.json` の `outputs.payloadAuditBootstrap` に中継と索引Jobの配備結果があることと、App Gatewayが監査中継の実プローブを `Healthy` と確認してから公開DNSを登録したことを確認します。
2. Event HubsでCaptureが有効になり、プラットフォーム監査Storageの `gateway-audit-payload` コンテナーが保存先、`id-<stem>-audit-capture` が実行用マネージドIDに設定されていることを確認します。このIDにコンテナー限定で割り当てた `Storage Blob Data Contributor` を稼働中の書き込みに使います。
3. `state/payload-audit-capture.json` と今回の構築ログで、Capture の配備結果を確認します。一時付与した場合は `state/capture-deployment-role.json` で、該当する割り当てが Azure 上から削除されたことを確認します。

<a id="notification-dns"></a>

## 5-6. 日本語の監視メール用にDNSを検証し、通知ジョブを試行する

新規構築ではこの節の手順を実施します。既存環境のparamsに `monitoring.notificationSettings` がない場合、再配備で通知用の追加資源は作成されません。[第04章](04-params.md)で設定を追記してからこの手順に進みます。

**公開DNSを変更するのは、5-4で送信ドメインを作成した後、専用ACSにリンクする前です。** 各段階で構築資材がAzure Monitorの標準メールを有効に保ちます。

1. **送信ドメインを確認する**　`prepare` で5-4を実行した後、Azureポータルで監視用リソースグループ `rg-<stem>-monitor` の Email Communication Services `email-<stem>-<suffix>` を開きます。保管地域と送信ドメインが第04章の入力に一致することを確認します。
2. **公開DNSで検証する**　公開ゾーンの管理者が、対象ドメインの画面に表示された名前と値で所有権確認用TXTを登録し、所有権を検証します。続けてSPF用TXTとDKIM用CNAME 2件を登録し、検証します。同じ名前のTXTは既存の値を保持してレコードセットに追加し、SPFの定義は重複させません。 [独自ドメインの検証手順](https://learn.microsoft.com/azure/communication-services/quickstarts/email/add-custom-verified-domains)
3. **専用ACSにリンクする**　`Domain`、`SPF`、`DKIM`、`DKIM2` がすべて `Verified` になったら、`phase` を `link` に変更します。同じ環境で入力検査と5-4を再実行します。同じ監視用リソースグループの Azure Communication Services `acs-<stem>-<suffix>` を開き、両サービスの末尾13文字が一致し、検証済みの送信ドメインがリンクされていることを確認します。
4. **日本語メールを送信せずに試行する**　Application Gatewayが構築済みで、ログ監視が有効なことを確認します。[通知用イメージ](../../.github/workflows/notification-image.yml)を非公開ACRの `notification-worker` に登録し、照合済みのダイジェストを `imageDigest` に指定します。`phase` を `job` に変更して、入力検査と5-4を再実行します。
5. **試行結果を確認する**　通知ジョブのログで `notification-worker:healthy` を確認します。試行の範囲は監視データの取得と文面の生成までです。ジョブの失敗や停止は専用のアクショングループ `ag-<stem>-notification-health` が標準メールで通知するため、こちらも通知先の確認を済ませます。

日本語メールの実送信は未実装です。通信経路と権限の確認、受信試験、切り替えの条件は[日本語の監視通知の運用手順](../operations/japanese-monitoring.md)を参照してください。

## 失敗した場合

エラーが出た段階・配備名・エラーコード・correlation IDを控え、秘密値を含めず原因を確認します。失敗した配備やAzure側の利用制限は、同じコマンドを繰り返す前に対象工程の配備状態を確認します。

失敗した工程の終了コードと配備記録を保護領域に保存します。対象の Azure 操作が完了したことを確認し、資材または入力を修正してから再開します。

- 修正した資材の再適用で必要な構成に揃う場合は、同じ環境の入力と配備記録で `azd up` を再試行します。
- 新規構築の検証で、途中まで作った設定が再適用後も残り、移行処理や旧設定の判別が必要になる場合は、今回作成した資源の所有と依存関係を確認してから、撤去と新規構築を行います。入力と証跡を保護保存し、監査保持や削除保護が有効な資源はその保護条件に従います。 [撤去と再構築の手順](../operations/teardown.md#撤去する)

Capture の一時ロールが残った場合は、プラットフォーム監査Storageのアクセス制御とActivity Logで対象の割り当てを確認します。必要な権限を持つ担当者は、元の端末の状態ファイルがなくても、同じ環境の保護paramsを使って次の操作で回収できます。状態ファイルがない場合は、Azure上の作成時刻から1時間が経過したこの構築の割り当てだけを検出し、削除後に不在を確認します。作成から1時間以内は進行中の処理がないか確認します。

```sh
python3 -I -B scripts/deployment/lifecycle.py recover-capture-access --config "$DEPLOY_PARAMS_FILE"
```

APIMのドメイン配備でAzureの操作が進行中なら、その操作の完了を待ちます。公開TLSの発行や非公開ACRへの到達性で停止した場合は、証明書用Jobの記録を確認します。 [APIMの更新仕様](https://learn.microsoft.com/azure/api-management/configure-custom-domain) · [証明書用Jobの再開条件](../operations/certificate-jobs.md)

Firewall CA の初回 Job で停止した場合は、対象の Job の実行履歴を開き、失敗した実行のコンソールログを確認します。`Firewall CA execution failed.` に続く処理名、HTTP ステータス、Azure エラーコードを証跡に控えます。Azure が詳細コードを返した場合は、Blob のアクセス権や Private Endpoint のどちらを調べるかの判断に使えます。

### Firewall CA の定期更新の配備を再開する

コア、Application Gateway、公開 DNS の構築後に Firewall CA の定期 Job の配備だけが停止した場合は、配備履歴で原因を確認します。処理中は完了を待ちます。失敗またはキャンセルで終了した場合は、原因を解消して、同じ環境の保護された入力・配備記録と同じイメージで次を実行します。

```sh
python3 -B scripts/deployment/lifecycle.py finish-firewall-ca --config "$DEPLOY_PARAMS_FILE"
```

再開時はサービス用リソースグループの所有、初回 CA の記録、稼働中の Firewall Policy、Application Gateway の信頼先を確認します。失敗した定期配備の記録がある場合、対象リソース、イメージ、ルート更新の有効化、権限を追加する対象、検査経路などの入力が一致する場合に限り再配備します。新旧ルートの併用中や以前の設定を確認できない場合は、配備履歴を残したまま[世代交代の状態と必要な権限](../reference/architecture/firewall-ca-lifecycle.md#ルート-ca-の世代交代)を照合します。

## Foundryモデルの配備へ引き継ぐ

`azd up` の初回実行と再実行では、Foundry のアカウント、プロジェクト、Private Endpoint、アクセス権などの共用基盤を管理します。第10章の配備端末準備に続く第11章で、ここで作成した `state/latest.json` を使ってモデルを個別配備します。 [第11章のFoundryモデル配備](11-deploy-foundry.md)

初回構築では、第05章の完了項目を確認したら、独立VNetのまま[第06章のAPIアプリ登録](06-entra-api.md)へ進みます。

既存環境で監視通知やFirewall CAを更新した場合は、再配備前に保存した認証用ID、フェデレーション資格情報、Web戻り先を再照合します。一致していれば、第06～09章のアプリ登録・資格情報の設定をやり直す必要はありません。不一致がある場合は、設定を上書きせず、参照している環境とIDの変更有無を確認します。
