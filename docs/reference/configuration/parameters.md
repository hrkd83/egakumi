# 環境別paramsの入力項目

[第04章](../../setup/04-params.md)で準備する環境別の設定を扱います。型・必須条件は[params schema](../../../params/params.schema.json)で確認します。標準のSKUと機能設定は[標準config](config-options.md)を参照してください。

## 企業・環境ごとに確認する値（params）

| 項目 | 公開例・制約 | 用途 |
| --- | --- | --- |
| `schemaVersion` | `1` | 入力形式の版 |
| `configFile` | `../../infra/config/<profile>.json`（`prod`・`stg`・`dev`） | 準備コマンドがprofileに合わせて設定する共通config参照 |
| `productName` | 最大12文字。公開例 `egakumi` | 資源名に使う製品名 |
| `environmentName` | 最大4文字。公開例 `prod`／`stg`／`dev` | 資源名に使う環境名。SKU選択と独立 |
| `subscriptionId` | 非ゼロGUID | Azure構築先 |
| `tenantId` | 必須の非ゼロGUID | Azure基盤・RBAC・Entraアプリ登録・利用者認証に共通のテナント |
| `location` | 公開例のAzureリージョン | ネットワーク・APIM・管理VM等 |
| `foundryLocations` | 必須。`foundryLanguage`、`foundryAudio`、`foundryCreative`、`foundryWorkflow` の4キーにAzureリージョンを指定 | Foundryアカウントとプロジェクトの配置を個別に指定する |
| `documentIntelligenceLocation` | 必須。Azureリージョン | Document Intelligenceと共通のFoundry監査Storageを配置する |
| `network.addressSpaces` | 公開例10.40系の独立した合成CIDR | VNet。利用者のIP計画を確認 |
| `network.subnetPrefixes.agw` | VNet内IPv4 CIDR | AppGW |
| `network.subnetPrefixes.pep` | VNet内IPv4 CIDR | Private Endpoint |
| `network.subnetPrefixes.firewall` | VNet内IPv4 CIDR | AzureFirewallSubnet |
| `network.subnetPrefixes.apim` | VNet内IPv4 CIDR | Internal APIM |
| `network.subnetPrefixes.management` | VNet内IPv4 CIDR | 管理VM |
| `network.subnetPrefixes.bastion` | Bastion を使う場合の VNet 内 IPv4 CIDR、`/26` | AzureBastionSubnet |
| `network.subnetPrefixes.portal` | VNet内IPv4 CIDR | Portal用ACA |
| `network.subnetPrefixes.broker` | VNet内IPv4 CIDR | Credential Broker専用ACA |
| `network.subnetPrefixes.acme` | VNet内IPv4 CIDR | 証明書Job専用ACA |
| `network.subnetPrefixes.inspection` | 任意。VNet内IPv4 CIDR、/27以上 | Firewall CA専用ACA。省略時はVNetの空き範囲から/27を自動割り当て |
| `network.subnetPrefixes.relay` | VNet内IPv4 CIDR、/26以上 | 本文監査中継専用ACA |
| `network.subnetPrefixes.pii` | 任意。VNet内IPv4 CIDR、`/26` 固定 | PII専用の内部ACA環境。指定すると基盤を準備し、省略すると作成しない |
| `network.subnetPrefixes.index` | VNet内IPv4 CIDR、/27以上 | 監査索引Job専用ACA |
| `network.subnetPrefixes.build` | VNet内IPv4 CIDR、/27以上 | 短命LinuxビルドVM。省略時は空き範囲から割当 |
| `network.firewallRootRotationEnabled` | 既定は `false` | FirewallルートCAの自動更新。初回発行と中間CAの定期更新は継続 |
| `services.publisherName` | 独立した架空例`Example Corporation` | API提供組織・部門・運用チームの表示名 |
| `services.publisherEmail` | `example.com`の架空メール | APIM発行者連絡先 |
| `services.apimInstanceId` | 初回prepare生成、6文字 | APIM・用途別WAF・戻り先・所有確認で保持 |
| `gateway.authentication.entra.audience` | egakumi-apiの非ゼロClient ID。基盤構築後に設定 | v2アクセストークンの宛先。指定するのはApplication（Client）ID |
| `gateway.authentication.credentialLogin.identity.clientId` | egakumi-credentialの非ゼロClient ID。基盤構築後に設定 | 独立した接続窓口アプリ |
| `credentialProviders.graphDelegated.clientId` | egakumi-graphの非ゼロClient ID。基盤構築後に設定 | APIM Credential ManagerのGraph委任接続用アプリ |
| `gateway.publicHostName` | `gateway.example.com`の架空例 | Gateway公開DNS名 |
| `gateway.piiRelayEnabled` | 既定は `false` | 対象RESTをPII専用ACA経由に切り替える。専用サブネットと稼働中のアプリが必要 |
| `gateway.responsesWebSocketEnabled` | 既定は `false` | 監査中継で Responses WebSocket の転送を準備する。`pii` と `relay` の両サブネットが必要。実際の開通は第15章で行う |
| `management.adminUsername` | Windowsの初期ローカルアカウント名 | 初回設定時に無効化する管理者 |
| `management.accessMode` | 標準は `bastion`、企業の既存経路は `private` | 標準経路では Azure ポータルから Bastion Basic 経由で管理 VM へ接続 |
| `management.bastionAllowedSourceCidrs` | `bastion` は承認済みの公開 IPv4 CIDR を1件以上、`private` は空配列 | Azure ポータルを開くブラウザーから Bastion への HTTPS 443 の許可元 |
| `management.rdpSourceCidrs` | `private` は既存踏み台の承認済みIPv4 CIDR、`bastion` は空配列 | Windows管理VMへのRDP送信元 |
| `constructionAccess.sourceIps` | 任意。公開IPv4アドレスまたはIPv4 CIDRを1〜100件 | [構築時のSQL・HTTPS共通の送信元](#construction-sources) |
| `monitoring.operatorEmailAddresses` | 架空メールの配列 | [Azure Monitorの通知先](#notification-addresses) |
| `certificate.contactEmail` | 架空メール | ACME連絡先 |
| `certificate.azureDnsSubscriptionId` | 非ゼロGUID | 公開ゾーンとACME検証専用ゾーンを置くDNS用Subscription |
| `certificate.azureDnsValidationZoneResourceId` | 完全な公開DNSゾーンのリソースID | 検証専用ゾーン |
| `certificate.azureDnsManagedIdentityResourceId` | 完全なUAMIのリソースID | 検証専用ゾーンのTXTの読取・書込・削除を許可したUAMI |
| `certificate.azureDnsChallengeAliases.gateway` | 検証専用ゾーン内のFQDN | Gatewayのチャレンジ用CNAMEの宛先 |
| `certificate.azureDnsChallengeAliases.portal` | Gatewayの宛先と異なる、検証専用ゾーン内のFQDN | Portalのチャレンジ用CNAMEの宛先 |
| `tags` | 任意の文字列map。公開例は空 | タグ対応リソースに追加するタグ。APIMの上限15個のうち4個を資材が設定するため、追加は最大11個 |
| `portal.publicHostName` | `portal.example.com`の架空例 | Portal公開DNS名 |
| `portal.authentication.clientId` | Portalアプリの非ゼロClient ID。基盤構築後に設定 | Portal専用のEntraアプリ。UAMIのClient IDとは区別する |

<a id="construction-sources"></a>

## 構築時に一時許可する送信元

[第04章の入力例](../../setup/04-params.md#construction-sources)のとおり、`params.local.json` の `constructionAccess.sourceIps` にSQLとHTTPSの送信元をまとめて指定できます。第05章では選択したサービスだけにこの一覧を適用し、第17章では維持管理資料の保存先に同じ一覧を適用します。指定範囲に自動検出したIPを追加しません。`constructionAccess` を省略すると、SQLとHTTPSで別々にAzureが観測した送信元を使います。

- `sourceIps` は文字列の配列です。公開IPv4アドレスとIPv4 CIDRを混在させて1〜100件まで指定できます。空配列やIPv6、私用・予約・文書用アドレスは指定できません。
- CIDRにはネットワークの先頭アドレスとプレフィックス長を指定します。`/31` と `/32` も使用できます。範囲の途中のアドレスをネットワークの先頭に自動補正することはありません。
- FoundryとStorageでは `/31` を単体IPの2規則に展開します。Foundryを選択したときは、[展開後の規則数](../../operations/construction-access.md#source-ips)も100件以内に収めます。
- 重複や範囲の重なりは認めません。単体アドレスとそのアドレスを含むCIDRも重複です。SQLとHTTPSが同じ出口を使う場合は、共通の範囲を1回だけ指定します。
- 設定は[構築用の一時アクセス](../../operations/construction-access.md)で使います。基盤や個別配備のBicepパラメーターには含めません。第17章に保管する保護済みの `params.local.json` には入力が残ります。運用時にこのファイルを復元しても一時許可は再開しません。

<a id="notification-addresses"></a>

## Azure Monitorの通知先

`monitoring.operatorEmailAddresses` に受信に合意したメールアドレスを配列で指定します。本資材では1～50件、各64文字以内です。大文字・小文字の違いだけの重複も[配備前の検査](../../setup/04-params.md#4-3-ローカルで設定を検査する)で拒否します。

[基盤配備](../../setup/05-build-infra.md#notification-foundation)で `ag-<stem>-ops` のメール受信者として登録し、[共通アラートスキーマ](https://learn.microsoft.com/ja-jp/azure/azure-monitor/alerts/alerts-common-schema)を有効にします。通知には対象リソースの識別子や障害内容が含まれるため、共有できる宛先だけを指定します。受信によりAzureの閲覧権限が付与されることはありません。宛先ごとに[登録状態の確認](../../setup/07-notification-recipients.md)と[受信試験](../../setup/08-notification-test.md)を行います。

表示名や空白を付けず、メールアドレスだけを指定します。`@` の前は半角英数字と `_`、`+`、`%`、`-` を使い、途中はピリオド1個で区切れます。ドメインにはピリオドが必要です。各ラベルは半角英数字とハイフンで1～63文字、先頭と末尾は半角英数字です。架空の入力例は `ops+alerts@example.com` です。

## Foundryを複数リージョンに配置する例

次は新規構築用の設定例です。モデルの提供や容量はアカウントを置くリージョンごとに確認します。

```json
{
  "location": "japaneast",
  "documentIntelligenceLocation": "eastus2",
  "foundryLocations": {
    "foundryLanguage": "japaneast",
    "foundryAudio": "eastus2",
    "foundryCreative": "westus3",
    "foundryWorkflow": "eastus2"
  }
}
```

旧設定から移すときは、4用途の実際のリージョンを `foundryLocations` に記入し、旧 `foundryLocation` の値を `documentIntelligenceLocation` に移します。同じ環境で既存アカウントの配置と異なる入力を指定すると、基盤の反映前に停止します。別リージョンへの切り替えは既存環境の移行として計画します。 [Foundryのリージョン変更](../../operations/foundry.md#構築済み環境でリージョンを変える)

## 環境ごとに確定する容量

[prod](../../../params/prod.example.json)・[stg](../../../params/stg.example.json)・[dev](../../../params/dev.example.json)の公開例は、`capacity` の全項目に標準値を記入しています。準備コマンドから作成した `params.local.json` を導入先の処理量に合わせて編集します。構築前の設定検証で、`capacity` の必須項目が欠落していればエラーになります。 [3環境の容量設計](environment-capacity.md)

| 必須項目 | `prod` | `stg` | `dev` |
| --- | --- | --- | --- |
| `capacity.applicationGateway.minInstances`・`maxInstances` | 20・30 | 1・2 | 1・2 |
| `capacity.apim.units` | 12（最低2） | 1 | 1固定 |
| `capacity.credentialBroker.minReplicas`・`maxReplicas` | 5・10 | 1・2 | 1・2 |
| `capacity.brokerSql.vCores`・`maxDataGiB` | 4・32 | 2・32 | 2・32 |

Broker SQLは固定のGeneral Purpose standard-series（Gen5）と `vCores` から配備SKU名を決めます。Foundry のモデル候補は `apps/foundry/models.json` で確認できます。標準の新規配備は `GlobalStandard` を使い、個別配備で最新 GA 版と割り当てられる容量を Azure から確認します。 [SQLのvCore上限](https://learn.microsoft.com/en-us/azure/azure-sql/database/resource-limits-vcore-single-databases#general-purpose-standard-series-gen5-part-1-of-3) · [Foundryの容量とクォータ](capacity/foundry.md)

## ネットワーク・監査の接続設定

### 公開例のVNet割り当て

3環境の公開例は、5つの `/24` をVNetの `addressSpaces` に記入し、Bastion を含む各サブネットを `subnetPrefixes` に記入しています。表は `prod` の合成CIDR例です。`stg` は10.41系、`dev` は10.42系を使用します。導入先では予備を含む全区画を、接続済み・接続予定のアドレス範囲と照合します。

| 区画 | paramsのキー | CIDRの公開例 | サブネット名 |
| --- | --- | --- | --- |
| 1 | `agw` | `10.40.0.0/24` | `AppGatewaySubnet` |
| 2 | `pep` | `10.40.1.0/24` | `PrivateEndpointSubnet` |
| 3 | `firewall` | `10.40.2.0/26` | `AzureFirewallSubnet` |
| 3 | `apim` | `10.40.2.64/26` | `ApiManagementSubnet` |
| 3 | `management` | `10.40.2.128/26` | `ManagementSubnet` |
| 3 | `bastion` | `10.40.2.192/26` | `AzureBastionSubnet` |
| 4 | `portal` | `10.40.3.0/26` | `PortalSubnet` |
| 4 | `broker` | `10.40.3.64/26` | `CredentialBrokerSubnet` |
| 4 | `acme` | `10.40.3.128/27` | `CertificateJobSubnet` |
| 4 | `index` | `10.40.3.160/27` | `AuditIndexSubnet` |
| 4 | `relay` | `10.40.3.192/26` | `AuditRelaySubnet` |
| 5 | `inspection` | `10.40.4.0/27` | `FirewallCaJobSubnet` |
| 5 | `build` | `10.40.4.32/27` | `BuildWorkerSubnet` |
| 5 | `pii` | `10.40.4.64/26` | `PiiMaskingSubnet` |

各サブネット名はVNet内で用途を表します。配備、再開時の照合、撤去は同じ[命名の正本](../../../infra/modules/network/subnet-names.json)を使います。

次の内部ACA環境を第05章の `azd up` で専用の委任サブネットに作成します。`<stem>` は `<environmentName>-<productName>` です。

| 用途 | ACA環境名 | サブネット名 |
| --- | --- | --- |
| Portal | `cae-<stem>` | `PortalSubnet` |
| Credential Broker | `cae-<stem>-broker` | `CredentialBrokerSubnet` |
| 証明書Job | `cae-<stem>-certificate` | `CertificateJobSubnet` |
| Firewall CA | `cae-<stem>-firewall-ca` | `FirewallCaJobSubnet` |
| 本文監査中継 | `cae-<stem>-audit` | `AuditRelaySubnet` |
| 監査索引Job | `cae-<stem>-audit-index` | `AuditIndexSubnet` |
| PII専用中継（`pii` 指定時） | `cae-<stem>-pii` | `PiiMaskingSubnet` |

監査ログは既存の監視リソースへ集約します。 [基盤の構成](../../../infra/main.bicep)

3つ目はFirewall・APIM・管理VM・Bastionで使います。4つ目はPortal・Broker・公開TLS発行・監査索引・本文監査中継を配置します。5つ目はFirewallのTLS検査用CA、Linuxビルド、PII専用中継に使います。予備区画を含むVNetのアドレス空間をピアリング先と照合します。 [VNetピアリング](https://learn.microsoft.com/azure/virtual-network/virtual-network-peering-overview) · [Azure Bastion](https://learn.microsoft.com/azure/bastion/configuration-settings)

PII 専用中継を使う場合は未使用の専用 `/26` を指定します。Responses WebSocket も使う場合は、初回の `azd up` で `gateway.responsesWebSocketEnabled=true`、`gateway.piiRelayEnabled=false` にして監査中継の転送を準備します。

新規構築では[第15章](../../setup/15-deploy-gateway.md#pii-relay)で専用鍵・専用 ACA・APIM の REST 接続を準備し、`gateway.piiRelayEnabled=true` にして Gateway を初回配備します。業務 API を公開済みの環境に初めて導入する場合は、準備の前に従来経路のまま Gateway を更新します。WebSocket は REST の動作を確認し、両設定を有効にしてから開通します。[設計と受入条件](../architecture/responses-websocket-and-pii.md)

- App Gateway v2は推奨の `/24` を確保します。自動スケール上限を変更するときは、`capacity.applicationGateway.maxInstances` 分のIPとAzure予約分5個を見積もります。Private Endpoint用の `/24` には251 IPを割り当て可能です。 [App Gatewayのサブネット要件](https://learn.microsoft.com/en-us/azure/application-gateway/configuration-infrastructure#size-of-the-subnet) · [ACRのPrivate Endpoint](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-private-endpoints)
- Azure Firewallの `/26` は必須の最小サイズです。APIM Classicの `/26` は公開例の `prod` のPremium 12ユニット・`stg` のPremium 1ユニット・`dev` のDeveloper 1ユニットを収容します。Internalモードでは、Azure予約5個と内部VIP 1個に加え、Premiumは1ユニットあたり2個、Developerは1個のプライベートIPを使います。管理VMの `/26` は、現在のVM 1台に対して余裕を持たせています。 [Firewallのサブネット要件](https://learn.microsoft.com/en-us/azure/networking/design-guide/azure-firewall#subnet-requirements) · [APIMのサブネット要件](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-injection-resources#subnet-size)
- 各ACAはWorkload Profiles環境でConsumptionプロファイルを使います。公開例の `/26` はPortalとBrokerそれぞれの常駐アプリとJobを収容します。公開TLS証明書Job、Firewall CA Jobにはそれぞれ専用の `/27` を使い、本文監査中継（本番50レプリカが初期上限）には `/26`、索引Jobには別の `/27` を割り当てます。レプリカ数やJobの同時実行を増やす場合は、初回構築前にリビジョン更新中の重複も踏まえて見積もります。 [ACAのサブネット要件](https://learn.microsoft.com/en-us/azure/container-apps/custom-virtual-networks?tabs=workload-profiles-env#subnet)

全サブネットをVNet範囲内へ重複なく割り当てます。SNAT・IDPS private範囲・bypass、監査公開IP、証明書DNS名を独立したparamsに追加しません。実効経路や適用範囲は[通信要件](../architecture/network-communication-requirements.md)、[NSG判断記録](../architecture/network-security-design.md)、[Firewall判断記録](../architecture/firewall-policy-design.md)、[ネットワーク受入](../../testing/network-security-validation.md)を参照してください。

Windows管理VMへの本人認証、RDP許可と権限回収、復旧の手順は管理VMの運用手順を参照してください。 [Windows管理VMの運用](../../operations/management-vm-access.md)


### APIM の標準診断用の送信先

Azure Public では [APIM の監視依存先](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference)のうち、共通の監視先を資材で固定します。Azure Monitor が使う Event Hubs の名前空間を確認できた場合は、環境の `params.local.json` に `network.apimMonitorEventHubNamespace` を指定します。英小文字で始まる 6～50 文字の英小文字・数字・ハイフンで、末尾は英小文字または数字にします。URL、サフィックス、ワイルドカードは入力できません。

1. APIM のサブネットからの HTTPS 通信、Azure Monitor の診断設定、対象リージョンの EventHub タグとの対応を確認します。タグだけでは所有者を特定できません。業務 API の接続先と本文監査の中継先を除外し、確認済みの宛先を選びます。Firewall の拒否ログから自動で登録しません。
2. 構築時に名前空間へ `.servicebus.windows.net` を付け、[監視専用の規則](../architecture/firewall-policy-design.md#rcg-egress--allow-apim-egress)を生成します。初回に未指定ならこの規則を作成しません。既に規則がある環境で入力を省略すると、基盤の再配備は規則を消さないよう事前確認で停止します。
3. 初回の確認と宛先の変更時は、[標準ログの着信](../../operations/gateway-audit-investigation.md#apim-の標準ログが見つからないとき)を検証します。送信先の変更時は、確認した新しい名前に置き換えて基盤に反映します。

## 構築時のリソース配置

### 新しいリソースの命名と配置先の決め方

Bicepと配備・運用スクリプトで作るリソースに共通の設計仕様です。短期間だけ使うリソースにも適用します。

1. **リソースの型から略称を決めます。** [Microsoft Cloud Adoption Framework の推奨略称表](https://learn.microsoft.com/ja-jp/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations)で Azure Resource Manager のリソースの種類を照合し、該当する略称を名前の先頭に使います。例えば `Microsoft.App/jobs` は `caj`、`Microsoft.App/managedEnvironments` は `cae`、`Microsoft.Network/privateEndpoints` は `pep` です。
2. **用途からリソースグループを決めます。** 各リソースを個別に下表に照らします。呼び出し元、イメージの保管先、共用の実行環境とは異なるグループを指定できます。
3. **Azureの制約と照合します。** [種類ごとの使用可能な文字、長さ、一意性の範囲](https://learn.microsoft.com/ja-jp/azure/azure-resource-manager/management/resource-name-rules)を確認します。例えばレジストリはハイフンを使わず `cr<compact>app` とします。固定名が必要なサブネットやDNSゾーンは指定の名前を使います。推奨表にない種類や制約により推奨形を使えない場合は、採用した名前と理由を設計資料に記載します。

| 配置先 | 用途 | 配置するリソースの例 |
| --- | --- | --- |
| `rg-<stem>-svc` | ゲートウェイのコアサービスを提供する | APIM、Foundry、Portal、Credential Broker、要求を転送する本文監査中継、サービス用の共有ACR |
| `rg-<stem>-id` | ユーザー割り当てマネージドIDを集約する | サービス実行用、イメージ取得用、監査保存用、一時ビルド用のID |
| `rg-<stem>-monitor` | 監視、通知、監査データの保存・索引を運用する | Log Analytics、Application Insights、Grafana ダッシュボード、日次点検ブック、アラート、アクショングループ、監査用Event Hubs、監査Storage、索引ジョブと専用環境 |
| `rg-<stem>-maint` | 管理VM、保守作業の実行環境と維持管理資料を管理する | Windows管理VM、一時ビルドVM、各VM専用のNIC・ディスク・拡張機能、維持管理資料専用Storage |
| `rg-<stem>-nw` | 通信経路、名前解決、ネットワークのアクセス制御を管理する | VNet、NSG、ルートテーブル、Application Gateway、Firewall、NAT Gateway、Private Endpoint、Private DNSゾーン |

例えば、監査用の要求を中継するアプリは `svc`、保存したデータを検索用に整理するジョブは `monitor`、実行用とイメージ取得用のユーザー割り当てIDは `id`、Private Endpointは `nw` に配置します。ログ検索アラートのシステム割り当てIDは規則に付随します。

システム割り当てマネージドIDは対象リソースに付随します。BlobコンテナーやVM拡張機能などの子リソースは親の配置に従います。ネットワークインターフェイスの名前は一時VM用も含めて `nic-` で始めます。各Private Endpointは `customNetworkInterfaceName` でNIC名を指定します。例えば `pep-<stem>-acr` に対応するNICは `nic-<stem>-acr` です。IPアドレスはPrivate Endpointの作成後に、Azureが返したすべてのNICのリソースIDから取得します。

変更時は、Bicepの配備スコープと生成名、所有タグ、スクリプトが組み立てるリソースID、RBACの割り当て先、診断設定、通知先、撤去対象を照合します。変更したリソースを下の一覧と関連する合成テストに反映します。

### リソース名と配置先の一覧

`<stem>` は `<environmentName>-<productName>`、`<compact>` は `<stem>` からハイフンを除いた値です。
構築時に確認する主なリソースを掲載します。個々のRBAC割り当て、診断設定、DNSレコード、NSGルールは各親リソースの設定を参照してください。

| リソース名 | 用途 | リソースグループ |
| --- | --- | --- |
| `vm-<stem>-management` | Windows管理VM | `rg-<stem>-maint` |
| `st<compact>ops` | 維持管理資料専用Storage。Standard_LRS、Blobバージョン管理、Blobとコンテナーの30日間の論理削除、操作ログの転送を有効化 | `rg-<stem>-maint` |
| `maintenance` | 維持管理資料を保管する非公開Blobコンテナー。担当者本人への権限は別途付与 | `rg-<stem>-maint` |
| `construction-complete` | 第17章で構築完了を記録する専用コンテナー。第5章の再配備で内容を更新しない | `rg-<stem>-maint` |
| `nic-<stem>-management` | Windows管理VMのNIC | `rg-<stem>-maint` |
| `osdisk-<stem>-management` | Windows管理VMのOSディスク | `rg-<stem>-maint` |
| `AADLoginForWindows` | Windows管理VMのEntraログイン拡張 | `rg-<stem>-maint` |
| `AzureMonitorWindowsAgent` | Windows管理VMの監視エージェント拡張 | `rg-<stem>-maint` |
| `configure-windows-management` | Windows管理VMの初期化用Managed Run Command | `rg-<stem>-maint` |
| `<stem>-windows-monitor` | Windows管理VMのDCR関連付け | `rg-<stem>-maint` |
| `vm-<stem>-build-<試行ID先頭16桁>` | 新規ビルドが必要なイメージ1件につき作る一時Linux VM | `rg-<stem>-maint` |
| `nic-<stem>-build-<試行ID先頭16桁>` | 一時ビルドVMのNIC | `rg-<stem>-maint` |
| `vm-<stem>-build-<試行ID先頭16桁>-os` | 一時ビルドVMのOSディスク | `rg-<stem>-maint` |
| `id-<stem>-build-<試行ID先頭16桁>` | イメージ登録用の試行専用マネージドID | `rg-<stem>-id` |
| `verify-isolation` | 一時ビルドVMのネットワークとSSH設定を検査するManaged Run Command | `rg-<stem>-maint` |
| `work` | 一時ビルドVMでイメージのビルドと自己検査を行うManaged Run Command | `rg-<stem>-maint` |
| `push` | 一時ビルドVMで検査済みイメージをACRへ登録するManaged Run Command | `rg-<stem>-maint` |
| `vm-<stem>-receipt-<試行ID先頭16桁>` | 公開TLSの証跡Blobを読む一時Linux VM | `rg-<stem>-maint` |
| `nic-<stem>-receipt-<試行ID先頭16桁>` | 一時TLS証跡読み取りVMのNIC | `rg-<stem>-maint` |
| `vm-<stem>-receipt-<試行ID先頭16桁>-os` | 一時TLS証跡読み取りVMのOSディスク | `rg-<stem>-maint` |
| `id-<stem>-receipt-<試行ID先頭16桁>` | TLS証跡読み取り用の試行専用マネージドID | `rg-<stem>-id` |
| `verify-isolation` | 一時TLS証跡読み取りVMのネットワークとSSH設定を検査するManaged Run Command | `rg-<stem>-maint` |
| `work` | 一時TLS証跡読み取りVMで証跡を取得するManaged Run Command | `rg-<stem>-maint` |
| `vnet-<stem>` | 全サブネットを収容するVNet | `rg-<stem>-nw` |
| `bas-<stem>` | この環境に配備する場合のAzure Bastion | `rg-<stem>-nw` |
| `pip-<stem>-bastion` | Azure BastionのPublic IP | `rg-<stem>-nw` |
| `nsg-<stem>-bastion` | Azure BastionサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-agw` | App GatewayサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-apim` | APIMサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-pep` | Private EndpointサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-management` | 管理VMサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-portal` | PortalサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-broker` | BrokerサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-acme` | 公開TLS証明書サブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-index` | 監査索引サブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-relay` | 本文監査中継サブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-pii` | PII専用中継サブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-inspection` | Firewall検査用CAサブネットのNSG | `rg-<stem>-nw` |
| `nsg-<stem>-build` | 一時Linux VMサブネットのNSG | `rg-<stem>-nw` |
| `rt-<stem>-agw` | App Gatewayサブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-apim` | APIMサブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-management` | 管理VMサブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-portal` | Portalサブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-broker` | Brokerサブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-acme` | 公開TLS証明書サブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-index` | 監査索引サブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-relay` | 本文監査中継サブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-pii` | PII専用中継サブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-inspection` | Firewall検査用CAサブネットのルートテーブル | `rg-<stem>-nw` |
| `rt-<stem>-build` | 一時Linux VMサブネットのルートテーブル | `rg-<stem>-nw` |
| `agw-<stem>` | 公開Gateway・PortalへのApp Gateway | `rg-<stem>-nw` |
| `pip-agw-<stem>` | App GatewayのPublic IP | `rg-<stem>-nw` |
| `wafpol-g-base-<apimInstanceId>` | Gatewayの標準WAFポリシー | `rg-<stem>-nw` |
| `wafpol-p-base-<apimInstanceId>` | Portalの標準WAFポリシー | `rg-<stem>-nw` |
| `wafpol-p-auth-<apimInstanceId>` | Portal認証用WAFポリシー | `rg-<stem>-nw` |
| `wafpol-g-auth-<apimInstanceId>` | Gateway認証用WAFポリシー | `rg-<stem>-nw` |
| `wafpol-g-speech-<apimInstanceId>` | Speech STT・TTS共通WAFポリシー | `rg-<stem>-nw` |
| `wafpol-g-document-upload-<apimInstanceId>` | 文書アップロード用WAFポリシー | `rg-<stem>-nw` |
| `afw-<stem>` | TLS検査と外向き通信制御を行うAzure Firewall | `rg-<stem>-nw` |
| `pip-afw-<stem>` | Azure FirewallのPublic IP | `rg-<stem>-nw` |
| `afwp-<stem>` | Azure Firewallの通信ポリシー | `rg-<stem>-nw` |
| `rcg-acme` | 公開TLS証明書Job用のFirewallルールコレクショングループ | `rg-<stem>-nw` |
| `rcg-relay-index` | 本文監査中継・索引用のFirewallルールコレクショングループ | `rg-<stem>-nw` |
| `rcg-pii` | PII専用ACA基盤のFirewallルールコレクショングループ | `rg-<stem>-nw` |
| `ng-<stem>-firewall-ca` | Firewall検査用CA Job専用NAT Gateway | `rg-<stem>-nw` |
| `pip-<stem>-firewall-ca-egress` | Firewall検査用CA Jobの送信用Public IP | `rg-<stem>-nw` |
| `pip-apim-<stem>-<apimInstanceId>-management` | APIMの管理用Public IP | `rg-<stem>-nw` |
| `nic-<stem>-<用途>` | 各Private EndpointのNIC。`<用途>` は対応するPrivate Endpointと同じ | `rg-<stem>-nw` |
| `pep-<stem>-acr` | 非公開ACRへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-ops` | 維持管理資料専用StorageのBlob用Private Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-kv` | アプリ用Key VaultへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-kv-api` | APIM用Key VaultへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-certificate-blob` | 公開TLS証跡BlobへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-kv-tls` | 公開TLS証明書VaultへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-kv-rca` | Firewall検査用ルートCA VaultへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-kv-ica` | Firewall検査用中間CA VaultへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-sql` | 共有SQLサーバーへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-pii-receipts` | PII 検査記録用 Cosmos DB for NoSQL への Private Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-audit-event-hub` | 監査Event HubsへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-audit-platform-blob` | プラットフォーム監査BlobへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-audit-document-intelligence-blob` | Document Intelligence監査BlobへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-audit-foundry-<role>-<regionHash>-blob` | Foundry監査BlobへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-foundry-language` | 言語系FoundryへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-foundry-audio` | 音声系FoundryへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-foundry-creative` | 画像生成系FoundryへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-foundry-workflow` | ワークフロー系FoundryへのPrivate Endpoint | `rg-<stem>-nw` |
| `pep-<stem>-foundry-document` | Document IntelligenceへのPrivate Endpoint | `rg-<stem>-nw` |
| `privatelink.azurecr.io` | ACR用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.blob.core.windows.net` | Storage Blob用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.database.windows.net` | SQL用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.documents.azure.com` | Cosmos DB for NoSQL 用 Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.vaultcore.azure.net` | Key Vault用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.servicebus.windows.net` | Event Hubs用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.cognitiveservices.azure.com` | Foundry・Document IntelligenceのCognitive Services用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.openai.azure.com` | FoundryのOpenAI用Private DNS Zone | `rg-<stem>-nw` |
| `privatelink.services.ai.azure.com` | FoundryのServices用Private DNS Zone | `rg-<stem>-nw` |
| `apim-<stem>-<apimInstanceId>.azure-api.net` | 内部APIM用Private DNS Zone | `rg-<stem>-nw` |
| `<BrokerのACA既定ドメイン>` | Credential Broker用Private DNS Zone | `rg-<stem>-nw` |
| `apim-<stem>-<apimInstanceId>` | 内部APIM | `rg-<stem>-svc` |
| `cr<compact>app` | 非公開コンテナーレジストリ | `rg-<stem>-svc` |
| `kv-<stem>-app` | アプリ用Key Vault | `rg-<stem>-svc` |
| `kv-<stem>-api` | APIM用Key Vault | `rg-<stem>-svc` |
| `kv-<stem>-tls` | 公開TLS証明書を保管するKey Vault | `rg-<stem>-svc` |
| `kv-<stem>-rca` | Firewall検査用ルートCAのKey Vault | `rg-<stem>-svc` |
| `kv-<stem>-ica` | Firewall検査用中間CAのKey Vault | `rg-<stem>-svc` |
| `st<compact>cert` | 公開TLS証跡とCA状態のStorage | `rg-<stem>-svc` |
| `certificate-jobs` | 公開TLSの証跡と処理状態を保管するBlobコンテナー | `rg-<stem>-svc` |
| `aif-<stem>-language` | 言語系Foundryアカウント | `rg-<stem>-svc` |
| `aif-<stem>-audio` | 音声系Foundryアカウント | `rg-<stem>-svc` |
| `aif-<stem>-creative` | 画像生成系Foundryアカウント | `rg-<stem>-svc` |
| `aif-<stem>-workflow` | ワークフロー系Foundryアカウント | `rg-<stem>-svc` |
| `proj-<stem>-language` | 言語系Foundryプロジェクト | `rg-<stem>-svc` |
| `proj-<stem>-audio` | 音声系Foundryプロジェクト | `rg-<stem>-svc` |
| `proj-<stem>-creative` | 画像生成系Foundryプロジェクト | `rg-<stem>-svc` |
| `proj-<stem>-workflow` | ワークフロー系Foundryプロジェクト | `rg-<stem>-svc` |
| `di-<stem>` | Document Intelligence | `rg-<stem>-svc` |
| `sql-<stem>` | Gateway・Portalの共有SQLサーバー | `rg-<stem>-svc` |
| `sqldb-<stem>-credentials` | Credential BrokerのDB | `rg-<stem>-svc` |
| `sqldb-<stem>-portal` | PortalのDB | `rg-<stem>-svc` |
| `cosno-<stem>-pii` | PII 検査記録用の Azure Cosmos DB for NoSQL アカウント | `rg-<stem>-svc` |
| `cosmos-<stem>-masking` | PII 検査記録用の Cosmos DB データベース | `rg-<stem>-svc` |
| `receipts` | PII 検査記録を保存する Cosmos DB コンテナー | `rg-<stem>-svc` |
| `cae-<stem>-broker` | Credential BrokerのContainer Apps環境 | `rg-<stem>-svc` |
| `ca-<stem>-credentials` | Credential BrokerのApp | `rg-<stem>-svc` |
| `caj-<stem>-schema` | Credential Brokerのスキーマ移行Job | `rg-<stem>-svc` |
| `caj-<stem>-recon` | Credential Brokerの定期照合Job | `rg-<stem>-svc` |
| `cae-<stem>` | PortalのContainer Apps環境 | `rg-<stem>-svc` |
| `ca-<stem>-portal` | PortalのApp | `rg-<stem>-svc` |
| `caj-<stem>-psql` | Portalのスキーマ移行Job | `rg-<stem>-svc` |
| `cae-<stem>-audit` | 本文監査中継のContainer Apps環境 | `rg-<stem>-svc` |
| `cae-<stem>-pii` | PII専用中継のContainer Apps環境 | `rg-<stem>-svc` |
| `ca-<stem>-pii` | PII専用中継のApp | `rg-<stem>-svc` |
| `ca-<stem>-audit` | 本文監査中継のApp | `rg-<stem>-svc` |
| `cae-<stem>-audit-index` | 監査索引のContainer Apps環境 | `rg-<stem>-monitor` |
| `caj-<stem>-history` | 開発用の監査履歴照合Job（個別に作成する場合） | `rg-<stem>-monitor` |
| `caj-<stem>-audit-index`（31文字を超える場合は `caj-<stem>-index`） | 監査索引Job | `rg-<stem>-monitor` |
| `cae-<stem>-certificate` | 公開TLS証明書JobのContainer Apps環境 | `rg-<stem>-svc` |
| `caj-<stem>-tls` | 公開TLS証明書Job | `rg-<stem>-svc` |
| `cae-<stem>-firewall-ca` | Firewall検査用CAのContainer Apps環境 | `rg-<stem>-svc` |
| `caj-<stem>-ca-bootstrap` | Firewall検査用CAの初回発行Job | `rg-<stem>-svc` |
| `caj-<stem>-ca-scheduler` | Firewall検査用CAの更新スケジュールJob | `rg-<stem>-svc` |
| `caj-<stem>-ca-issuer` | Firewall検査用中間CAの発行Job | `rg-<stem>-svc` |
| `caj-<stem>-ca-applier` | Firewall検査用中間CAの適用Job | `rg-<stem>-svc` |
| `evhns-<stem>-audit` | 本文監査のEvent Hubs名前空間 | `rg-<stem>-monitor` |
| `payload-audit` | 本文監査用Event Hub | `rg-<stem>-monitor` |
| `st<compact>plat` | プラットフォーム監査Storage | `rg-<stem>-monitor` |
| `st<compact><roleCode><regionHash>` | Foundryの用途別監査Storage。用途コードは`l`・`c`・`a`・`w`。 | `rg-<stem>-monitor` |
| `st<compact>d<regionHash>` | Document Intelligence専用監査Storage | `rg-<stem>-monitor` |
| `gateway-audit-payload` | 本文監査のCapture着信先Blobコンテナー | `rg-<stem>-monitor` |
| `gateway-audit-index` | 本文監査の索引Blobコンテナー | `rg-<stem>-monitor` |
| `gateway-audit-state` | 監査索引処理のチェックポイント用Blobコンテナー | `rg-<stem>-monitor` |
| `id-<stem>-audit-capture` | Event Hubs Capture用マネージドID | `rg-<stem>-id` |
| `log-<stem>` | Log Analyticsワークスペース | `rg-<stem>-monitor` |
| `appi-<stem>` | Application Insights | `rg-<stem>-monitor` |
| `dash-<stem>-health` | [リソース健康診断](../../operations/azure-monitor.md#daily-health)。Azure Monitor 組み込みの `Microsoft.Dashboard/dashboards` に推奨略称の記載がないため、ここでは `dash` を採用。定義は子リソース `dashboardDefinitions/default` | `rg-<stem>-monitor` |
| 表示名 `日次点検 - <stem>` | [Azure Monitor 共有ブック](../../operations/azure-monitor.md#daily-health)。`Microsoft.Insights/workbooks` のリソース名は GUID 形式のため、配置先グループの ID と `daily-health` から固定生成 | `rg-<stem>-monitor` |
| `dcr-<stem>-windows` | Windowsイベントと性能値のデータ収集ルール | `rg-<stem>-monitor` |
| `dcr-<stem>-workspace` | Log Analyticsの取り込み時変換ルール | `rg-<stem>-monitor` |
| `ag-<stem>-ops` | Azure Monitorの運用担当者向けメール通知用アクショングループ | `rg-<stem>-monitor` |
| `export-<stem>-audit` | Log Analytics監査ログの長期保管向け転送設定 | `rg-<stem>-monitor` |
| `id-<stem>-audit-relay` | 本文監査中継用マネージドID | `rg-<stem>-id` |
| `id-<stem>-audit-index` | 監査索引用マネージドID | `rg-<stem>-id` |
| `id-<stem>-audit-pull` | 本文監査のイメージ取得用マネージドID | `rg-<stem>-id` |
| `id-<stem>-pii` | PII専用中継の実行用マネージドID | `rg-<stem>-id` |
| `id-<stem>-pii-pull` | PII専用中継のイメージ取得用マネージドID | `rg-<stem>-id` |
| `id-<stem>-cert-tls` | 公開TLS証明書の発行・更新用マネージドID | `rg-<stem>-id` |
| `id-<stem>-cert-pull` | 公開TLS・Firewall検査用CAのイメージ取得用マネージドID | `rg-<stem>-id` |
| `id-<stem>-certificate` | App Gatewayの公開TLS証明書読み取り用マネージドID | `rg-<stem>-id` |
| `id-<stem>-firewall-ca` | Firewall検査用CAのマネージドID | `rg-<stem>-id` |
| `id-<stem>-ca-bootstrap` | Firewall検査用CAの初回発行用マネージドID | `rg-<stem>-id` |
| `id-<stem>-ca-scheduler` | Firewall検査用CAの更新スケジュール用マネージドID | `rg-<stem>-id` |
| `id-<stem>-ca-issuer` | Firewall検査用中間CAの発行用マネージドID | `rg-<stem>-id` |
| `id-<stem>-ca-applier` | Firewall検査用中間CAの適用用マネージドID | `rg-<stem>-id` |
| `id-<stem>-credential-broker` | Credential Brokerの実行用マネージドID | `rg-<stem>-id` |
| `id-<stem>-credential-schema` | Credential BrokerのDB移行用マネージドID | `rg-<stem>-id` |
| `id-<stem>-credential-reconcile` | Credential Brokerの定期照合用マネージドID | `rg-<stem>-id` |
| `id-<stem>-credential-oidc` | Credential BrokerのEntraフェデレーション用マネージドID | `rg-<stem>-id` |
| `id-<stem>-portal-schema` | PortalのDB移行用マネージドID | `rg-<stem>-id` |
| `id-<stem>-portal-pull` | Portalのイメージ取得とDB接続用マネージドID | `rg-<stem>-id` |
| `id-<stem>-portal-auth` | PortalのEntraフェデレーション用マネージドID | `rg-<stem>-id` |
| `id-<stem>-portal-api-auth` | PortalのAPIトークン鍵読み取り用マネージドID | `rg-<stem>-id` |
| `id-<stem>-graph-obo` | Microsoft GraphのOBO用マネージドID | `rg-<stem>-id` |

Firewall検査用CAのJob名が31文字を超える場合は、該当名の `-ca` を省きます。
データ形式別のWAFポリシーは、配備対象のプロファイルごとに `rg-<stem>-nw` の `wafpol-<プロファイル名>-<apimInstanceId>` として作ります。

### サブネットと配置先

以下のサブネットはすべて `rg-<stem>-nw` の `vnet-<stem>` にあります。Azure FirewallとBastionはサービス指定のサブネット名を使います。Container Appsの各App・Jobは所属する環境を通じて接続します。

| サブネット設定キー | Azure名 | 接続するリソース |
| --- | --- | --- |
| `agw` | `AppGatewaySubnet` | App Gateway |
| `pep` | `PrivateEndpointSubnet` | SQL、Vault、ACR、Storage、Event Hubs、FoundryなどのPrivate Endpoint |
| `firewall` | `AzureFirewallSubnet` | Azure Firewall |
| `apim` | `ApiManagementSubnet` | 内部APIM |
| `management` | `ManagementSubnet` | Windows管理VM |
| `bastion` | `AzureBastionSubnet` | この環境に配備する場合のAzure Bastion |
| `portal` | `PortalSubnet` | PortalのApp・Job用ACA環境 |
| `broker` | `CredentialBrokerSubnet` | Credential BrokerのApp・Job用ACA環境 |
| `acme` | `CertificateJobSubnet` | 公開TLS証明書Job用ACA環境 |
| `index` | `AuditIndexSubnet` | 監査索引Job用ACA環境 |
| `relay` | `AuditRelaySubnet` | 本文監査中継用ACA環境 |
| `pii` | `PiiMaskingSubnet` | PII専用中継用ACA環境 |
| `inspection` | `FirewallCaJobSubnet` | Firewall検査用CA JobのACA環境 |
| `build` | `BuildWorkerSubnet` | イメージを作る一時Linux VMと、公開TLSの証跡Blobを読む別の一時Linux VM |

Windows管理VMへの本人接続と復旧は運用手順を参照してください。 [Windows管理VM](../../operations/management-vm-access.md)

新規ビルドが必要なイメージごとに一時Linux VMと試行専用のユーザー割り当てマネージドIDを作成します。処理後は条件付きロールを先に解除し、VM、NIC、OSディスク、専用IDを回収します。現在のACRで同じソースから作ったイメージを再利用できる場合は、一時VMと専用IDの作成を省きます。公開TLSの証跡を読み取るときは別の一時VMと専用IDを作り、指定Blobの読み取り権限を付けます。VMの操作には Managed Run Command を使い、NSGで受信を拒否します。試行IDは中断後の再試行と残存資源を区別します。強制中断時は80分のゲスト停止タイマーが作動し、期限切れ資源は後続の回収処理で削除します。 [回収と撤去](../../operations/teardown.md)

## Azureタグ

| キー | 値 |
| --- | --- |
| `azd-product` | `productName`。製品を識別する資材固有のキー。 |
| `azd-env-name` | `environmentName`。Azure Developer CLIの環境識別にも使用。 |
| `deployment` | Bicepで配備する資源は `bicep`。一時Linux VMなどをスクリプトからARM APIで直接作る場合は `script`。 |
| `module` | 所属RGに対応する `nw`、`monitor`、`svc`、`maint`、`id`。 |

リソースグループとタグ対応の構築資源は同じ4つの共通タグを使います。Azure Developer CLIが照合するARM配備履歴にも `azd-env-name` を付けます。Firewall CAの `purpose` やワーカーの試行タグは、用途や回収対象を照合するために使います。サブネットやRBAC割当のようにタグに対応しない資源は、親資源とリソースIDで確認します。 [Azure Developer CLIの環境検出](https://learn.microsoft.com/azure/developer/azure-developer-cli/tooling-environment-faq#how-does-azd-find-the-azure-resource-to-deploy-my-code-to) · [Azureタグの対応範囲](https://learn.microsoft.com/azure/azure-resource-manager/management/tag-support)

## OAuth providerの登録と定義

保護paramsの標準登録は次の形です。APIリソースのegakumi-api Client IDは`entra.audience`へ入れ、下流OAuth Client IDと混同しません。

```json
{
  "credentialProviders": {
    "graphDelegated": {
      "clientId": "<GRAPH_OAUTH_CLIENT_ID>"
    }
  }
}
```

共通configは表示名とプール容量を定義します。Graphの委任権限はEntraのGraph用アプリに登録します。

```json
{
  "credentialProviders": {
    "graphDelegated": {
      "displayName": "Delegated Graph connection",
      "pool": { "count": 12, "capacity": 8000 }
    }
  }
}
```

追加接続はconfigの`credentialProviders.additional[]`に`name`・`displayName`・`resourceUri`を置き、必要に応じて`connectionNames`・`identityEndpoint`・`identityIdProperty`・`pool`を指定します。paramsの同じ`additional[]`へ`name`と`clientId`を置きます。同じテナントのEntraアプリと、APIMのフェデレーション対応プロバイダー設定を使います。

追加定義と登録は論理名で1対1に照合します。登録したアプリID、物理プロバイダー、プール所属、本人の `tid+oid` を各工程で検証します。

`config.gateway.authentication.credentialLogin`は `providerNames` と共通セッション設定を定義します。保護paramsへは、専用マネージドIDへの信頼を登録したCredentialアプリのClient IDを記載します。

```json
{
  "gateway": {
    "authentication": {
      "credentialLogin": {
        "identity": {
          "clientId": "<IDENTITY_APP_CLIENT_ID>"
        }
      }
    }
  }
}
```

テナントは `tenantId` から導出します。 [Entraアプリの役割](../identity/entra-apps.md)
