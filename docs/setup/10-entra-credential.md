# 10. egakumi-credentialを登録する

前：[09. egakumi-apiを登録](09-entra-api.md) · [README](../../README.md#新規クローンから構築する) · 次：[11. egakumi-portalを登録](11-entra-portal.md)

Gatewayの接続画面で利用者の本人確認に使うEntraのWebアプリ`egakumi-credential`を登録します。

## 構築｜登録に使う値を確認する

| 入力 | 確認元 |
| --- | --- |
| 登録先テナントとサブスクリプション | `.local/<environment>/params.local.json` の `tenantId` と `subscriptionId` |
| 本人確認のWeb戻り先 | [第06章の構築結果](06-verify-infra.md#verify-infra)と保護paramsの `gateway.publicHostName` を照合する。`https://<GATEWAY_HOST>/auth/connections/browser/identity-callback` の `<GATEWAY_HOST>` にそのホスト名を入れる |
| 本人確認専用ユーザー割り当てマネージドID（UAMI） | [第06章の手順](06-verify-infra.md#verify-infra)で照合した最新の `.local/<environment>/state/latest.json` にある `outputs.gatewayFoundation.credentialOidcIdentity` |

Azureポータルで対象サブスクリプションのUAMIを開き、テナントと基盤出力の `id`（Resource ID）、`clientId`、`principalId` を照合します。担当が分かれる場合は、確認した入力と結果を同じ環境の保護領域で引き継ぎます。

## Entra｜本人確認アプリを登録・設定する

### 1. Webアプリを登録する

1. Azureポータルで登録先テナントを選び、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。
2. 名前に `egakumi-credential` を入力し、サポートされるアカウントの種類で「この組織ディレクトリ内のアカウントのみ（シングルテナント）」を選びます。
3. リダイレクトURIで「Web」を選び、前節で確認したWeb戻り先を入力します。Microsoftプラットフォームポリシーへの同意が表示されたら、内容を確認し、同意できる場合に「登録」を選びます。

   [![egakumi-credentialの名前、シングルテナント、Web戻り先を指定する登録フォーム](../images/10-entra-credential/01-register-form.png)](../images/10-entra-credential/01-register-form.png)

4. 「概要」でディレクトリ（テナント）ID、アプリケーション（クライアント）ID、オブジェクトIDを `.local/<environment>/` に控えます。テナントを保護paramsの `tenantId` と照合し、Client IDが第09章のAPI用Client IDと異なることを確認します。作業を再開するときは、控えたClient IDとObject IDで今回の登録を特定します。

   [![本人確認アプリの概要と3種のIDを控える位置](../images/10-entra-credential/02-overview.png)](../images/10-entra-credential/02-overview.png)

5. 「認証」でGatewayのWeb戻り先が保存されていることを確認します。未設定の場合は「リダイレクト URI の構成」→「リダイレクト URI の追加」→「Web」で追加します。「設定」で「暗黙的な許可およびハイブリッド フロー」のアクセストークン、IDトークン、「パブリック クライアント フローを許可する」をすべて無効にします。 [MicrosoftのリダイレクトURIの追加手順](https://learn.microsoft.com/entra/identity-platform/how-to-add-redirect-uri)

   [![認証に保存された本人確認用Web戻り先の全体](../images/10-entra-credential/03-web-redirect.png)](../images/10-entra-credential/03-web-redirect.png)

   [![暗黙的なフローとパブリッククライアントフローが無効な設定画面](../images/10-entra-credential/04-auth-settings.png)](../images/10-entra-credential/04-auth-settings.png)

### 2. 本人確認のアクセス許可と同意を設定する

1. 「APIのアクセス許可」に既定のMicrosoft Graph `User.Read` が表示されていれば、該当行のメニューから削除します。このアプリに必要なのは、BrokerがAuthorization CodeとPKCEで要求する本人確認用の `openid` と `profile` です。
2. 「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で `openid` と `profile` を選び、「アクセス許可の追加」を実行します。 [MicrosoftのOIDC設定手順](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/add-application-portal-setup-oidc-sso#step-4-configure-api-permissions)

   [![本人確認に使う委任openidとprofileを選択した画面](../images/10-entra-credential/05-delegated-scopes.png)](../images/10-entra-credential/05-delegated-scopes.png)

3. 一覧でMicrosoft Graphの委任許可が `openid` と `profile` の2件であることを確認します。管理者は「管理者の同意を与えます」を選び、対象アプリと権限を確認して同意します。一覧で2件とも付与済みであることを確認します。

   [![本人確認アプリへの管理者同意を確定する前の確認画面](../images/10-entra-credential/06-admin-consent-confirm.png)](../images/10-entra-credential/06-admin-consent-confirm.png)

   [![openidとprofileに対する管理者同意の付与済み表示](../images/10-entra-credential/07-admin-consent-granted.png)](../images/10-entra-credential/07-admin-consent-granted.png)

4. エンタープライズアプリケーションで割り当て必須の場合は、対象利用者を割り当てます。

### 3. フェデレーション資格情報を登録する

1. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で、シナリオに「マネージド ID」を選択します。

   画面はマネージドIDを選ぶ前の入力例です。対象環境では次の手順で本人確認専用UAMIを選びます。

   [![マネージドIDの選択欄と本人確認用の資格情報名を示す未保存の入力例](../images/10-entra-credential/08-uami-federation-form.png)](../images/10-entra-credential/08-uami-federation-form.png)

2. 「マネージド ID を選択」で対象のサブスクリプションを開き、事前に照合した本人確認専用UAMIを選びます。資格情報名に `credential-oidc` など、用途が分かる名前を入力して「追加」を選びます。
3. 保存後に資格情報を開き、発行者が `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトが `credentialOidcIdentity.principalId`、オーディエンスが `api://AzureADTokenExchange` であることを照合します。`<TENANT_ID>` は保護paramsの `tenantId` です。再開時にこの3項目が一致する資格情報があれば、その設定を使います。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)

### 登録結果を確認する

本人確認のWeb戻り先、フローの設定、委任 `openid`・`profile` の管理者同意、フェデレーション資格情報を保存後の画面で確認します。認証資格情報はフェデレーションを使い、「クライアント シークレット」と「証明書」の一覧が空であることも確認します。

## 構築｜本人確認アプリのClient IDをparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開き、第09章で追加した`gateway.authentication`に`credentialLogin.identity.clientId`を追加します。`clientId`には`egakumi-credential`の「概要」で控えたアプリケーション（クライアント）IDを記入します。`gateway.publicHostName`と`gateway.authentication.entra.audience`には設定済みの値を使います。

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

保存後にparamsを開き直し、`tenantId` と `gateway.authentication.credentialLogin.identity.clientId` が本人確認アプリの「概要」と一致することを確認します。Entraの設定を確認した結果は `.local/<environment>/evidence/10/` に保存し、第11章へ進みます。

次：[11. egakumi-portalを登録](11-entra-portal.md)
