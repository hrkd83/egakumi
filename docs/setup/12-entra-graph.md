# 12. Graph用アプリとAPIMの本人接続を準備する

前：[11. egakumi-portalの登録](11-entra-portal.md) · [README](../../README.md#新規クローンから構築する) · 次：[13. 管理VMでアプリ配備を準備](13-prepare-management-vm.md)

`egakumi-graph` は、購読キーで呼ばれたGraph APIが利用するAPIM Credential ManagerのOAuthクライアントです。利用者が自分のMicrosoft Graph接続を作成するときに使います。GatewayのAPI認可は[egakumi-api](09-entra-api.md)、接続を始める利用者の本人確認は[egakumi-credential](10-entra-credential.md)が担当します。

必要な権限があれば、一人で12-1から12-5まで順に進められます。Azureポータルでは対象テナントのアプリ登録を管理できるアカウントを使い、管理者同意は同意権限を持つアカウントで行います。Azure CLIでは対象APIMを読み取り、プロバイダーを作成し、対象のEntraアプリ登録と資格情報を読み取れるアカウントを使います。値や確認結果を記録するときは、同じ環境の保護領域を使います。 [管理者同意に必要な権限](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/grant-admin-consent#prerequisites)

| 工程 | 操作先 | 次の工程で使うもの |
| --- | --- | --- |
| 12-1. コールバックの準備 | 構築端末・Bicep CLI | 対象テナント、APIM Credential ManagerのWebリダイレクトURI |
| 12-2. アプリ登録と同意 | Entra | Graph用のApplication (client) ID、管理者同意の確認結果 |
| 12-3. paramsの入力とプロバイダーの準備 | 構築端末・APIM | プロバイダーごとのIssuer・Subject・Audience |
| 12-4. フェデレーション資格情報の登録 | Entra | 保存した資格情報の組み合わせ |
| 12-5. 設定の一括照合 | 構築端末・APIM・Entra | Gateway配備前に確認する照合結果 |

## 12-1. 構築担当が登録に使う値を確認する

初回構築では[第08章の手動待機と試験専用資源の回収](08-notification-delivery.md#notification-standby)、[第09章](09-entra-api.md)から[第11章](11-entra-portal.md)までのアプリ登録を終えます。第01章で設定した `DEPLOY_PARAMS_FILE` が構築対象の `.local/<environment>/params.local.json` を指すことを確認します。リポジトリのルートで次を実行します。コマンドはローカルのBicep CLIで名前とURIを求めます。

```sh
python3 -I -B scripts/setup/prepare_registration.py --config "$DEPLOY_PARAMS_FILE"
```

WindowsのPowerShellの場合

```powershell
python -I -B scripts/setup/prepare_registration.py --config $env:DEPLOY_PARAMS_FILE
```

出力の `apimName` が[第06章の手順](06-verify-infra.md#verify-infra)で照合した最新の `.local/<environment>/state/latest.json` にある `serviceResourceIds.apim` の末尾と一致することを確認します。出力の `credentialManagerRedirectUri` が登録値です。形式は `https://authorization-manager.consent.azure-apim.net/redirect/apim/<APIM_NAME>` です。環境固有の出力を保存する場合は、同じ環境の `.local/<environment>/evidence/12/` を使います。 [MicrosoftのCredential Manager構成](https://learn.microsoft.com/en-us/azure/api-management/credentials-how-to-azure-ad)

## 12-2. Entra担当がGraph用アプリを登録する

1. Azureポータルで第05章の基盤と第09〜11章のアプリ登録に使ったテナントを選択します。テナントIDがparamsの `tenantId` と一致することを確認し、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を選びます。
2. 名前に `egakumi-graph` を入力し、サポートされるアカウントの種類で「この組織ディレクトリ内のアカウントのみ（シングルテナント）」を選びます。
3. リダイレクトURIに「Web」を選び、12-1の `credentialManagerRedirectUri` を入力します。Microsoftプラットフォームポリシーへの同意が表示されたら、内容を確認し、同意できる場合に「登録」を選びます。登録後に入力する場合は「認証」→「リダイレクト URI の構成」→「リダイレクト URI の追加」→「Web」を開きます。

   画面では架空のAPIM名を使っています。対象環境では12-1で確認したURIを入力します。

   [![egakumi-graphの名前、シングルテナント、APIM用のWeb戻り先を指定するフォーム](../images/12-entra-graph/01-register-form.png)](../images/12-entra-graph/01-register-form.png)

4. 「認証」でWebの戻り先が保存されていることを確認します。「暗黙的な許可およびハイブリッド フロー」のアクセストークンとIDトークンの発行、「パブリック クライアント フローを許可する」は無効にします。 [アプリ登録とWebのリダイレクトURI](https://learn.microsoft.com/en-us/graph/auth-register-app-v2)

   [![Web戻り先に保存されたCredential Managerのコールバック例](../images/12-entra-graph/03-web-redirect.png)](../images/12-entra-graph/03-web-redirect.png)

   [![Graphアプリの暗黙的なフローとパブリッククライアントフローが無効な状態](../images/12-entra-graph/04-auth-settings.png)](../images/12-entra-graph/04-auth-settings.png)

### Graphの委任アクセス許可を設定する

1. 「APIのアクセス許可」を開き、Microsoft Graphの委任 `User.Read` があることを確認します。不足している場合は「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で選んで追加します。
2. 同じ画面で `openid`、`profile`、`email`、`offline_access` を確認し、不足しているものを委任アクセス許可として追加します。 [MicrosoftのOIDCスコープ](https://learn.microsoft.com/en-us/entra/identity-platform/scopes-oidc)

   [![User.Readに加えて設定するMicrosoft GraphのOIDC委任アクセス許可4件](../images/12-entra-graph/05-graph-delegated-scopes.png)](../images/12-entra-graph/05-graph-delegated-scopes.png)

3. 対象のアプリとテナントを照合し、一覧に上記のMicrosoft Graphの委任アクセス許可だけが5件あることを確認します。同意権限を持つアカウントで「管理者の同意を与えます」を選び、確認画面で同意します。一覧の状態が対象テナントで「付与されました」になったことを確認します。

   [![Graph用アプリの管理者同意を確定する前の確認画面](../images/12-entra-graph/06-admin-consent-confirm.png)](../images/12-entra-graph/06-admin-consent-confirm.png)

   [![Microsoft Graphの委任5件の管理者同意が付与済みの一覧](../images/12-entra-graph/07-admin-consent-granted.png)](../images/12-entra-graph/07-admin-consent-granted.png)

4. 「概要」でDirectory (tenant) ID、Application (client) ID、Object IDを控えます。WebリダイレクトURIと管理者同意の結果とともに保護領域へ記録し、次の工程ではApplication (client) IDを使います。

   [![Graph用アプリの概要で3種のIDを確認する位置](../images/12-entra-graph/02-overview.png)](../images/12-entra-graph/02-overview.png)

## 12-3. 構築担当がAPIMプロバイダーを準備する

### Graph用アプリのClient IDをparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開き、`credentialProviders.graphDelegated.clientId`に`egakumi-graph`の「概要」で控えたアプリケーション（クライアント）IDを記入します。初回は下の例のように、ファイルのルートに`credentialProviders`を追加します。すでにある場合は、同じ`credentialProviders`内に設定します。

```json
{
  "credentialProviders": {
    "graphDelegated": { "clientId": "<GRAPH_APP_CLIENT_ID>" }
  }
}
```

保存後にparamsを開き直し、Graph用のClient IDを12-2の記録と照合します。API・Credential・Portal・Graph用アプリのClient IDが互いに異なることを確認します。

### プロバイダーを作成しフェデレーション情報を読み戻す

1. [第05章のAzure CLIの手順](05-build-infra.md#5-2-azure-cliとazdの両方へログインする)に従って、対象APIMの読み取りとプロバイダーの作成が可能なアカウントでサインインします。`az account show` の結果がparamsの `tenantId` と `subscriptionId` に一致することを確認します。
2. リポジトリのルートで、4アプリのClient IDを記入済みの保護paramsと最新の `state/latest.json` を使います。最初のコマンドはローカルで入力と配備記録を照合し、`status: planned` とプロバイダー数の `providers` を出力します。標準のGraphは12プロバイダーです。計画を確認してから `--execute` を実行します。

```sh
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE"
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE" --execute
```

WindowsのPowerShellの場合

```powershell
python -B scripts/deployment/prepare_gateway_federation.py --config $env:DEPLOY_PARAMS_FILE
python -B scripts/deployment/prepare_gateway_federation.py --config $env:DEPLOY_PARAMS_FILE --execute
```

`--execute` は対象のEntraアプリの登録を読み取り、APIMで不足しているプロバイダーを作成します。既存のプロバイダーは設定を照合して使います。CLIはAPIバージョン `2025-09-01-preview` で全対象の発行者・サブジェクト・オーディエンスを読み戻します。 [APIMのフェデレーション仕様](https://learn.microsoft.com/en-us/azure/api-management/credentials-configure-common-providers#microsoft-entra-provider)

終了コード `0` と `status: providers-ready` を確認し、同じ環境の `.local/<environment>/state/credential-provider-federation.json` を開きます。`tenantId` と `apimId` が今回の対象と一致することを確認します。`providers` の各行にある `providerName`、`clientId`、`issuer`、`subject`、`audience` を次の工程で使います。この時点の `entraFederationVerified` は `false` です。

## 12-4. Entra担当がフェデレーション資格情報を登録する

1. Azureポータルで対象テナントの `egakumi-graph` を開き、アプリのClient IDを12-3の記録と照合します。
2. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で「その他の発行者」を選びます。Graph用アプリのClient IDに対応する行から、`issuer` を「発行者」に転記します。「種類」で「明示的なサブジェクト識別子」を選び、`subject` を「値」に入力します。「対象ユーザー（Audience）」は `audience` と照合します。 [Microsoftの入力手順](https://learn.microsoft.com/en-us/azure/api-management/credentials-how-to-azure-ad)

   画面は架空値を入力した未保存の例です。対象環境では12-3でAPIMから読み戻した値を使います。

   [![その他の発行者、明示的なサブジェクト識別子、対象ユーザーを確認する架空の入力例](../images/12-entra-graph/08-federation-form-example.png)](../images/12-entra-graph/08-federation-form-example.png)

3. 名前には対応するプロバイダーが分かる名前（例 `graph-delegated-a`）を入力し、「追加」を選びます。APIMが異なるサブジェクトを返したプロバイダーには、それぞれ資格情報を登録します。同じClient IDに対し3値がすべて一致する行が複数ある場合は、資格情報を1件登録します。 [プールと資格情報の上限](../reference/identity/entra-apps.md#プールとフェデレーション資格情報の上限)
4. 保存後の資格情報を開き、12-3の記録と3値が一致することを確認して、資格情報の名前と照合結果を記録します。

## 12-5. 照合担当がEntraとAPIMの設定を確認する

Entraの4アプリと資格情報、およびAPIMの対象プロバイダーを読み取れるアカウントで、12-3と同じテナントとサブスクリプションを選びます。リポジトリのルートで次のコマンドを実行します。

```sh
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE" --verify
```

WindowsのPowerShellの場合

```powershell
python -B scripts/deployment/prepare_gateway_federation.py --config $env:DEPLOY_PARAMS_FILE --verify
```

`--verify` はAPI・Credential・Portal用アプリの資格情報を最新の基盤配備記録のUAMI出力と照合し、Graph用アプリの資格情報をAPIMのプロバイダー出力と照合します。各アプリが対象テナントのシングルテナントアプリであること、クライアントシークレットと証明書が登録されていないこと、資格情報の不足・余分な登録・重複がないことも確認します。

今回の実行の終了コード `0` と `status: verified` を確認してから、`.local/<environment>/state/credential-provider-federation.json` の `entraFederationVerified: true` を確認します。管理VMの準備と[Foundryモデルの個別配備](14-deploy-foundry.md)は、12-5の完了前から進められます。第15章のGateway配備は、12-5の照合、第13章の配備準備、第14章のFoundry配備記録が揃ってから行います。

次：[13. 管理VMでアプリ配備を準備](13-prepare-management-vm.md)
