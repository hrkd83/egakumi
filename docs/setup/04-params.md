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

新規構築では日本語の監視通知を準備します。言語の選択は不要です。`monitoring.operatorEmailAddresses` に通知先を設定します。日本語メールの実送信は未実装のため、構築資材はAzure Monitorの標準メールを有効に保ちます。

**新規構築**では `monitoring.notificationSettings` の3項目を確認します。`phase` は初期値の `prepare` のままにし、`dataLocation` は両サービス共通の保管地域に設定します。`domainName` の[架空例](../reference/configuration/parameters.md#通知用の公開例)を第02章で決めた送信ドメインに置き換えます。通知用の2つのサービス名は[Bicepが自動生成](../reference/configuration/parameters.md#通知用のサービス名)するため、入力は不要です。

**既存環境を移行する場合**は、通知用資源の作成状況を先に確認します。準備コマンドは既存のparamsを上書きしません。

- 通知用資源が未作成なら、旧設定の `monitoring.japaneseNotificationsEnabled` と `notificationSettings` 内の `emailServiceName`、`communicationServiceName` が残っていれば削除し、上記3項目を設定します。`monitoring.notificationSettings` を省略した既存環境では、再配備しても通知用資源を追加しません。
- 手動で命名した通知用資源がある場合、自動生成名への移行は行われません。送信ドメインの重複登録を防ぐため、既存の名前とリンク先を確認し、移行方法を決めてから入力を変更します。

| 項目 | 設定する値 |
| --- | --- |
| `phase` | `prepare` で送信ドメインを作成し、[第05章の5-6](05-build-infra.md#notification-dns)でDNS検証後に `link`、通知ジョブの試行時に `job` へ進む |
| `dataLocation` | 両サービスで共通のデータ保管地域 |
| `domainName` | [第02章](02-public-dns.md)で決めた送信専用のサブドメイン。架空の例は `alerts.example.com` |
| `imageDigest` | `job` に進むときに照合済みの通知用イメージのダイジェストを追加する |

送信名は `senderUsername` を省略すると `DoNotReply` になります。各段階で入力を変更したら、次節の検査を実行します。

## 4-3. ローカルで設定を検査する

```sh
python3 -B scripts/deployment/helpers/configuration.py validate --config "$DEPLOY_PARAMS_FILE"
```

`valid: true` と終了コード `0` を確認します。エラーがあれば、表示された項目の値を修正して再実行します。このコマンドで確認するのは、ID形式、IPの重複、DNSの入力形式などのローカル設定です。

## 次へ進む前の確認

- 導入先ID・公開名・IP計画・連絡先・DNS用ID・ACME検証専用ゾーン・チャレンジ用CNAMEの宛先・SQL管理者グループを保護paramsに設定した。
- 初回生成済みAPIM IDが6文字で、未解決マーカーが残っていない。
- 新規構築では送信ドメインと保管地域を確認し、`phase` が `prepare` であることを確認した。
- 標準configと容量を確認し、ローカルの設定検査が成功した。

次：[05. 基盤を構築する](05-build-infra.md)
