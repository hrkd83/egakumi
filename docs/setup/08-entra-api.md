# 08. egakumi-apiを登録し、Gateway.Invokeを公開する

前：[07. SQLユーザーの準備](07-sql-bootstrap.md) · [README](../../README.md#新規クローンから構築する) · 次：[09. egakumi-credentialを登録](09-entra-credential.md)

APIMで公開するAPIをEntra ID上で表すリソースアプリ`egakumi-api`を、[基盤構築](05-build-infra.md)後に新規登録します。Graph OBO用マネージドIDのフェデレーション資格情報も、この章で登録します。

**APIM入口は購読キーの提示を優先し、キーなしのBearer要求をEntraで認可します。** HTTP・WebSocket・MCP・Realtime・CMを含む業務APIの対象は正本から自動生成します。APIMポリシー、本人別利用上限・監査、専用Productの生成と公開controllerは資材の実装範囲です。この全API対応の変更はAzureへ再配備しておらず、登録だけではBearer認可を利用できません。対象環境への反映、呼出元クライアントの設定と接続受入を別途確認します。BearerによるGraph呼び出しでは、Brokerが専用マネージドIDのフェデレーション資格情報と、このAPIアプリの委任許可を使ってOBO交換します。

## 1. 認証テナントでAPIアプリを登録する

APIアプリの登録手順は全プロファイルで共通です。Entraのアプリ登録を担当できるアカウントで、Azureポータルの現在のディレクトリが第01章で確認した共通テナントと一致することを確認します。「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開き、次を入力します。

| 入力欄 | 設定 |
| --- | --- |
| 名前 | `egakumi-api` |
| サポートされているアカウントの種類 | 「シングル テナントのみ」を選び、選択肢に表示されるディレクトリが認証先と一致することを確認する |
| リダイレクトURI | 未設定。プラットフォームも追加しない |
| Service management reference (optional) | 表示される場合は未設定 |

[![APIアプリの名前・単一テナント・リダイレクト未設定を確認する登録画面](../images/entra-api-setup/01-register-form.png)](../images/entra-api-setup/01-register-form.png)

ポータルに続行によるMicrosoftプラットフォームポリシーへの同意が表示されたら、組織の担当者がポリシーを確認し、同意できる場合に「登録」を実行します。

登録後の「概要」で、次の値を保護した設定表へ控えます。実値はチェックアウト直下の`.local/<environment>/`で管理し、公開文書・Gitへ転記しません。

| 画面の項目 | 用途 |
| --- | --- |
| アプリケーション（クライアント）ID | `<API_APP_CLIENT_ID>`。APIの識別子と、後続のAPIM audience検証に使う |
| ディレクトリ（テナント）ID | `<AUTH_TENANT_ID>`。APIアプリを登録した認証テナント |
| オブジェクトID | アプリ登録自体の管理用ID。Client IDとは別に扱う |

[![登録後のAPIアプリの概要でClient ID、Object ID、認証テナントを確認する画面](../images/entra-api-setup/02-overview.png)](../images/entra-api-setup/02-overview.png)

## 2. Application ID URIを設定する

「APIの公開」で「Add the App ID URI」から編集画面を開きます。URIがすでに表示されている場合は、横の編集リンクを開きます。

| 項目 | 設定 |
| --- | --- |
| Application ID URI | `api://<API_APP_CLIENT_ID>` |

`<API_APP_CLIENT_ID>`には、このAPIアプリのアプリケーション（クライアント）IDを使います。保存後にURIを再表示して確認します。

[![APIアプリのClient IDを使ったApplication ID URIを設定する画面](../images/entra-api-setup/03-api-uri.png)](../images/entra-api-setup/03-api-uri.png)

## 3. Gateway.Invokeを公開する

「APIの公開」で「スコープの追加」（ポータルによっては「Scope の追加」）を開き、次を設定します。

| 入力欄 | 設定 |
| --- | --- |
| スコープ名 | `Gateway.Invoke` |
| 同意できるユーザー | 管理者のみ（Admins only）。manifestでは`type: "Admin"` |
| 管理者の同意の表示名 | `Invoke egakumi APIs` |
| 管理者の同意の説明 | `Allows the signed-in user to invoke egakumi APIs through APIM.` |
| 状態 | 有効（Enabled） |

[![Gateway.Invokeの管理者同意設定・表示名・説明・有効状態を入力する画面](../images/entra-api-setup/04-scope-form.png)](../images/entra-api-setup/04-scope-form.png)

「スコープの追加」を実行し、「APIの公開」で次を確認します。

| 確認項目 | 期待する値 |
| --- | --- |
| 完全なスコープ名 | `api://<API_APP_CLIENT_ID>/Gateway.Invoke` |
| 同意の種類 | Admin |
| 状態 | Enabled |

[![APIの公開で追加したGateway.Invokeを確認する画面](../images/entra-api-setup/05-expose-api.png)](../images/entra-api-setup/05-expose-api.png)

一覧でURIが省略表示される場合は、スコープ名をコピーして全体を確認します。

**「管理者のみ」は、同意できる人を定める設定です。** [第10章のPortalアプリ登録](10-entra-portal.md#azureポータルで操作する)で委任アクセス許可を追加し、管理者がPortalアプリへ同意を付与します。

## 4. v2アクセストークンを要求する

1. 「マニフェスト」で「Microsoft Graph アプリ マニフェスト」を開きます。
2. エディター内をクリックし、`Ctrl+F` で `requestedAccessTokenVersion` を検索します。`api` 内の該当行に移動したら検索欄を閉じます。現在値が `2` 以外の場合は、値（新規登録時は `null`）だけを選択して整数の `2` を入力します。
3. `"requestedAccessTokenVersion": 2` と表示されていることを確認します。値を変更した場合は保存します。マニフェストを開き直して値が `2` と表示されることを確認し、「APIの公開」で `Gateway.Invoke` が有効であることを確認します。

[![Microsoft Graph形式のマニフェストでrequestedAccessTokenVersionの値が2であることを確認する画面](../images/entra-api-setup/06-manifest-v2.png)](../images/entra-api-setup/06-manifest-v2.png)

v2のAPI向けアクセストークンでは、APIMが検証する`aud`は`<API_APP_CLIENT_ID>`のGUIDです。要求するスコープの`api://.../Gateway.Invoke`文字列とは区別します。実際のトークン取得・検証は後続の接続試験で確認します。

## 5. Graphの委任許可を設定する

1. 認証テナントの `egakumi-api` で「APIのアクセス許可」を開き、Microsoft Graph の `User.Read` が「委任」として登録されているか確認します。
2. 未登録の場合は「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で `User.Read` を選び、「アクセス許可の追加」を実行します。
3. 一覧で API が「Microsoft Graph」、アクセス許可が `User.Read`、種類が「委任」であることを確認します。既定で表示されている場合は同意の確認に進みます。

[![APIのアクセス許可でMicrosoft Graphの委任User.Readを確認する画面](../images/entra-api-setup/07-graph-user-read-before.png)](../images/entra-api-setup/07-graph-user-read-before.png)

4. 状態が未付与の場合は、管理者が「管理者の同意を与えます」を選びます。確認画面で対象アプリと付与する権限を確認してから同意します。

[![Microsoft Graphの委任User.Readへの管理者同意を確定する前の確認ダイアログ](../images/entra-api-setup/08-graph-admin-consent-confirm.png)](../images/entra-api-setup/08-graph-admin-consent-confirm.png)

5. `User.Read` の状態がテナントへの付与済みになっていることを確認し、結果を記録します。 [Microsoft EntraのOBOと同意](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow)

[![委任User.Readの状態にテナントへの付与済みと表示される画面](../images/entra-api-setup/09-graph-user-read-granted.png)](../images/entra-api-setup/09-graph-user-read-granted.png)

## APIのOBO用フェデレーション資格情報を登録する

1. [第05章の構築結果](05-build-infra.md#5-5-基盤構築の完了を確認する)の `.local/<environment>/state/latest.json` で `outputs.gatewayFoundation.graphOboIdentity` を確認します。Azureポータルで同じテナントのUAMIを開き、Resource ID、Client ID、Principal IDを照合します。
2. 同じアプリの「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で「マネージド ID」を選択し、照合したGateway OBO専用UAMIを選びます。
3. 発行者 `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトのUAMI Principal ID、オーディエンス `api://AzureADTokenExchange` を確認します。アプリのClient IDは保護paramsの `gateway.authentication.entra.audience` に追加します。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)

## 後続工程へ引き継ぐもの

| 引継ぎ項目 | 後続の用途 |
| --- | --- |
| 認証テナントとAPIのClient ID | APIMのtenant・issuer・audience検証 |
| Application ID URIとGateway.Invoke | Portalの委任アクセス許可、管理者同意、要求scope |
| 単一テナント・scope・token versionの保存後確認 | アプリ登録の受入。接続試験の結果とは別に記録 |
| Microsoft Graph の委任 `User.Read` と管理者同意の確認 | GatewayのGraph OBO |
| Gateway OBO用マネージドIDのフェデレーション資格情報 | BrokerからのGraph OBO交換 |

**APIのClient IDを`credentialProviders.graphDelegated.clientId`や追加providerの`clientId`へ設定しません。** そこはCMの下流OAuthクライアント用です。[paramsの認可設定](04-params.md)の`gateway.authentication.entra.audience`へ引き継ぐ値です。公開paramsには`audience`、共通configには`userLimits`を設定します。委任scopeは資材固定の`Gateway.Invoke`です。有効化・対象API・クライアント許可リストは入力しません。専用Productの所属を閉じた配備段階で資材を照合し、対象環境での実APIMの検証・公開・接続受入を別に確認します。

掲載画像はフルHD（1920×1080ピクセル）の画面を原寸で撮影し、拡大縮小せずPNGで保存しています。文書上で縮小表示される場合は、画像をクリックして原寸画像を開き、確認してください。

画像は操作項目の説明のために設定画面を再表示・再撮影したものです。登録済みのアプリに`Gateway.Invoke`を重複して追加しないでください。

橙色のラベルは、実環境のID・組織・ドメイン・アカウント等を覆っています。IDの先頭と末尾には架空の例を表示し、URIでは `api://` や `/Gateway.Invoke` を残しています。原本と作業結果は`.local/<environment>/`で保護します。登録確認、クライアントへの同意、APIM認可、実接続の結果をそれぞれ分けて記録してください。

公式仕様：[Web APIとアクセス許可](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-configure-app-access-web-apis) · [Microsoft Graph形式のアプリマニフェスト](https://learn.microsoft.com/en-us/entra/identity-platform/reference-microsoft-graph-app-manifest) · [アクセストークンのクレーム](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference)

次：[09. egakumi-credentialを登録](09-entra-credential.md) · [Entraアプリの役割](../reference/identity/entra-apps.md)
