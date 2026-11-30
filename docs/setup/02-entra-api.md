# 02. egakumi-apiを登録し、Gateway.Invokeを公開する

前：[01. 事前準備](01-prerequisites.md) · [README](../../README.md#新規クローンから構築する) · 次：[03. egakumi-toolsの登録](03-entra-tools.md)

APIMで公開するAPIをEntra ID上で表すリソースアプリ`egakumi-api`を準備します。このページは一般化した登録手順であり、特定環境での作業完了や接続成功を示す記録ではありません。

**APIM入口は購読キーの提示を優先し、キーなしのBearer要求をEntraで認可します。** HTTP・WebSocket・MCP・Realtime・CMを含む業務APIの対象は正本から自動生成します。APIMポリシー、本人別利用上限・監査、専用Productの生成と公開controllerは資材の実装範囲です。この全API対応の変更はAzureへ再配備しておらず、登録だけではBearer認可を利用できません。対象環境への反映、呼出元クライアントの設定と接続受入を別途確認します。BearerによるGraph呼び出しでは、このAPIアプリの証明書と委任権限を使ってBrokerがOBO交換します。

## 1. 認証テナントでAPIアプリを登録する

APIアプリの登録手順は全プロファイルで共通です。Entraのアプリ登録を担当できるアカウントで、社員の認証先テナントを選びます。Azure基盤と認証が別テナントの場合は、Azureポータルの右上に表示される現在のディレクトリが認証先であることを確認します。「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開き、次を入力します。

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

**「管理者のみ」は、同意できる人を定める設定です。** [第10章のPortalアプリ登録](10-egakumi-portal.md#azureポータルで操作する)で委任アクセス許可を追加し、管理者がPortalアプリへ同意を付与します。

## 4. v2アクセストークンを要求する

1. 「マニフェスト」で「Microsoft Graph アプリ マニフェスト」を開きます。
2. エディター内をクリックし、`Ctrl+F` で `requestedAccessTokenVersion` を検索します。`api` 内の該当行に移動したら検索欄を閉じます。現在値が `2` 以外の場合は、値（新規登録時は `null`）だけを選択して整数の `2` を入力します。
3. `"requestedAccessTokenVersion": 2` と表示されていることを確認します。値を変更した場合は保存します。マニフェストを開き直して値が `2` と表示されることを確認し、「APIの公開」で `Gateway.Invoke` が有効であることを確認します。

[![Microsoft Graph形式のマニフェストでrequestedAccessTokenVersionの値が2であることを確認する画面](../images/entra-api-setup/06-manifest-v2.png)](../images/entra-api-setup/06-manifest-v2.png)

v2のAPI向けアクセストークンでは、APIMが検証する`aud`は`<API_APP_CLIENT_ID>`のGUIDです。要求するスコープの`api://.../Gateway.Invoke`文字列とは区別します。実際のトークン取得・検証は後続の接続試験で確認します。

## 5. Graphの委任許可を設定する

1. 認証テナントの `egakumi-api` で「APIのアクセス許可」を開き、Microsoft Graph の `User.Read` が「委任」として登録されているか確認します。
2. 未登録の場合は「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で `User.Read` を選び、「アクセス許可の追加」を実行します。
3. 一覧で API が「Microsoft Graph」、アクセス許可が `User.Read`、種類が「委任」であることを確認します。既定で表示されている場合も、この一覧の確認で完了です。

[![APIのアクセス許可でMicrosoft Graphの委任User.Readを確認する画面](../images/entra-api-setup/07-graph-user-read-before.png)](../images/entra-api-setup/07-graph-user-read-before.png)

[第09章のAPIアプリ更新](09-update-egakumi-api.md#apiのobo用公開証明書を登録する)で表示される管理者同意の確認ダイアログと、同意後の一覧です。

[![Microsoft Graphの委任User.Readへの管理者同意を確定する前の確認ダイアログ](../images/entra-api-setup/08-graph-admin-consent-confirm.png)](../images/entra-api-setup/08-graph-admin-consent-confirm.png)

[![委任User.Readの状態に認証テナントへの付与済みと表示される画面](../images/entra-api-setup/09-graph-user-read-granted.png)](../images/entra-api-setup/09-graph-user-read-granted.png)

## 後続工程へ引き継ぐもの

| 引継ぎ項目 | 後続の用途 |
| --- | --- |
| 認証テナントとAPIのClient ID | APIMのtenant・issuer・audience検証 |
| Application ID URIとGateway.Invoke | Portalの委任アクセス許可、管理者同意、要求scope |
| 単一テナント・scope・token versionの保存後確認 | アプリ登録の受入。接続試験の結果とは別に記録 |
| Microsoft Graph の委任 `User.Read` の登録確認 | 基盤構築後のOBO設定と管理者同意 |

基盤構築後、第09章でOBO用公開証明書を登録し、Microsoft Graph の委任 `User.Read` に管理者同意を付与します。 [第09章のAPI OBO設定](09-update-egakumi-api.md#apiのobo用公開証明書を登録する)

**APIのClient IDを`credentialProviders.graphDelegated.clientId`や追加providerの`clientId`へ設定しません。** そこはCMの下流OAuthクライアント用です。[paramsの認可設定](07-params.md)の`gateway.authentication.entra.audience`へ引き継ぐ値です。公開paramsには`audience`、共通configには`userLimits`を設定します。委任scopeは資材固定の`Gateway.Invoke`です。有効化・対象API・クライアント許可リストは入力しません。専用Productの所属を閉じた配備段階で資材を照合し、対象環境での実APIMの検証・公開・接続受入を別に確認します。

掲載画像はフルHD（1920×1080ピクセル）の画面を原寸で撮影し、拡大縮小せずPNGで保存しています。文書上で縮小表示される場合は、画像をクリックして原寸画像を開き、確認してください。

画像は操作項目の説明のために設定画面を再表示・再撮影したものです。登録済みのアプリに`Gateway.Invoke`を重複して追加しないでください。

橙色のラベルは、実環境のID・組織・ドメイン・アカウント等を覆っています。IDの先頭と末尾には架空の例を表示し、URIでは `api://` や `/Gateway.Invoke` を残しています。原本と作業結果は`.local/<environment>/`で保護します。登録確認、クライアントへの同意、APIM認可、実接続の結果をそれぞれ分けて記録してください。

公式仕様：[Web APIとアクセス許可](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-configure-app-access-web-apis) · [Microsoft Graph形式のアプリマニフェスト](https://learn.microsoft.com/en-us/entra/identity-platform/reference-microsoft-graph-app-manifest) · [アクセストークンのクレーム](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference)

次：[03. egakumi-toolsの登録](03-entra-tools.md) · [後続のAPIM認可・アプリ分離計画](../reference/identity/entra-apps.md)
