# 09. egakumi-credentialを登録する

前：[08. egakumi-apiを登録](08-entra-api.md) · [README](../../README.md#新規クローンから構築する) · 次：[10. egakumi-portalを登録](10-entra-portal.md)

`egakumi-credential` は、Gatewayの接続画面から操作する利用者が誰かをEntraで確認するためのWebアプリです。本人確認の後、Graph接続の作成には別の[egakumi-graph](11-entra-graph.md)を使います。

## 本人確認のWeb戻り先を確認する

第05章の基盤出力と保護paramsのGateway公開名を照合し、`https://<GATEWAY_HOST>/auth/connections/browser/identity-callback` をWeb戻り先にします。

## AzureポータルでWebアプリを作成する

1. Azureポータルで保護paramsの `tenantId` と一致するテナントを選び、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。
2. 名前に `egakumi-credential` を入力し、サポートされるアカウントの種類で「この組織ディレクトリ内のアカウントのみ（シングルテナント）」を選びます。
3. リダイレクトURIに「Web」を選び、前節で確認したWeb戻り先を入力して「登録」を選びます。登録後に入力する場合は「認証」→「プラットフォームの追加」→「Web」を開きます。
4. 「認証」でGatewayのWeb戻り先が保存されていることを確認します。「暗黙的な許可およびハイブリッド フロー」のアクセストークンとIDトークンの発行、「パブリック クライアント フローを許可する」は無効にします。 [アプリ登録とWebのリダイレクトURI](https://learn.microsoft.com/en-us/graph/auth-register-app-v2)
5. 「概要」で認証用テナントIDとアプリケーション（クライアント）IDを控え、第08章のAPI用Client IDと異なることを確認します。

## 本人確認のアクセス許可を確認する

1. 「APIのアクセス許可」に既定のMicrosoft Graph `User.Read` が追加されていれば削除します。Graphのデータアクセス許可と、Gateway・Portal用のAPI権限は付与しません。
2. BrokerはAuthorization CodeとPKCEで `openid profile` を要求します。「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で `openid` と `profile` を追加し、管理者が対象を確認して「管理者の同意を与えます」を選びます。 [MicrosoftのOIDC設定手順](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/add-application-portal-setup-oidc-sso#step-4-configure-api-permissions)
3. エンタープライズアプリケーションで割り当て必須の運用をしている場合は、対象利用者を割り当てます。

## フェデレーション資格情報を登録する

1. `.local/<environment>/state/latest.json` の `outputs.gatewayFoundation.credentialOidcIdentity` を開き、専用マネージドIDのResource ID、Client ID、Principal IDをAzureポータルの値と照合します。
2. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で「マネージド ID」を選び、照合したIDを選択します。発行者 `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトのPrincipal ID、オーディエンス `api://AzureADTokenExchange` を確認します。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)
3. 同じ環境の保護paramsへ、アプリ登録のClient IDを追加します。

| paramsの項目 | 設定する値 |
| --- | --- |
| `tenantId` | Azure基盤と4アプリで共通のテナントID |
| `gateway.authentication.credentialLogin.identity.clientId` | `egakumi-credential` のアプリケーション（クライアント）ID |

Web戻り先、事前管理者同意、フェデレーション資格情報を照合します。本人確認からGraph接続までの動作は[Gateway配備後](14-deploy-gateway.md#5-本人接続を試験する)に確認します。

次：[10. egakumi-portalを登録](10-entra-portal.md)
