# 09. Graph用アプリとAPIMの本人接続を準備する

前：[08. egakumi-portalの登録](08-entra-portal.md) · [README](../../README.md#新規クローンから構築する) · 次：[10. Gatewayの個別配備](10-deploy-gateway.md)

`egakumi-graph` は、購読キーで呼ばれたGraph APIが利用するAPIM Credential ManagerのOAuthクライアントです。利用者が自分のMicrosoft Graph接続を作成するときに使います。GatewayのAPI認可は[egakumi-api](06-entra-api.md)、接続を始める利用者の本人確認は[egakumi-credential](07-entra-credential.md)が担当します。

APIMのプロバイダーにはGraph用アプリのClient IDが必要です。Entraのフェデレーション資格情報には、APIMでそのプロバイダーを作成した後に得られる値を使います。担当が分かれている場合は、各工程の設定値と結果を保護された方法で引き継ぎます。

| 工程 | 担当 | 次へ渡すもの |
| --- | --- | --- |
| 9-1. アプリ登録に使う値を確認 | 構築担当 | 対象テナント、アプリ名、CMのWeb戻り先 |
| 9-2. アプリの登録・同意 | Entra担当 | Directory (tenant) ID、Application (client) ID、登録と同意の確認結果 |
| 9-3. CMのプロバイダーを準備 | 構築担当 | プロバイダー名ごとのIssuer・Subject・Audience |
| 9-4. フェデレーション資格情報を登録 | Entra担当 | 資格情報の登録と照合の結果 |
| 9-5. EntraとAPIMの設定を照合 | APIMとEntraアプリを読み取れる担当 | 照合の結果とGateway配備に使う保護記録 |

## 9-1. 構築担当が登録に使う値を確認する

[第05章](05-build-infra.md)の配備記録と保護paramsを確認してから、リポジトリのルートで次を実行します。コマンドはローカルのBicep CLIで名前とURIを求めます。出力されたAPIM名を今回の配備記録と照合します。

```sh
python3 -I -B scripts/setup/prepare_registration.py --config "$DEPLOY_PARAMS_FILE"
```

出力の `credentialManagerRedirectUri` が登録値です。形式は `https://authorization-manager.consent.azure-apim.net/redirect/apim/<APIM_NAME>` です。環境固有の出力を保存する場合は、同じ環境の `.local/<environment>/evidence/` を使います。 [MicrosoftのCredential Manager構成](https://learn.microsoft.com/en-us/azure/api-management/credentials-how-to-azure-ad)

第05章の基盤と[第06章のAPI用アプリ](06-entra-api.md)に使用したテナント、Graph用のアプリ名（例 `egakumi-graph`）、確認したWeb戻り先を登録に使います。

## 9-2. Entra担当がGraph用アプリを登録する

1. Azureポータルで9-1で確認したテナントを開き、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を選びます。
2. Graph用のアプリ名を入力し、サポートされるアカウントの種類で「この組織ディレクトリ内のアカウントのみ（シングルテナント）」を選びます。
3. リダイレクトURIに「Web」を選び、9-1で確認したWeb戻り先を入力して「登録」を選びます。登録後に入力する場合は「認証」→「プラットフォームの追加」→「Web」を開きます。
4. 「認証」でWebの戻り先が保存されていることを確認します。「暗黙的な許可およびハイブリッド フロー」のアクセストークンとIDトークンの発行、「パブリック クライアント フローを許可する」は無効にします。 [アプリ登録とWebのリダイレクトURI](https://learn.microsoft.com/en-us/graph/auth-register-app-v2)

### Graphの委任アクセス許可を設定する

1. 「APIのアクセス許可」を開き、「Microsoft Graph → 委任されたアクセス許可 → `User.Read`」があることを確認します。なければ「アクセス許可の追加」で追加します。
2. 標準のGraphデータアクセス許可は委任 `User.Read` です。アプリケーションのアクセス許可と`Gateway.Invoke` は追加しません。
3. Microsoft Graphの「委任されたアクセス許可」で `openid`、`profile`、`email`、`offline_access` を確認し、不足していれば追加します。管理者が委任アクセス許可を照合して「管理者の同意を与えます」を選び、付与済みを確認します。 [MicrosoftのOIDCスコープ](https://learn.microsoft.com/en-us/entra/identity-platform/scopes-oidc)
4. 「概要」のDirectory (tenant) IDとApplication (client) IDを控え、Web戻り先と管理者同意の確認結果と一緒に構築担当へ渡します。Application (client) IDとObject IDは別の値です。

## 9-3. 構築担当がAPIMプロバイダーを準備する

### Graph用アプリのClient IDをparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開き、`credentialProviders.graphDelegated.clientId`に`egakumi-graph`の「概要」で控えたアプリケーション（クライアント）IDを記入します。初回は下の例のように、ファイルのルートに`credentialProviders`を追加します。すでにある場合は、同じ`credentialProviders`内に設定します。

```json
{
  "credentialProviders": {
    "graphDelegated": { "clientId": "<GRAPH_APP_CLIENT_ID>" }
  }
}
```

保存後にparamsを開き直し、Graph用のClient IDをEntra担当の返却値と照合します。API・Credential・Portal・Graph用アプリのClient IDが互いに異なることを確認し、Web戻り先とGraph委任の管理者同意の結果を記録します。

### プロバイダーを作成しフェデレーション情報を読み戻す

1. Azure CLIで配備対象のサブスクリプションと共通の `tenantId` を選びます。対象APIMのプロバイダーを作成でき、対応するEntraアプリ登録を読み取れるアカウントを使用します。
2. リポジトリのルートで、4アプリのClient IDを記入済みの保護paramsと、第05章の基盤の配備記録を使います。最初のコマンドで計画とプロバイダー数を確認し、続いて `--execute` でプロバイダーを準備します。

```sh
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE"
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE" --execute
```

プロバイダーにはAPIバージョン `2025-09-01-preview` を使います。`--execute` はGraph用アプリの設定を読み取り、APIMで不足しているプロバイダーを作成してから、全対象の発行者・サブジェクト・オーディエンスを読み戻します。 [APIMのフェデレーション仕様](https://learn.microsoft.com/en-us/azure/api-management/credentials-configure-common-providers#microsoft-entra-provider)

終了コード `0` と `status: providers-ready` を確認します。同じ環境の `.local/<environment>/state/credential-provider-federation.json` を開きます。フェデレーション資格情報の登録には、対象テナントとGraph用アプリのClient ID、プロバイダー名、APIMが返したIssuer・Subject・Audienceを使います。

## 9-4. Entra担当がフェデレーション資格情報を登録する

1. 対象テナントのGraph用アプリのClient IDを9-3の記録と照合します。
2. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で「その他の発行者」を選び、9-3で確認した発行者（Issuer）、サブジェクト（Subject）、オーディエンス（Audience）を入力します。
3. 資格情報に対応するプロバイダーが分かる名前を付けて追加します。APIMが返したサブジェクトの異なるプロバイダーには、それぞれ資格情報を登録します。同じClient IDに対し3値がすべて一致する行が複数ある場合は、資格情報を1件登録します。 [プールと資格情報の上限](../reference/identity/entra-apps.md#プールとフェデレーション資格情報の上限)
4. 保存後の資格情報を開き、9-3の記録と3値が一致することを確認して、資格情報の名前と照合結果を記録します。

## 9-5. 照合担当がEntraとAPIMの設定を確認する

Entraの4アプリとAPIMの対象プロバイダーを読み取れる担当者が、Azure CLIで保護paramsの `tenantId` と `subscriptionId` に対応するサブスクリプションを選びます。リポジトリのルートで次のコマンドを実行し、4アプリのフェデレーション資格情報を対象のAzure ID・APIMプロバイダーと照合します。クライアントシークレットと署名証明書が登録されていないことも確認します。

```sh
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE" --verify
```

終了コード `0`、`status: verified`、保護記録 `.local/<environment>/state/credential-provider-federation.json` の `entraFederationVerified: true` を確認し、Gatewayの構築担当へ引き継ぎます。

次：[10. Gatewayの個別配備](10-deploy-gateway.md)
