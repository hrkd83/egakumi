# 09. egakumi-apiを登録し、Gateway.Invokeを公開する

前：[08. 通知の配備と試験メールの受信確認](08-notification-delivery.md) · [README](../../README.md#新規クローンから構築する) · 次：[10. egakumi-credentialを登録](10-entra-credential.md)

APIMで公開するAPIをEntra ID上で表すリソースアプリ`egakumi-api`を登録します。`Gateway.Invoke`とGraphの委任アクセス許可を設定し、[基盤構築](05-build-infra.md)で作成したGraph OBO用マネージドIDをフェデレーション資格情報に登録します。

第09〜12章では、Azureリソースとローカルのparamsを扱う工程を「構築」、Entraのアプリ登録・権限・同意を扱う工程を「Entra」として示します。両方の操作に必要な権限があれば、同じ担当者が記載順に進められます。管理者同意には、対象テナントで同意できるEntraロールが必要です。 [Microsoftの管理者同意の手順](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/grant-admin-consent)

## 構築｜登録に使う値を確認する

初回構築では、[第08章の手動待機と試験専用資源の回収](08-notification-delivery.md#notification-standby)を終えてから進みます。第09〜12章で参照する基盤の配備記録は、[第05章](05-build-infra.md)で作成・更新した `state/latest.json` です。[第06章](06-verify-infra.md#verify-infra)の手順で対象環境と各IDを照合します。

| 入力 | 確認元 |
| --- | --- |
| 登録先テナントとサブスクリプション | `.local/<environment>/params.local.json` の `tenantId` と `subscriptionId` |
| GatewayのGraph OBO専用ユーザー割り当てマネージドID（UAMI） | [第06章の構築結果](06-verify-infra.md#verify-infra)の `.local/<environment>/state/latest.json` にある `outputs.gatewayFoundation.graphOboIdentity` |

Azureポータルで対象サブスクリプションのUAMIを開き、テナントと基盤出力の `id`（Resource ID）、`clientId`、`principalId` を照合します。担当が分かれる場合は、確認した入力と結果を同じ環境の保護領域で引き継ぎます。

## Entra｜APIアプリを登録・設定する

### 1. 認証テナントでAPIアプリを登録する

APIアプリの登録手順は全プロファイルで共通です。Entraのアプリ登録を担当できるアカウントで、Azureポータルの現在のディレクトリが登録先テナントと一致することを確認します。「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開き、次を入力します。

| 入力欄 | 設定 |
| --- | --- |
| 名前 | `egakumi-api` |
| サポートされているアカウントの種類 | 「シングル テナントのみ」を選び、選択肢に表示されるディレクトリが認証先と一致することを確認する |
| リダイレクトURI | 未設定。プラットフォームも追加しない |
| Service management reference (optional) | 表示される場合は未設定 |

[![APIアプリの名前・単一テナント・リダイレクト未設定を確認する登録画面](../images/09-entra-api/01-register-form.png)](../images/09-entra-api/01-register-form.png)

ポータルに続行によるMicrosoftプラットフォームポリシーへの同意が表示されたら、内容を確認し、同意できる場合に「登録」を実行します。

登録後の「概要」で、次の値を保護した設定表へ控えます。実値はチェックアウト直下の`.local/<environment>/`で管理し、公開文書・Gitへ転記しません。

| 画面の項目 | 用途 |
| --- | --- |
| アプリケーション（クライアント）ID | `<API_APP_CLIENT_ID>`。Application ID URIと、この章でparamsに記入する`audience`に使う |
| ディレクトリ（テナント）ID | `<AUTH_TENANT_ID>`。APIアプリを登録した認証テナント |
| オブジェクトID | アプリ登録自体の管理用ID。Client IDとは別に扱う |

[![登録後のAPIアプリの概要でClient ID、Object ID、認証テナントを確認する画面](../images/09-entra-api/02-overview.png)](../images/09-entra-api/02-overview.png)

作業を再開するときは、アプリの表示名で検索した後、「概要」で今回のClient IDとObject IDを照合してから設定を変更します。同名の登録がある場合も、この2つのIDで対象を特定します。

### 2. Application ID URIを設定する

「APIの公開」で「Add the App ID URI」から編集画面を開きます。URIがすでに表示されている場合は、横の編集リンクを開きます。

| 項目 | 設定 |
| --- | --- |
| Application ID URI | `api://<API_APP_CLIENT_ID>` |

`<API_APP_CLIENT_ID>`には、このAPIアプリのアプリケーション（クライアント）IDを使います。保存後にURIを再表示して確認します。

[![APIアプリのClient IDを使ったApplication ID URIを設定する画面](../images/09-entra-api/03-api-uri.png)](../images/09-entra-api/03-api-uri.png)

### 3. Gateway.Invokeを公開する

「APIの公開」で「スコープの追加」（ポータルによっては「Scope の追加」）を開き、次を設定します。

| 入力欄 | 設定 |
| --- | --- |
| スコープ名 | `Gateway.Invoke` |
| 同意できるユーザー | 管理者のみ（Admins only）。manifestでは`type: "Admin"` |
| 管理者の同意の表示名 | `Invoke egakumi APIs` |
| 管理者の同意の説明 | `Allows the signed-in user to invoke egakumi APIs through APIM.` |
| 状態 | 有効（Enabled） |

画面は、登録後に `Gateway.Invoke` を開き直して入力内容を確認した例です。

[![保存済みのGateway.Invokeで管理者のみ、表示名、説明、有効状態を確認する画面](../images/09-entra-api/04-scope-form.png)](../images/09-entra-api/04-scope-form.png)

「スコープの追加」を実行し、「APIの公開」で次を確認します。

| 確認項目 | 期待する値 |
| --- | --- |
| 完全なスコープ名 | `api://<API_APP_CLIENT_ID>/Gateway.Invoke` |
| 同意の種類 | Admin |
| 状態 | Enabled |

[![APIの公開で追加したGateway.Invokeを確認する画面](../images/09-entra-api/05-expose-api.png)](../images/09-entra-api/05-expose-api.png)

一覧でURIが省略表示される場合は、スコープ名をコピーして全体を確認します。

**「管理者のみ」は、このスコープに同意できる人を定める設定です。**

### 4. v2アクセストークンを要求する

1. 「マニフェスト」で「Microsoft Graph アプリ マニフェスト」を開きます。
2. エディター内をクリックし、`Ctrl+F` で `requestedAccessTokenVersion` を検索します。`api` 内の該当行に移動したら検索欄を閉じます。現在値が `2` 以外の場合は、値（新規登録時は `null`）だけを選択して整数の `2` を入力します。
3. `"requestedAccessTokenVersion": 2` と表示されていることを確認します。値を変更した場合は保存します。マニフェストを開き直して値が `2` と表示されることを確認し、「APIの公開」で `Gateway.Invoke` が有効であることを確認します。

[![Microsoft Graph形式のマニフェストでrequestedAccessTokenVersionの値が2であることを確認する画面](../images/09-entra-api/06-manifest-v2.png)](../images/09-entra-api/06-manifest-v2.png)

v2のAPI向けアクセストークンでは、`aud`にこのAPIアプリのClient IDのGUIDが入ります。`api://.../Gateway.Invoke`は要求するスコープの形式です。

### 5. Graphの委任許可を設定する

1. 認証テナントの `egakumi-api` で「APIのアクセス許可」を開き、Microsoft Graph の `User.Read` が「委任」として登録されているか確認します。
2. 未登録の場合は「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で `User.Read` を選び、「アクセス許可の追加」を実行します。
3. 一覧に指定するアクセス許可が Microsoft Graph の委任 `User.Read` 1件であることを確認します。既定で表示されている場合は同意の確認に進みます。

[![管理者同意済みの例で、Microsoft GraphのUser.Readの種類が委任であることを確認する画面](../images/09-entra-api/07-graph-user-read-before.png)](../images/09-entra-api/07-graph-user-read-before.png)

4. 状態が未付与の場合は、管理者が「管理者の同意を与えます」を選びます。確認画面で対象アプリと付与する権限を確認してから同意します。

[![Microsoft Graphの委任User.Readへの管理者同意を確定する前の確認ダイアログ](../images/09-entra-api/08-graph-admin-consent-confirm.png)](../images/09-entra-api/08-graph-admin-consent-confirm.png)

5. `User.Read` の状態がテナントへの付与済みになっていることを確認し、結果を記録します。 [Microsoft EntraのOBOと同意](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow)

[![委任User.Readの状態にテナントへの付与済みと表示される画面](../images/09-entra-api/09-graph-user-read-granted.png)](../images/09-entra-api/09-graph-user-read-granted.png)

### 6. APIのOBO用フェデレーション資格情報を登録する

1. 同じアプリの「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で、シナリオに「マネージド ID」を選択します。

   画面はマネージドIDを選ぶ前の入力例です。対象環境では次の手順で基盤のUAMIを選びます。

   [![マネージドIDの選択欄とOBO用の資格情報名を示す未保存の入力例](../images/09-entra-api/10-obo-federation-form.png)](../images/09-entra-api/10-obo-federation-form.png)

2. 「マネージド ID を選択」で対象のサブスクリプションを開き、事前に照合したGatewayのGraph OBO専用UAMIを選びます。資格情報名に `gateway-graph-obo` など、用途が分かる名前を入力して「追加」を選びます。
3. 保存後に資格情報を開き、発行者が `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトが `graphOboIdentity.principalId`、オーディエンスが `api://AzureADTokenExchange` であることを照合します。`<TENANT_ID>` は保護paramsの `tenantId` です。再開時にこの3項目が一致する資格情報があれば、その設定を使います。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)

### 登録結果を確認する

「概要」のディレクトリ（テナント）IDとアプリケーション（クライアント）ID、Application ID URI、`Gateway.Invoke` の有効状態、v2トークン設定、委任 `User.Read` の管理者同意、OBO用フェデレーション資格情報を確認します。認証資格情報はフェデレーションを使い、「クライアント シークレット」と「証明書」の一覧が空であることも確認します。

## 構築｜APIアプリのClient IDをparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開きます。`gateway.publicHostName`を維持し、`gateway`の中に`authentication.entra.audience`を追加します。`audience`には「概要」で控えたAPIアプリのアプリケーション（クライアント）IDをGUIDの形式で記入します。下の例は`gateway`部分の抜粋です。

```json
{
  "gateway": {
    "publicHostName": "gateway.example.com",
    "authentication": {
      "entra": { "audience": "<API_APP_CLIENT_ID>" }
    }
  }
}
```

保存後にparamsを開き直し、`tenantId` と `audience` がAPIアプリの「概要」と一致することを確認します。Entraの設定を確認した結果は `.local/<environment>/evidence/09/` に保存し、第10章へ進みます。

第09〜12章の画像はクリックすると原寸で開けます。

画像は操作項目の説明のために設定画面を再表示・再撮影したものです。登録済みのアプリに`Gateway.Invoke`を重複して追加しないでください。

橙色のラベルは、実環境のID・組織・ドメイン・アカウント等を覆っています。IDの先頭と末尾には架空の例を表示し、URIでは `api://` や `/Gateway.Invoke` を残しています。原本と作業結果は`.local/<environment>/`で保護します。

公式仕様：[Web APIとアクセス許可](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-configure-app-access-web-apis) · [Microsoft Graph形式のアプリマニフェスト](https://learn.microsoft.com/en-us/entra/identity-platform/reference-microsoft-graph-app-manifest) · [アクセストークンのクレーム](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference)

次：[10. egakumi-credentialを登録](10-entra-credential.md) · [Entraアプリの役割](../reference/identity/entra-apps.md)
