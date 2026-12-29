# TIPS: CodexをAIゲートウェイにOAuthで接続する

基盤の初回構築と受入が済んだ環境で、CodexをGateway OAuthで接続する任意手順です。EntraでCodex用のアプリを登録し、Azureポータルで接続先を確認してから、利用端末に設定します。各操作に必要な権限があれば、同じ担当者が記載順に進められます。 [初回構築の受入](../setup/17-verify-deployment.md)

公開入口で、対象モデルの `POST /models/openai/v1/responses` がEntra Bearerで認可され、SSEで応答することを確認してから進みます。この経路が受入済みなら、既存のGatewayを使用できます。 [GatewayのBearer受入試験](../testing/integration-tests.md#entra-gateway-oauthと専用open-productの追加受入)

入力のPIIマスキングを使うには、第05章の検査記録用 Cosmos DB と第15章の Broker・APIM ポリシーを配備し、Broker が検査記録を照合でき、新しい文章を Azure Language Text PII で検査できることを確認します。 [GatewayのPIIマスキング](../reference/gateway/apim-policy-catalog.md#生成aiの入力に対するpiiマスキング)

この設定例で組み込みWeb検索を使うには、`web_search` を受け付けるResponsesポリシーを対象Gatewayに配備し、接続するモデルでWeb検索を利用できることを確認します。 [Gateway配備](../setup/15-deploy-gateway.md) · [Azure OpenAIのWeb検索](https://learn.microsoft.com/azure/foundry/openai/how-to/web-search)

## 1. EntraでCodex専用アプリを登録する

### アプリを作成してWebブラウザーの戻り先を登録する

Azureポータルで、第09章で `egakumi-api` を登録した認証用テナントを選びます。「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開き、次の値を設定します。画像をクリックすると原寸で開けます。 [第09章のAPIアプリ登録](../setup/09-entra-api.md)

| 入力欄 | 設定 |
| --- | --- |
| 名前 | `egakumi-codex` |
| サポートされているアカウントの種類 | シングルテナント。この組織ディレクトリ内のアカウントのみ |
| リダイレクトURIのプラットフォーム | パブリック クライアント／ネイティブ（モバイルとデスクトップ） |
| リダイレクトURI | `http://127.0.0.1:43127/callback` |

[![Codex専用アプリの名前、単一テナント、Public clientの戻り先を指定する登録フォーム](../images/tips/codex-gateway-oauth/03-register-form.png)](../images/tips/codex-gateway-oauth/03-register-form.png)

Microsoftプラットフォームポリシーへの同意が表示された場合は内容を確認し、同意できる場合に「登録」を選びます。フォームでHTTPのループバックURIを保存できない場合は、リダイレクトURIを空欄にして登録します。作成後に「マニフェスト」→「Microsoft Graph アプリ マニフェスト」を開き、既存の構成を維持したまま `publicClient.redirectUris` の配列に表のURIを追加して保存します。 [MicrosoftのループバックURIの制約](https://learn.microsoft.com/en-us/entra/identity-platform/reply-url#prefer-127001-over-localhost) · [Microsoft Graph形式のマニフェスト](https://learn.microsoft.com/en-us/entra/identity-platform/reference-microsoft-graph-app-manifest#publicclient-attribute)

「概要」で次のIDを控えます。作業を再開するときは、Client IDとObject IDを照合して対象アプリを特定します。実値は保護された作業記録で管理します。

| 画面の項目 | 用途 |
| --- | --- |
| ディレクトリ（テナント）ID | `<AUTH_TENANT_ID>`。`egakumi-api` と同じであることを確認する |
| アプリケーション（クライアント）ID | `<CODEX_APP_CLIENT_ID>`。端末の `gateway_oauth.client_id` に使う |
| オブジェクトID | このアプリ登録を管理するときに使う |

[![Codex用アプリの概要でClient ID、Object ID、登録先テナントを確認する画面](../images/tips/codex-gateway-oauth/04-overview.png)](../images/tips/codex-gateway-oauth/04-overview.png)

### Public clientの設定を確認する

「認証」（`Authentication (Preview)` と表示される場合があります）→「リダイレクト URI の構成」で、登録済みの戻り先がモバイル・デスクトップの `http://127.0.0.1:43127/callback` の1件であることを確認します。別の固定ポートを使う場合は、Entraの登録URIと手順3の `redirect_port` をそろえ、パスは `/callback` にします。 [OpenAIのGateway OAuth](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway#use-native-gateway-oauth)

[![モバイル・デスクトップに登録したループバックURIを確認する画面](../images/tips/codex-gateway-oauth/05-public-redirect.png)](../images/tips/codex-gateway-oauth/05-public-redirect.png)

この手順は、ネイティブのリダイレクトURIを使うAuthorization Code＋PKCEです。「設定」で「パブリック クライアント フローを許可する」は無効のまま使います。このスイッチは、戻り先を使わないDevice Codeなどのクライアント判定に使用されます。 [MicrosoftのPublic client判定](https://learn.microsoft.com/en-us/troubleshoot/entra/entra-id/app-integration/confidential-client-application-authentication-error-aadsts7000218#how-microsoft-entra-id-determines-the-client-type)

[![パブリック クライアント フローを許可する設定が無効であることを確認する画面](../images/tips/codex-gateway-oauth/06-public-flows-off.png)](../images/tips/codex-gateway-oauth/06-public-flows-off.png)

「暗黙的な許可およびハイブリッド フロー」のアクセストークンとIDトークンの発行は無効にします。画面に項目が表示されない場合は、マニフェストの `web.implicitGrantSettings` で `enableAccessTokenIssuance` と `enableIdTokenIssuance` が `false` であることを確認します。アクセストークンのバージョンは [第09章のAPIアプリ側の設定](../setup/09-entra-api.md#4-v2アクセストークンを要求する)を使います。

### Gatewayの委任アクセス許可を追加し、管理者同意を確認する

1. `egakumi-codex` の「APIのアクセス許可」に既定のMicrosoft Graph `User.Read` が表示されていれば、該当行のメニューから削除します。
2. 「アクセス許可の追加」→「所属する組織で使用している API」を開きます。フィルターに第09章で控えたAPIアプリのClient IDを入力し、一致した `egakumi-api` の行を選びます。

   [![egakumi-apiをClient IDで絞り込んで選択する画面](../images/tips/codex-gateway-oauth/07-api-by-client-id.png)](../images/tips/codex-gateway-oauth/07-api-by-client-id.png)

3. 「委任されたアクセス許可」で `Gateway.Invoke` を選択し、「アクセス許可の追加」を実行します。

   [![egakumi-apiのGateway.Invokeを委任されたアクセス許可として選択する画面](../images/tips/codex-gateway-oauth/07-delegated-scope.png)](../images/tips/codex-gateway-oauth/07-delegated-scope.png)

一覧で `egakumi-api` の `Gateway.Invoke` が唯一の設定済みアクセス許可で、種類が「委任」であることを確認します。

[![Gateway.Invokeを追加した後の管理者同意前の一覧](../images/tips/codex-gateway-oauth/08-permissions-before-consent.png)](../images/tips/codex-gateway-oauth/08-permissions-before-consent.png)

同意できるEntra管理者ロールのアカウントで「管理者の同意を与えます」を開き、テナント、対象の `egakumi-codex`、委任アクセス許可を確認して「はい」を選びます。 [Microsoftの管理者同意](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/grant-admin-consent)

[![テナント全体の管理者同意を確定する前の画面](../images/tips/codex-gateway-oauth/09-admin-consent-confirmation.png)](../images/tips/codex-gateway-oauth/09-admin-consent-confirmation.png)

同意後、`Gateway.Invoke` の状態がテナントに「付与されました」と表示されることを確認します。

[![Gateway.Invokeへの管理者同意が付与された状態](../images/tips/codex-gateway-oauth/10-permissions-consented.png)](../images/tips/codex-gateway-oauth/10-permissions-consented.png)

### 資格情報と利用者割り当てを確認する

「証明書とシークレット」で、証明書、クライアントシークレット、フェデレーション資格情報の一覧が空であることを確認します。Codexは各利用者のサインインでGateway用トークンを取得します。

[![Codex用アプリに証明書・クライアントシークレット・フェデレーション資格情報がない画面](../images/tips/codex-gateway-oauth/11-no-credentials.png)](../images/tips/codex-gateway-oauth/11-no-credentials.png)

「概要」→「エンタープライズ アプリケーションに移動」→「プロパティ」で、「ユーザーのサインインが有効になっていますか？」が「はい」、「割り当てが必要ですか？」が「いいえ」であることを確認します。この構成では、ユーザーやグループの個別割り当ては不要です。シングルテナントでも同じディレクトリのゲストが利用対象に含まれ得るため、対象の利用者に適用される条件付きアクセスを確認します。

[![エンタープライズアプリケーションのサインインと利用者割り当ての設定例](../images/tips/codex-gateway-oauth/12-assignment-not-required.png)](../images/tips/codex-gateway-oauth/12-assignment-not-required.png)

## 2. EntraとAzureポータルで端末設定に使う値を確認する

| 確認する値 | 確認する画面と項目 |
| --- | --- |
| 認証用テナントID、Codex用Client ID | 手順1で `egakumi-codex` の「概要」から控えたID |
| OAuthスコープ | Microsoft Entra ID → アプリの登録 → `egakumi-api` → APIの公開 → `Gateway.Invoke` の完全なスコープ名。標準構成は `api://<API_APP_CLIENT_ID>/Gateway.Invoke` |
| Gatewayの公開ホスト名 | Application Gateway → リスナー → `listener-https` → ホスト名 |
| APIのパス | API Management → API → `Openai Inference V1` →「設定」でAPI URLサフィックス `models/openai/v1`、「デザイン」で `POST /responses` を確認 |
| モデル名 | 公開入口でBearerを使った受入試験で `POST /responses` が受理したリクエストの `model`。別名がある場合も実際に送信した値を使う |

公開ホストとAPI URLサフィックスから `base_url` を組み立てます。標準例は `https://gateway.example.com/models/openai/v1` です。Codexが末尾に `/responses` を付けます。 [Application Gatewayのリスナー](https://learn.microsoft.com/en-us/azure/application-gateway/configuration-listeners) · [APIMのAPI URLサフィックス](https://learn.microsoft.com/en-us/azure/api-management/import-and-publish)

## 3. 利用端末でCodexの設定を編集する

CLIにはGateway OAuthのトークンを既定の `Authorization: Bearer` で送る0.166.0以降を使います。DesktopではGateway OAuthに対応する対象版で、手順4の動作を確認します。 [OpenAIのGateway OAuth](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway#use-native-gateway-oauth)

現在の設定を控え、macOS／Linuxでは `~/.codex/config.toml`、Windowsでは `%USERPROFILE%\.codex\config.toml` をテキストエディターで開きます。`CODEX_HOME` を変更している場合は、そのディレクトリのファイルを使います。既に同じキーやテーブルがある場合は、該当箇所を編集します。組織から管理設定を配布されている端末では、有効なプロバイダーと設定元を確認します。

端末でEgakumiを既定にする場合の例です。先頭の3項目は最初のテーブルより前に置きます。公開例のホスト名とプレースホルダーを手順2で確認した値へ置き換えます。

```toml
model = "<RESPONSES_MODEL>"
model_provider = "egakumi"
web_search = "cached"

[model_providers.egakumi]
name = "Egakumi"
base_url = "https://gateway.example.com/models/openai/v1"
wire_api = "responses"
requires_openai_auth = false

[model_providers.egakumi.http_headers]
"X-PII-Masking" = "true"

[model_providers.egakumi.gateway_oauth]
authorization_url = "https://login.microsoftonline.com/<AUTH_TENANT_ID>/oauth2/v2.0/authorize"
token_url = "https://login.microsoftonline.com/<AUTH_TENANT_ID>/oauth2/v2.0/token"
client_id = "<CODEX_APP_CLIENT_ID>"
scopes = ["api://<API_APP_CLIENT_ID>/Gateway.Invoke", "offline_access"]
redirect_port = 43127
```

認可・トークンURLには認証用テナントIDを使います。`client_id` にはCodex専用アプリのClient ID、`scopes` にはAPI側が公開した完全なスコープ名と、更新トークンの発行を要求する `offline_access` を指定します。`redirect_port` は手順1の登録URIと一致させます。 [MicrosoftのOAuthスコープ](https://learn.microsoft.com/en-us/entra/identity-platform/scopes-oidc#the-offline_access-scope)

`http_headers` の `X-PII-Masking` は、Codex がこのプロバイダーに送る固定ヘッダーです。対象の Responses では `"true"` またはヘッダー未指定で、Gateway が LLM 入力をマスクします。同じ利用者が会話を再開すると、変更のない文章には保存済みの検査結果を適用します。`"false"` では、Gateway は LLM に渡す会話入力の PII 検査とマスクを省略します。既に同名の設定テーブルがある場合は、そのテーブルに1行だけ追加します。 [Gatewayのマスキング対象カテゴリ](../reference/gateway/apim-policy-catalog.md#生成aiの入力に対するpiiマスキング) · [Codexの設定リファレンス](https://learn.chatgpt.com/docs/config-file/config-reference)

組み込み Web 検索では、マスキングを有効にすると、モデルはマスク済みの会話から検索語を作ります。モデルが生成した最終クエリそのものは Gateway の追加検査対象外です。

`web_search = "cached"` は組み込みWeb検索を有効にします。Codexは `web_search` ツールをResponses要求に含め、`external_web_access` を `false` にします。Azure OpenAIはこの値を常に `false` として扱い、公開Webの検索にWeb IQを使います。検索に使うデータはAzureのコンプライアンス境界の外で処理される場合があります。 [Codexの設定リファレンス](https://learn.chatgpt.com/docs/config-file/config-reference) · [Azure OpenAIのWeb検索](https://learn.microsoft.com/azure/foundry/openai/how-to/web-search)

既存の `egakumi` 設定をOAuthへ切り替える場合は、そのプロバイダーにある `env_key`、`experimental_bearer_token`、`auth` と、`http_headers`／`env_http_headers` 内の `Authorization` を取り除きます。サインイン後にCodexが `Authorization: Bearer` を付与します。 [OpenAIのGateway OAuth](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway#use-native-gateway-oauth)

同じプロバイダーに以前の購読キーヘッダーが設定されていれば、その設定も削除します。Gatewayは購読キーヘッダーを受信すると購読キー認証を選びます。標準の購読キーヘッダーは `api-key` です。 [Gatewayの購読キーとEntra認証](../reference/gateway/apim-policy-catalog.md)

以下の Gateway の一覧を使わない場合は、対象版の組み込みカタログにモデルのメタデータがあることを確認します。Codex が認識しないモデル別名を使う場合は、対象版に対応する Codex 形式のカタログを端末に置き、最初のテーブルより前に `model_catalog_json` として絶対パスを設定します。`model` とカタログの `slug` を Gateway が受理する名前にそろえます。 [OpenAIのモデルカタログ](https://learn.chatgpt.com/docs/enterprise/roll-out-a-gateway#start-with-a-local-modelsjson-file)

### GatewayからResponses対応のモデル一覧を取得する場合

Gateway は言語用 Foundry アカウントで配備に成功した Responses 対応モデルを、認証付きの `GET /models/openai/v1/codex/models` で配信します。Broker は[同梱した公式カタログ](../../apps/credential-broker/README.md#配備と公式カタログの照合)を基底モデル名で照合します。Codex のプロバイダーごとにこの URL を指定します。推論要求の `model` には一覧の `slug` に入る配備名を使います。別名で配備した場合は表示名にもその別名を使います。

1. [Gateway 配備](../setup/15-deploy-gateway.md)で [Broker のモデルカタログ](../../apps/credential-broker/README.md#codex-のモデルカタログ)と [APIM の GET 操作](../../apps/api-gateway/policies/snippets/request/codex-models/README.md)が同じ版になっていることを確かめます。認証後に `?client_version=0.178.0` を付けて取得し、HTTP 200 が返ることを確認します。`models` 配列の各 `slug` を同期時の配備一覧と照合します。0.177.0 未満には空配列を返します。公式の非表示・API 非対応モデルと、クライアントが個別の最低対応版に達していないモデルは一覧から外れます。
2. 対象者の既存の `[model_providers.egakumi]` テーブル内に次の 1 行を追加します。次の URL は架空の例です。推論用の `base_url` と同じオリジンにある完全な URL を指定します。Codex が `client_version` を付加します。

   ```toml
   model_catalog_url = "https://gateway.example.com/models/openai/v1/codex/models"
   ```

3. Enterprise 管理の場合は管理側の既存プロバイダー定義に反映し、端末の管理キャッシュは編集しません。既存の `model_catalog_json` が有効な場合はファイルが優先されます。初回接続では既存の Gateway OAuth サインインを先に完了させます。初回取得が失敗すると候補が空になる場合があります。
4. Codex を再起動し、対象プロバイダーで新規スレッドのモデル選択欄を開きます。手順 1 の各 `display_name` と表示順を照合します。CLI では `/model` で同じ一覧を確認できます。既存スレッドはプロバイダーや選択済みモデルを保持する場合があります。既定モデルを指定する場合は掲載された `slug` を使います。
5. 一覧が想定と異なる場合は、対象プロバイダーを明示した `model/list` と、`includeHidden: true` を指定した結果を照合します。Foundry の配備を変更した場合は、管理者が [Broker の手順](../../apps/credential-broker/README.md#codex-のモデルカタログ)で再同期し、手順 1 と 4 を確認します。元に戻す場合は配布前の設定に戻し、再起動後の候補と既存の推論経路を確認します。

この一覧は選択欄の候補です。既存の Chat Completions と Responses の推論対象は変更しません。

**既定モデル**　Router が配備済みなら、一覧の先頭で `model/list` の `isDefault` が `true` か確認します。上の例で `model = "model-router"` とすると、モデル未指定で開始するスレッドに Router を指定できます。配備名が異なる場合は実際の配備名を使います。Desktop の「デフォルト（おすすめのモデルセット）」は Gateway が配る一覧に含まれません。転送先を Router にするにはモデル一覧で明示的に `model-router` を選びます。[Codex のモデル指定](https://developers.openai.com/codex/models/)

**推論レベル**　`model/list` の `supportedReasoningEfforts` と `defaultReasoningEffort` を基底モデルごとに確認します。例えば GPT-6.2 Astra の既定は `low` です。`model-router` には `low`、`medium`（既定）、`high`、`xhigh`、`max`、`ultra` を提示します。公式カタログにない他のモデルにはテキスト入力だけを提示します。既存スレッドや管理設定の明示値は保持される場合があります。新規スレッドで推論レベルを変えてツールの往復を試し、応答の `model` と、返された場合は `reasoning.effort` を確認します。[Router の転送先](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-router-how-it-works#how-parameters-and-reasoning-effort-are-handled)によっては推論指定が省略されます。

**Ultra**　[対応モデル](../../apps/credential-broker/README.md#画像入力と推論レベル)で `supportedReasoningEfforts` に `ultra` がある場合、Desktop の設定で「Configuration」→「Ultra in model picker slider」を確認します。Ultra を選ぶと、Codex は GPT-6.2 Astra に `xhigh`、Router に `max` を送ります。並列作業によって利用量が増える場合があります。[Codex の Ultra](https://developers.openai.com/codex/models/)

**画像入力**　[対象の基底モデル](../../apps/credential-broker/README.md#画像入力と推論レベル)ごとに `model/list` の `inputModalities` に `image` があること、`supportedReasoningEfforts` に候補があることを確認します。新規スレッドで合成画像を添付し、推論レベルを変更して送信します。

**速度モード**　[高速対応の配備](../../apps/credential-broker/README.md#高速モードの判定)を直接選び、Desktop で稲妻ボタンや速度メニューが表示されるか確認します。表示はプランや権限にも依存し、カタログだけでは保証できません。カタログは高速を既定にしません。高速が表示されない場合は、対象の `model/list` の `serviceTiers` に `priority` があるか、管理設定で `features.fast_mode` が無効になっていないかを確認します。[Codex の速度設定](https://developers.openai.com/codex/speed/) · [設定リファレンス](https://developers.openai.com/codex/config-reference/)

Desktop に選択欄がない場合、PowerShell で次のように CLI を起動すると、その起動中だけ高速を指定できます。例では配備名を `gpt-6-sol` としています。対象外のモデルでは指定が送信されない場合があります。

```powershell
codex -m gpt-6-sol -c 'service_tier="priority"'
```

高速を選択すると要求に `service_tier: "priority"` が入り、追加料金が発生する場合があります。混雑時などは標準処理に切り替わるため、応答の `service_tier` で実際の処理階層を確認します。CLI で `/fast` が利用できる場合は同じコマンドで切り替えられます。要求の階層指定が省略されると Foundry の配備の既定値が適用されます。[Foundry の処理階層と制限](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/priority-processing)

配備前に、Codex CLI がある環境でリポジトリ直下から `python3 -I -B tests/clients/test_codex_catalog_integration.py -v` を実行できます。[統合テスト](../../tests/clients/test_codex_catalog_integration.py)は合成認証と一時ホームを使い、ローカル HTTP で Broker のモデル定義を渡して App Server の候補を照合します。Desktop の表示と、配備先の OAuth・APIM 経路は上記の手順で別途確認します。

[OpenAI のカタログ配信手順](https://developers.openai.com/codex/enterprise/roll-out-a-gateway#serve-a-remote-catalog) · [API の実装仕様](https://developers.openai.com/codex/enterprise/roll-out-a-gateway#implement-the-catalog-endpoint)

## 4. サインインして接続を確認する

1. CLIを起動するかDesktopを再起動し、Egakumiのプロバイダーと対象モデルを選びます。CLIでは `/status`、Desktopでは選択したモデルとプロバイダーの設定で照合します。 [OpenAIの接続確認](https://learn.chatgpt.com/docs/enterprise/connect-to-a-gateway#verify-the-connection)
2. Gatewayのサインイン案内からブラウザーで対象テナントのEntraアカウントにサインインし、求められたMFA等を完了してCodexに戻ります。
3. 新規セッションで機密情報を含まない短い質問を送り、逐次表示と応答完了を確認します。同じセッションで追加の質問を送り、利用予定のローカルツールで呼び出しから最終応答までを確認します。
4. 選択したモデルに公開情報をWeb検索して出典を示すよう依頼します。Codexの応答で出典を確認し、API側の受入では同じモデルで `web_search` を使った `POST /responses` の応答に `web_search_call` が含まれることを確認します。検索が使えない場合は、対象モデルとAzureサブスクリプションでのWeb検索の設定を照合します。 [Azure OpenAIのWeb検索の検証](https://learn.microsoft.com/azure/foundry/openai/how-to/web-search)
5. Gateway管理者は監査ログで今回の利用者・モデル・認証経路を照合します。有効期限後のトークン更新と、更新できない場合の再サインインを利用対象のクライアントで確認します。 [OpenAIのGateway互換性要件](https://learn.chatgpt.com/docs/enterprise/gateway-compatibility)

Entraの `AADSTS50011` が出た場合は、`127.0.0.1`、ポート、`/callback`、対象Client IDを手順1の登録と照合します。Codexへの戻りが成立しない場合は、ブラウザーとCodexが同じ端末のループバックへ到達できることを確認します。Entraで同意を求められる場合は、対象テナントの `egakumi-codex` に `Gateway.Invoke` が付与済みかを確認します。Bearer認可やSSEが成立しない場合は、手順2の接続先・モデルとGateway側の受入結果を照合します。

端末設定を戻す場合は、今回追加した項目を取り除き、編集した項目を作業前の値へ戻します。組織として利用を停止する場合は、管理者がEntraで専用アプリのサインイン可否と管理者同意を見直し、発行済みトークンの有効期限と処理中の接続も確認します。
