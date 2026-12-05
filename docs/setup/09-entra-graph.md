# 09. egakumi-graphを登録する

前：[08. egakumi-portalの登録](08-entra-portal.md) · [README](../../README.md#新規クローンから構築する) · 次：[10. APIMのプロバイダー準備](10-apim-providers.md)

`egakumi-graph` は、購読キーで呼ばれたGraph APIが利用するAPIM Credential ManagerのOAuthクライアントです。利用者が自分のMicrosoft Graph接続を作成するときに使います。GatewayのAPI認可は[egakumi-api](06-entra-api.md)、接続を始める利用者の本人確認は[egakumi-credential](07-entra-credential.md)が担当します。

## CMのWeb戻り先を確認する

[第05章](05-build-infra.md)の配備記録と保護paramsを確認してから、リポジトリのルートで次を実行します。コマンドはローカルのBicep CLIで名前とURIを求めます。出力されたAPIM名を今回の配備記録と照合します。

```sh
python3 -I -B scripts/setup/prepare_registration.py --config "$DEPLOY_PARAMS_FILE"
```

出力の `credentialManagerRedirectUri` が登録値です。形式は `https://authorization-manager.consent.azure-apim.net/redirect/apim/<APIM_NAME>` です。環境固有の出力を保存する場合は、同じ環境の `.local/<environment>/evidence/` を使います。 [MicrosoftのCredential Manager構成](https://learn.microsoft.com/en-us/azure/api-management/credentials-how-to-azure-ad)

## AzureポータルでWebアプリを作成する

1. Azureポータルで `egakumi-api` と同じ認証用Entraテナントに切り替え、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。
2. 名前に `egakumi-graph` を入力し、サポートされるアカウントの種類で「この組織ディレクトリ内のアカウントのみ（シングルテナント）」を選びます。
3. リダイレクトURIに「Web」を選び、`credentialManagerRedirectUri` の値を貼り付けて「登録」を選びます。登録後に入力する場合は「認証」→「プラットフォームの追加」→「Web」を開きます。
4. 「認証」でWebの戻り先が保存されていることを確認します。「暗黙的な許可およびハイブリッド フロー」のアクセストークンとIDトークンの発行、「パブリック クライアント フローを許可する」は無効にします。「概要」で認証用テナントIDとアプリケーション（クライアント）IDを控えます。 [アプリ登録とWebのリダイレクトURI](https://learn.microsoft.com/en-us/graph/auth-register-app-v2)

## Graphの委任アクセス許可を設定する

1. 「APIのアクセス許可」を開き、「Microsoft Graph → 委任されたアクセス許可 → `User.Read`」があることを確認します。なければ「アクセス許可の追加」で追加します。
2. 標準のGraphデータアクセス許可は委任 `User.Read` です。アプリケーションのアクセス許可と`Gateway.Invoke` は追加しません。
3. Microsoft Graphの「委任されたアクセス許可」で `openid`、`profile`、`email`、`offline_access` を確認します。管理者が委任アクセス許可を照合して「管理者の同意を与えます」を選び、付与済みを確認します。 [MicrosoftのOIDCスコープ](https://learn.microsoft.com/en-us/entra/identity-platform/scopes-oidc)

## Graph用アプリのClient IDをparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開き、`credentialProviders.graphDelegated.clientId`に`egakumi-graph`の「概要」で控えたアプリケーション（クライアント）IDを記入します。初回は下の例のように、ファイルのルートに`credentialProviders`を追加します。すでにある場合は、同じ`credentialProviders`内に設定します。

```json
{
  "credentialProviders": {
    "graphDelegated": { "clientId": "<GRAPH_APP_CLIENT_ID>" }
  }
}
```

保存後にparamsを開き直し、Graph用のClient IDを「概要」と照合します。API・Credential・Portal・Graph用アプリのClient IDが互いに異なることを確認し、Web戻り先とGraph委任の管理者同意の結果を記録します。

次：[10. APIMのプロバイダー準備](10-apim-providers.md)
