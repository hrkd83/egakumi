# 07. egakumi-credentialを登録する

前：[06. egakumi-apiを登録](06-entra-api.md) · [README](../../README.md#新規クローンから構築する) · 次：[08. egakumi-portalを登録](08-entra-portal.md)

Gatewayの接続画面で利用者の本人確認に使うEntraのWebアプリ`egakumi-credential`を登録します。

## 構築担当が登録前に確認する

| 入力 | 確認元 |
| --- | --- |
| 登録先テナント | 保護paramsの`tenantId` |
| 本人確認のWeb戻り先 | 第05章の基盤出力と保護paramsのGateway公開名を照合し、`https://<GATEWAY_HOST>/auth/connections/browser/identity-callback` を使う |
| 本人確認専用ユーザー割り当てマネージドID（UAMI） | 第05章の `.local/<environment>/state/latest.json` にある `outputs.gatewayFoundation.credentialOidcIdentity` |

AzureポータルでUAMIを開き、テナントとResource ID、Client ID、Principal IDを照合します。Entraアプリの登録を別担当に依頼する場合は、表の入力を保護された方法で共有します。

## Entraで本人確認アプリを登録・設定する

### AzureポータルでWebアプリを作成する

1. Azureポータルで登録先テナントを選び、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。
2. 名前に `egakumi-credential` を入力し、サポートされるアカウントの種類で「この組織ディレクトリ内のアカウントのみ（シングルテナント）」を選びます。
3. リダイレクトURIに「Web」を選び、前節で確認したWeb戻り先を入力して「登録」を選びます。登録後に入力する場合は「認証」→「プラットフォームの追加」→「Web」を開きます。
4. 「認証」でGatewayのWeb戻り先が保存されていることを確認します。「暗黙的な許可およびハイブリッド フロー」のアクセストークンとIDトークンの発行、「パブリック クライアント フローを許可する」は無効にします。 [アプリ登録とWebのリダイレクトURI](https://learn.microsoft.com/en-us/graph/auth-register-app-v2)
5. 「概要」で認証用テナントIDとアプリケーション（クライアント）IDを控え、第06章のAPI用Client IDと異なることを確認します。

### 本人確認のアクセス許可を確認する

1. 「APIのアクセス許可」に既定のMicrosoft Graph `User.Read` が追加されていれば削除します。Graphのデータアクセス許可と、Gateway・Portal用のAPI権限は付与しません。
2. BrokerはAuthorization CodeとPKCEで `openid profile` を要求します。「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で `openid` と `profile` を追加し、管理者が対象を確認して「管理者の同意を与えます」を選びます。 [MicrosoftのOIDC設定手順](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/add-application-portal-setup-oidc-sso#step-4-configure-api-permissions)
3. エンタープライズアプリケーションで割り当て必須の運用をしている場合は、対象利用者を割り当てます。

### フェデレーション資格情報を登録する

1. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で「マネージド ID」を選びます。事前に照合したUAMIのサブスクリプションと本人確認専用UAMIを選び、用途の分かる資格情報名を入力して「追加」を選びます。
2. 追加後に発行者 `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトのUAMI Principal ID、オーディエンス `api://AzureADTokenExchange` を照合します。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)

### 登録結果を確認する

「概要」のDirectory tenant IDとApplication client ID、本人確認のWeb戻り先、フローの設定、委任 `openid`・`profile` の管理者同意、フェデレーション資格情報を確認します。担当が分かれる場合は、両方のIDと確認結果を構築担当へ保護された方法で引き継ぎます。

## 構築担当が本人確認アプリのClient IDをparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開き、第06章で追加した`gateway.authentication`に`credentialLogin.identity.clientId`を追加します。`clientId`には`egakumi-credential`の「概要」で控えたアプリケーション（クライアント）IDを記入します。`gateway.publicHostName`と`gateway.authentication.entra.audience`には設定済みの値を使います。

```json
{
  "gateway": {
    "publicHostName": "gateway.example.com",
    "authentication": {
      "entra": { "audience": "<API_APP_CLIENT_ID>" },
      "credentialLogin": {
        "identity": { "clientId": "<CREDENTIAL_APP_CLIENT_ID>" }
      }
    }
  }
}
```

保存後にparamsの`clientId`を「概要」と照合し、Web戻り先、事前管理者同意、フェデレーション資格情報の確認結果を記録します。

次：[08. egakumi-portalを登録](08-entra-portal.md)
