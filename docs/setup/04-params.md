# 04. 基盤構築用のparamsを準備する

前：[03. DNS用マネージドIDの準備](03-dns-identity.md) · [README](../../README.md#新規クローンから構築する) · 次：[05. 基盤を構築する](05-build-infra.md)

第01章で作成した `params.local.json` に、第01〜03章で確認した導入先の設定、DNS 用 ID、SQL 管理者グループなどを記入します。`capacity` の標準値を導入先の処理量に合わせて確認・調整し、基盤を構築する前にローカルで設定を検査します。 [paramsリファレンス](../reference/configuration/parameters.md)

## 前提情報

| 場所 | 管理するもの |
| --- | --- |
| `.local/<environment>/params.local.json` | この章で編集する、導入先の容量・ID・公開名・IP計画・連絡先 |
| `infra/config/{prod,stg,dev}.json` と `infra/config/capacity/` | 環境別のSKU・ゾーン・冗長化、監査保持などの標準設定 |
| `apps/foundry/models.json` | Foundryの個別配備に使う標準モデル候補 |

第01章で選んだ標準configの参照先は `configFile` に設定済みです。実環境の値は環境別の `params.local.json` に記入し、所有者専用の権限で保護します。エディターで各項目の型や制約を確認できます。 [params schema](../../params/params.schema.json)

## 4-1. 環境別paramsと自動生成IDを確認する

`DEPLOY_ENVIRONMENT` に第01章で決めた環境名を設定し、次のコマンドで使用するparamsの場所とファイルの有無を確認します。ひな型は第01章の準備コマンドで作成します。 [第01章の準備コマンド](01-prerequisites.md#1-5-環境別のローカル領域を準備する)

```sh
export DEPLOY_LOCAL_DIRECTORY="$(pwd)/.local/${DEPLOY_ENVIRONMENT}"
export DEPLOY_PARAMS_FILE="$DEPLOY_LOCAL_DIRECTORY/params.local.json"
export WORKFORCE_CONFIG="$DEPLOY_PARAMS_FILE"
test -f "$DEPLOY_PARAMS_FILE"
```

- `configFile` が、第01章で選んだプロファイルの標準configを指していることを確認します。
- `services.apimInstanceId` が、準備コマンドで生成された英小文字・数字6文字になっていることを確認します。公開例の `<AUTO_GENERATED_APIM_INSTANCE_ID>` が残っている場合は、第01章の準備結果を確認します。
- `capacity` に、Application Gatewayの台数、APIMのユニット数、Credential Brokerのレプリカ数、Broker用SQLの容量が入っていることを確認します。 [環境別の標準容量](../reference/configuration/parameters.md#環境ごとに確定する容量)

## 4-2. 環境の値を記入する

4-1 で確認した `params.local.json` をエディターで開き、第01〜03章で控えた値で、ひな型の該当項目を置き換えます。4-1 で確認した `configFile` と `services.apimInstanceId` はそのまま使います。

### AzureとEntraのテナント指定

`subscriptionId` に第01章で確定した基盤用サブスクリプションの ID を、`tenantId` にそのサブスクリプションが属する共通テナントの ID を設定します。

### 名前・リージョン・ネットワークと連絡先

| paramsの項目 | 設定する値 |
| --- | --- |
| `productName`、`environmentName` | 第01章で確定した製品名と環境名 |
| `location`、`foundryLocations`、`documentIntelligenceLocation` | 基盤、Foundry 4用途、Document Intelligenceのリージョン。各用途の診断監査Storageも同じリージョンに配置する。第01章で控えたリージョン識別子を使う |
| `foundryLocations` | 任意。Foundryアカウント別のリージョンを設定できる。 [設定例](../reference/configuration/parameters.md#foundryを複数リージョンに配置する例) |
| `network.addressSpaces` | IP計画のVNetアドレス範囲をCIDRの配列で指定 |
| `network.subnetPrefixes` | ひな型にある各サブネットのCIDRをIP計画に合わせる。VNetの範囲内で重複のない値を使用 |
| `network.subnetPrefixes.bastion` | Bastion 用の重複のない `/26`。この区画に `AzureBastionSubnet` を作成 |
| `management.rdpSourceCidrs` | `private` では承認済み踏み台が送信元になるIPv4 CIDRを指定する。`bastion` では空配列 |
| `gateway.publicHostName`、`portal.publicHostName` | GatewayとPortalの公開FQDN。ホスト名のみを記入 |
| `services.publisherName`、`services.publisherEmail` | APIM発行者の表示名とメールアドレス |
| `monitoring.operatorEmailAddresses` | 監視通知先のメールアドレス。1件の場合も配列で指定 |
| `certificate.contactEmail` | ACMEの連絡先メールアドレス |
| `management.adminUsername` | 管理VMのローカル管理者ユーザー名 |
| `management.bastionAllowedSourceCidrs` | Azure ポータルを開くブラウザーから Bastion の HTTPS 443 へ接続する際の、承認済み公開 IPv4 CIDR を1件以上指定。固定 IP 1 件の場合は `/32` |
| `sqlAdministration.entraDbaGroupId`、`sqlAdministration.entraDbaGroupName` | 第01章で確認したSQL管理者グループのObject IDと表示名 |
| `capacity` | 標準値を確認し、処理量に合わせて調整が必要な項目を変更 |
| `tags` | 任意の追加タグ。製品名は `azd-product`、環境名は `azd-env-name` に資材が設定 |

[ひな型のVNet割り当て](../reference/configuration/parameters.md#公開例のvnet割り当て) · [環境別の容量入力](../reference/configuration/parameters.md#環境ごとに確定する容量)

クラウドプロキシを使う場合は、Azure ポータルを開くブラウザーから Bastion 宛てに使う承認済み出口をネットワーク担当者と確認します。ブラウザーの IP 確認サイトが示す値は、そのブラウザーがサイトへ接続したときの出口です。宛先ごとに出口が変わる場合は、Bastion のホスト名に対するプロキシの通信ログで照合します。RDP 接続後は Bastion の監査ログに `ClientIpAddress` が記録されていれば、その値を照合できます。 [Bastion の接続要件](https://learn.microsoft.com/en-us/troubleshoot/azure/bastion/troubleshoot-connection-blocked-ports) · [Bastion 監査ログの列](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/tables/microsoftazurebastionauditlogs)

### 証明書検証の公開DNS設定

| paramsの項目 | 設定する値 |
| --- | --- |
| `certificate.azureDnsSubscriptionId` | 第02章で控えた、公開ゾーンと検証専用ゾーンが属するDNS用サブスクリプションのID |
| `certificate.azureDnsValidationZoneResourceId` | 第02章で控えた検証専用ゾーンの完全なリソースID |
| `certificate.azureDnsManagedIdentityResourceId` | 第03章で控えた、検証専用ゾーンのTXT権限を付けたUAMIの完全なリソースID |
| `certificate.azureDnsChallengeAliases.gateway` | Gatewayのチャレンジ用CNAMEが指す宛先FQDN |
| `certificate.azureDnsChallengeAliases.portal` | Portalのチャレンジ用CNAMEが指す宛先FQDN |

宛先FQDNは[第02章](02-public-dns.md)で照合した2件を、末尾のドットを省いて記入します。入力した値を控えと照合し、ファイルを保存します。

### Firewall のルート CA を自動更新する場合（任意）

`network.firewallRootRotationEnabled` の既定値は `false` です。省略しても初回のルート CA 発行と中間 CA の定期更新は行います。

ルート CA の自動更新も導入する環境だけ、[対応イメージの登録と権限の確認](../operations/secrets-and-certificates.md#ルート-ca-の自動更新を有効にする前に)を済ませてから `true` を指定します。対応版の登録がない状態で `true` にすると、配備は停止します。入力検査の成功だけでは有効化を確認できません。

### 日本語の監視メールの構築入力を設定する

新規構築では日本語の監視通知を準備します。言語の選択は不要です。`monitoring.operatorEmailAddresses` に、試験メールと定期配信の受信に合意した宛先を設定します。日本語メールは先頭の宛先がTo、2件目以降がBccです。`probe`、`standby`、`live` では[宛先の入力条件](../reference/configuration/parameters.md#notification-addresses)に従い、ToとBccの合計を50件以下にします。Azure Monitorの標準メールは、[定期配信を検証した後の切替](08-notification-delivery.md#notification-switch)まで維持します。通知ジョブの死活監視には切替後も標準メールを使います。

**新規構築**では `monitoring.notificationSettings` の3項目を確認します。`phase` は初期値の `prepare` のままにし、`dataLocation` は両サービス共通の保管地域に設定します。`domainName` の[架空例](../reference/configuration/parameters.md#通知用の公開例)を第02章で決めた送信ドメインに置き換えます。通知用の2つのサービス名は[Bicepが自動生成](../reference/configuration/parameters.md#通知用のサービス名)するため、入力は不要です。

**`monitoring.notificationSettings` を指定する場合は、全段階で `network.subnetPrefixes.mail` が必須です。** 3つの公開ひな型はいずれも送信専用の `NotificationSenderSubnet` に `/27` を明示しています。新規の場合はVNet内で他のサブネットと重複しない `/27` を指定します。通知設定のない既存環境では `mail` も省略します。

**既存環境を移行する場合**は、通知用資源の作成状況を先に確認します。準備コマンドは既存のparamsを上書きしません。

- 通知用資源が未作成なら、旧設定の `monitoring.japaneseNotificationsEnabled` と `notificationSettings` 内の `emailServiceName`、`communicationServiceName` が残っていれば削除し、上記3項目と `network.subnetPrefixes.mail` を設定します。`monitoring.notificationSettings` を省略した既存環境では、再配備しても通知用資源を追加しません。
- 手動で命名した通知用資源がある場合、自動生成名への移行は行われません。送信ドメインの重複登録を防ぐため、既存の名前とリンク先を確認し、移行方法を決めてから入力を変更します。
- 専用ACSにリンク済みで、これから試験に進む場合は、`phase` を `link` のままにし、[既存環境の送信経路を確認](#notification-existing-network)します。

| 項目 | 設定する値 |
| --- | --- |
| `phase` | `prepare` で送信ドメインを作成し、[第07章](07-notification-dns.md)でDNSを検証する。[第08章](08-notification-delivery.md)で `link` により専用ACSに接続し、`probe` で試験メール1通の受信を確認する。`standby` で手動待機し、アプリの受入確認後に `live` で定期配信を始める。動作確認後に標準通知を切り替える。初回構築では `job` を挟まない |
| `dataLocation` | 両サービスで共通のデータ保管地域 |
| `domainName` | [第02章](02-public-dns.md)で決めた送信専用のサブドメイン。架空の例は `alerts.example.com` |
| `imageDigest` | `job`、`probe`、`standby`、`live` で必須。非公開ACRの `notification-worker` と照合したイメージのダイジェストを指定する |

送信名は `senderUsername` を省略すると `DoNotReply` になります。公開ひな型3種では[共通設定](../../infra/config/capacity/azure-monitor.json)で `monitoring.enableLogAlerts=true` が適用されます。params への追記は不要です。

既存の基盤でログ監視が無効な場合は、現在の段階（手動待機中なら `standby`）を維持し、ログ監視を有効にして[第05章の基盤更新](05-build-infra.md#notification-foundation)を行います。[8-5](08-notification-delivery.md#notification-live)で `live` に変更する前に、`state/latest.json` の `outputs.ingressMonitoringPlan.enableLogAlerts` が `true` であることを確認します。

`job` は送信を伴わない独立した試行です。ログ監視を有効にし、専用ACSへのリンクを確認した環境で使います。試行の監視ジョブが残っている間は、[配備前の検査](../../scripts/deployment/helpers/notification_preflight.py)が `probe` への移行を拒否します。送信環境を作成した後も `job` には戻しません。

<a id="notification-existing-network"></a>

### 既存環境の送信経路を確認する

1. AzureでVNetの全アドレス空間と既存の全サブネットの名前・アドレス範囲を確認し、保護された入力と照合します。入力で省略していた自動割り当て分も確認します。
2. `NotificationSenderSubnet` が既にあれば、同じ `/27` を `network.subnetPrefixes.mail` に固定します。ない場合だけVNet内の未使用の `/27` を指定します。[第05章の入力検査](05-build-infra.md)で、既存のアドレスがすべてAzureの現状と一致することを確認します。新規用の空きがない、または既存の割り当てが変わる場合は、配備を止めてIP計画を確認します。
3. 専用ACSにリンク済みで試験前なら `phase` は `link` を維持します。送信経路や基盤の引き渡し情報 `notificationPlan` が不足していれば、[第05章の既存環境の更新](05-build-infra.md#notification-foundation)に進みます。検証済みのDNS、リンク、取り込み済みの同じイメージは照合して再利用します。既に送信ジョブがある場合は、稼働中の段階を維持します。

各段階で入力を変更したら、次節の検査を実行します。

## 4-3. ローカルで設定を検査する

```sh
python3 -B scripts/deployment/helpers/configuration.py validate --config "$DEPLOY_PARAMS_FILE"
```

`valid: true` と終了コード `0` を確認します。エラーがあれば、表示された項目の値を修正して再実行します。このコマンドで確認するのは、ID形式、IPの重複、DNSの入力形式などのローカル設定です。

## 次へ進む前の確認

- 導入先ID・公開名・IP計画・連絡先・DNS用ID・ACME検証専用ゾーン・チャレンジ用CNAMEの宛先・SQL管理者グループを保護paramsに設定した。
- 初回生成済みAPIM IDが6文字で、未解決マーカーが残っていない。
- 新規構築では送信ドメインと保管地域を確認し、`phase` が `prepare` であることを確認した。
- 通知設定を使う場合は `network.subnetPrefixes.mail` に送信専用の `/27` を明示し、既存のアドレス範囲が変わらないことを確認した。
- 標準configと容量を確認し、ローカルの設定検査が成功した。

次：[05. 基盤を構築する](05-build-infra.md)
