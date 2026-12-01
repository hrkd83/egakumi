# 04. 基盤構築用のparamsを準備する

前：[03. DNS用マネージドIDの準備](03-dns-identity.md) · [README](../../README.md#新規クローンから構築する) · 次：[05. 基盤を構築する](05-build-infra.md)

## このページのゴール

第01章のひな型へ、導入先のID・名前・IP計画・公開名・連絡先、DNS用ID、SQL管理者グループを記入し、FirewallのTLS検査用CAを準備します。`capacity` に記入済みの容量を確認し、導入先の処理量に合わせて調整します。EntraアプリのClient IDは第08〜11章で追記します。 [paramsリファレンス](../reference/configuration/parameters.md)

## 4-1. paramsとconfigの役割

| 場所 | 管理するもの |
| --- | --- |
| `.local/<environment>/params.local.json` | 導入先ごとの容量・ID・公開名・IP計画・連絡先。基盤構築後にアプリClient IDを追記 |
| `infra/config/{prod,stg,dev}.json` と `infra/config/capacity/` | 環境別のSKU・ゾーン・冗長化、監査保持、Foundryモデルの定義などの標準設定 |
| `.local/<environment>/secrets/` | 対話入力や保護された鍵生成で保存する秘密ファイルと、Firewallの公開ルートCA証明書 |
| 資材のコード・API正本 | 固定の通信・認証契約、標準API、params/configから導出する内部設定 |

準備コマンドは `../../infra/config/<profile>.json` をparamsのconfig参照へ設定します。管理VMのSSH公開鍵とFirewallの公開ルートCA証明書のファイル名はconfigで定義します。ファイルは同じ環境の `secrets/` に置きます。`.local/` と `.azure/` はチェックアウト直下だけに置き、リンクと所有者専用権限を確認します。

エディター向けのSchemaは、[公開paramsの例](../../params/)の隣に[params用](../../params/params.schema.json)、[標準config](../../infra/config/)の隣に[config用](../../infra/config/options.schema.json)を置いています。[configuration schema](../../infra/config/configuration.schema.json)は、API配列・完全なprovider・導出値を含む内部合成形式の参照です。内部形式の項目を、そのまま公開params/configへ追加することはできません。

配備・再開・撤去は、準備時に選択した標準configを使います。環境名を変えても標準configは切り替わりません。エディターには `../../params/params.schema.json` を指定します。

## 4-2. 環境別paramsと自動生成IDを確認する

第1章の[準備コマンド](01-prerequisites.md#1-5-環境別のローカル領域を準備する)で、選んだ公開exampleからparamsを作成します。本番は `--profile prod`、ステージング検証は `stg`、開発は `dev` を選びます。環境名は最大4文字、製品名は最大12文字です。環境名はSKUの選択とは独立です。

```sh
export DEPLOY_LOCAL_DIRECTORY="$(pwd)/.local/${DEPLOY_ENVIRONMENT}"
export DEPLOY_PARAMS_FILE="$DEPLOY_LOCAL_DIRECTORY/params.local.json"
export WORKFORCE_CONFIG="$DEPLOY_PARAMS_FILE"
test -f "$DEPLOY_PARAMS_FILE"
```

公開例の`services.apimInstanceId`は`<AUTO_GENERATED_APIM_INSTANCE_ID>`です。これはテンプレートの初回自動生成マーカーであり、固定の配備IDではありません。`prepare_local_environment.py`が初回に英小文字・数字6文字のIDへ置換し、paramsへ保存します。通常の再実行は既存params全体と保存済みIDを保持します。`azd up`、登録、更新、撤去の読込時にIDを再生成しません。未解決マーカーや不正な既存IDは検証で停止し、暗黙に修復しません。

APIM名・用途別WAF名・EntraのCM戻り先・ライフサイクル所有確認は同じ保存済みIDを使います。撤去後の新規構築だけは[新しい識別子の準備](../operations/teardown.md#撤去後に新しく構築する)とCM戻り先更新を先に行います。

公開例のGUID・ホスト・CIDR・会社名・メールは実値から独立した架空例です。導入先の値は生成した保護paramsに記入します。既存paramsへ公開例を重ねてコピーせず、別環境の入力・state・秘密も自動流用しません。

公開例には環境別の `capacity` を記入済みです。App Gatewayの台数範囲、APIMのユニット数、Brokerのレプリカ数範囲とSQLの容量が対象です。準備コマンドで作成したparamsで全項目を確認します。容量項目の欠落は設定検証でエラーになります。Foundryは3環境とも最小容量で初期配備し、構築後にポータルで調整します。 [必須の容量設定と公開例](../reference/configuration/parameters.md#環境ごとに確定する容量) · [Foundryの容量とクォータ](../reference/configuration/capacity/foundry.md)

準備コマンドの再実行は保存済みの入力を保持します。容量の必須項目に不足がある場合は、選択したプロファイルの公開例を参照してparamsへ記入します。

## 4-3. 環境の値を記入する

1. `subscriptionId`・`tenantId`・製品／環境名と、基盤の `location`・Foundry の `foundryLocation` を確定する。
2. `network.addressSpaces`と`network.subnetPrefixes`をIP計画へ合わせる。[公開例の割り当て](../reference/configuration/parameters.md#公開例のvnet割り当て)を参考に、導入先で使用可能な範囲を確認する。公開入口の接続元を絞る場合は、構築後にAzureポータルで設定する。 [公開入口の制限](../operations/network-security-groups.md#構築後に公開入口を絞る)
3. Gateway／Portalの公開FQDN、APIM発行者、監視通知先、ACME連絡先を記入する。証明書DNS名は公開FQDN2件から自動生成する。
4. 第02章と第03章で確認したDNS用Subscription ID、検証専用ゾーンとDNS用UAMIの完全なリソースID、Gateway・Portalのチャレンジ用CNAMEの宛先を設定する。
5. `management.adminUsername`を設定する。保守時の本人権限は[管理VMの運用](../operations/management-vm-access.md)に従う。
6. `sqlAdministration.entraDbaGroupId` と `sqlAdministration.entraDbaGroupName` に、共通テナントのDBAグループのObject IDと表示名を設定する。

### 証明書検証の公開DNS設定

| paramsの項目 | 設定する値 |
| --- | --- |
| `certificate.azureDnsSubscriptionId` | 公開ゾーンと検証専用ゾーンが属するDNS用Subscription ID |
| `certificate.azureDnsValidationZoneResourceId` | 検証専用ゾーンの完全なリソースID |
| `certificate.azureDnsManagedIdentityResourceId` | 検証専用ゾーンのTXT権限を付けたUAMIの完全なリソースID |
| `certificate.azureDnsChallengeAliases.gateway` | Gatewayのチャレンジ用CNAMEが指す宛先FQDN |
| `certificate.azureDnsChallengeAliases.portal` | Portalのチャレンジ用CNAMEが指す宛先FQDN |

宛先FQDNは[第02章](02-public-dns.md)で照合した検証専用ゾーン内の別々の名前を、末尾のドットを省いて記入します。DNS-01には[Azure DNSの専用TXTアダプター](03-dns-identity.md#4-検証専用ゾーンのtxt操作権限を割り当てる)を使います。

### 基盤構築後に追記するEntraアプリの設定

| 役割 | paramsに置く値 |
| --- | --- |
| [API](08-entra-api.md) | `gateway.authentication.entra.audience` |
| [Credential](09-entra-credential.md) | `gateway.authentication.credentialLogin.identity.clientId` |
| [Portal](10-entra-portal.md) | `portal.authentication.clientId` |
| [Graph用アプリ](11-entra-graph.md) | `credentialProviders.graphDelegated.clientId` |

すべてのアプリでApplication (client) IDを使い、共通の`tenantId`に登録します。API試用はこの基盤構成で既定有効です。試用をメンテナンスで一時停止する場合は`portal.apiAuthentication.enabled`を`false`にしてPortalだけ再配備します。Gateway OBOとPortal認証の各マネージドIDは、基盤構築後に同じ環境の配備記録から照合します。

### AzureとEntraのテナント指定

`tenantId`は構築先サブスクリプション、Azure RBAC、Entraアプリ登録、利用者認証に共通の必須項目です。標準Graphの`oauthTenantId`と接続窓口identityの`tenantId`もこの項目から導出します。

管理VMに接続する担当者へは、保守時に [本人のAzure RBAC](../operations/management-vm-access.md) を付与して回収します。

### Gateway全体の認証とAPIごとの認可

購読キーヘッダーは`api-key`、社員委任scopeは`Gateway.Invoke`で資材固定です。キーあり要求はAPIMの購読検証、キーなしBearer要求はEntra JWT検証へ進みます。対象はAPI正本から求め、認証方式の切替、許可Client ID一覧、対象API一覧をparamsへ入力しません。APIの`subscriptionRequired:true`と専用open ProductによるBearer経路を構成します。

公開paramsに置くのはAPIアプリの`audience`です。`userLimits`はconfigに置き、標準configの要求回数はユーザー単位で60秒あたり1,000件です。トークン単位の制限は既定で無効です。例外発行の購読キーには共通の利用上限を設定しません。

```json
{
  "gateway": {
    "authentication": {
      "entra": { "audience": "<API_APP_CLIENT_ID>" }
    }
  }
}
```

共通の制限値と変更時の確認は[標準config](../reference/configuration/config-options.md)を参照してください。

共通Named Valuesのtenant／audienceはparams、scopeは固定資材、userLimitsはconfigから内部生成します。手入力欄やNamed Valuesの手動変更を増やしません。API正本・policyの読戻し、revision、Product所属、キー範囲と復旧の確認は[Entraアプリの役割](../reference/identity/entra-apps.md)と[追加受入項目](../testing/integration-tests.md#entra-gateway-oauthと専用open-productの追加受入)に従います。

### 基盤作成とAPI利用を分けて選ぶ

標準APIは[API正本](../../apps/api-gateway/apis/)から解決します。解決したAPI配列や環境固有URLをparamsへ書き戻しません。

| 入口 | 実行範囲 |
| --- | --- |
| `azd up`（`azd provision`と同じ） | 基盤と両アプリのDB、Portal初期サンプル、Gateway OBO・Credential・Portal認証専用のマネージドIDを用意する |
| 個別配備コマンド、`--execute`なし | 計画を確認する |
| 個別配備コマンド、`--execute`あり | 指定したアプリの反映を実行する |

## 4-4. ローカルで設定を検査する

```sh
python3 -B scripts/deployment/helpers/configuration.py validate --config "$DEPLOY_PARAMS_FILE"
```

未知項目・ID形式・IP重複・認証の組合せ等を検査します。secret値、Azure権限、実モデルの配備可否、通信の受入はこの検査で確認しません。秘密ファイルがない場合は、正式手順の保護された対話入力を使います。

## 次へ進む前の確認

- 導入先ID・公開名・IP計画・連絡先・DNS用ID・ACME検証専用ゾーン・チャレンジ用CNAMEの宛先・SQL管理者グループを保護paramsに設定した。
- 初回生成済みAPIM IDが6文字で、未解決マーカーが残っていない。
- secret値をJSONへ記載せず、明示した保護参照を確認した。
- 参照したconfigと資材の固定契約を確認した。
- ローカル入力検証と、Azure反映・実接続受入を区別した。

次：[05. 基盤を構築する](05-build-infra.md) · [標準configのリファレンス](../reference/configuration/config-options.md)
