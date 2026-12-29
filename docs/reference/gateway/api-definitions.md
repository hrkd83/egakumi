# API正本の定義

標準APIの内容は[API正本](../../../apps/api-gateway/apis/)で管理します。以下の詳細契約を公開params入力の一覧と混同しません。独自APIの追加・変更は対象限定の運用計画で扱い、接続先・認証・WAF・監査と既存APIへの影響を確認します。

## API・権限の記述形式

以下は資材開発者向けのAPI正本と解決済み内部配列の契約参照です。AはAPI定義1件、Oは`A.operations[]`、Cは`A.authorization.operationConstraints.<操作名>`を表します。公開paramsへ`apiDefinitions`を記入する手順ではありません。公開API正本には公式共通URLと独立した架空例だけを置き、実環境のURL・ID・秘密は転記しません。

| パラメタ名 | 公開サンプル値 | 意味 |
| --- | --- | --- |
| `A.name` | 追加API例ごとに設定 | API識別名。 |
| `A.displayName` | 追加API例ごとに設定 | API表示名。 |
| `A.path` | 追加API例ごとに設定 | 公開パス。 |
| `A.apiType` | 通常http | API種類。 |
| `A.backendService` | 追加API例ごとに設定 | foundryOpenAi/foundryCognitive/foundryServices/external。外部ツールはexternalを指定。 |
| `A.backendUrl` | 公式共通URLまたは独立した架空例 | externalのTLS接続先。公開資材へ実環境のURLを転記しない。基盤Foundryは内部生成。 |
| `A.backendAudience` | 下流ごとの例 | APIMが下流tokenを取得する宛先。 |
| `A.released` | 省略時false | `Released APIs`（`released-apis`）への所属。生成MCPも同じ扱いです。falseに変更してGatewayを配備すると、この製品との関連だけを解除します。API本体、OAuth用の所属と購読は維持します。 |
| `A.subscriptionKeyHeader` | 固定の`api-key` | 内部共通認証と一致させる。公開params/configにヘッダー選択入力は設けない。 |
| `A.backendHeaders` | 通常{} | 非秘密の固定ヘッダー。鍵やtokenは格納不可。 |
| `A.operations` | 操作ごとの例 | 公開操作配列。 |
| `O.name` | 操作ごとの例 | 操作識別名。 |
| `O.displayName` | 操作ごとの例 | 操作表示名。 |
| `O.method` | 操作ごとの例 | HTTPメソッド。 |
| `O.urlTemplate` | 操作ごとの例 | 公開操作パス。 |
| `O.queryObservation` | 観測する操作だけ指定 | URLクエリの観測ラベル。ASCII英字で始まる1～64文字の英数字・`_`・`-`。小文字の`none`／`unknown`は予約。省略時は観測対象外で、許可／拒否や認証を切り替える設定ではない。 |
| `A.mcp.queryObservation` | 観測する生成MCP表口だけ指定 | 生成MCPのメソッド・公開相対pathから選ぶ観測ラベル。HTTP操作と同じラベル書式。 |
| `A.mcpProxy.endpoints[].queryObservation` | 観測する外部MCP受付だけ指定 | 外部MCPのHTTPメソッド・公開相対pathから選ぶ観測ラベル。下流の`uriTemplate`とは区別する。 |
| `O.templateParameters` | 不要なら[] | URL変数の配列。 |
| `O.templateParameters[].name` | URL変数名 | URL変数名。 |
| `O.templateParameters[].type` | 記入例はstring | URL変数の型。 |
| `O.templateParameters[].required` | 記入例はtrue | URL変数を必須とする。 |
| `O.templateParameters[].description` | 説明文 | URL変数の説明。 |
| `O.request` | 省略→{} | APIMの要求定義。Azure形式。 |
| `O.piiMasking` | 対象のJSON操作に `chat`／`responses`／`prompt` を指定 | 共有RESTポリシーが検出する入力テキストの形式。未指定の操作では本文にPIIマスキングを適用しない。[PIIマスキングの受付契約](apim-policy-catalog.md#生成aiの入力に対するpiiマスキング)を参照。 |
| `O.backendUrlTemplate` | 上流パスの書換えが必要な操作に指定 | 下流の相対パス/queryへの変換。動的authorityや秘密を含めない。 |
| `O.staticResponse.body` | 通常未使用 | 固定JSON応答。GETのみ。 |
| `O.staticResponse.contentType` | 使用時application/json | 固定応答形式。 |
| `A.backendAuthentication.mode` | 省略→managedIdentity | managedIdentity/none/keyVaultHeader/speechEntra。noneは承認済みexternalのみ。 |
| `A.backendAuthentication.headerName` | 必要なAPI例だけ設定 | Key Vault秘密を渡す専用ヘッダー。 |
| `A.backendAuthentication.headerValuePrefix` | 使用時は空またはBearer | 資格情報に付ける接頭辞。 |
| `A.backendAuthentication.secretIdentifier` | Key Vault URIの置換欄 | secret URI。秘密値そのものを含めない。 |
| `A.backendAuthentication.resourceId` | SpeechリソースIDの置換欄 | Speech Entraの対象Resource ID。 |
| `A.authorization.mode` | `subscriptionKey` | APIMの購読キーとProduct/APIの利用範囲を検査する。 |
| `A.authorization.operationConstraints` | 全操作の制約例 | 本文の形式と上限、モデルの指定方法、操作ごとの制約。 |
| `A.websocket.session.kind` | `live`／`transcription` | 接続後イベントの契約。接続時に固定パスとqueryを検査する。 |
| `A.websocket.session.models` | 配備済みモデル名の配列 | クライアントがsessionイベントで指定するモデル。イベントの処理はアプリと上流サービスが担当する。 |

各検査・転送・認証ポリシーの役割は[APIMポリシー一覧](apim-policy-catalog.md)を参照してください。

`queryObservation`はAPI正本で指定する観測ラベルです。paramsに観測／拒否modeや専用Named Valueを設けません。観測設定と、下流URI変換・WAF・通信の受入は別に確認します。[クエリ観測の確認](../../operations/apim.md#操作mcp受付のurlクエリ観測)を参照してください。

## 認証設定と購読

旧定義から移行する場合は、各 API の `productId` を削除し、`Released APIs` に含めるものだけ `released: true` を指定します。既存環境では以前の製品と購読が残るため、現在の利用範囲を別途確認してください。

標準AI APIの認可・容量設定の抜粋です。`subscriptionKey` は購読キーが提示されたときにAPIMで検証するための設定です。通常はOAuthのBearerトークンを使います。初期構築で購読キーを発行する設定はありません。必要時は[Azureポータルで購読を作成](../../operations/access-and-keys.md)し、キー値をparamsへ記載しないでください。独自の業務APIでは、その契約と適用先WAFに合わせて容量を指定します。

```json
"authorization": {
  "mode": "subscriptionKey",
  "operationConstraints": { "<操作名>": { "kind": "registeredOperation", "maxRequestBytes": 524288000 } }
}
```

| 設定 | 値の入手先・決め方 |
| --- | --- |
| `__CM_CLIENT_ID__` | CM providerが利用するEntraアプリのApplication（client）ID |
| `__TENANT_ID__` | CMのOAuth認証先テナント |

CMアプリ登録と共通セッション設定の公開形は、[OAuth providerの登録と定義](../configuration/parameters.md#oauth-providerの登録と定義)を参照してください。API側の`credentialConnection`は入口認証とは別の下流接続契約です。

## 操作ごとのモデル候補

新しいモデルを追加するときは、まず Foundry の配備先と配備名を確認します。Responses の候補は、言語用 Foundry の実際の配備から取得します。下表のほかの操作では、対象の Foundry アカウントで稼働中の配備と候補を照合し、一致した配備を Portal に掲載します。対応する配備がない場合は、該当する操作を Gateway の公開計画から外します。オフライン計画では、同じ環境の検証済み配備記録を使います。 [Foundryの配備候補](../../../apps/foundry/models.json) · [モデル能力表](../../../apps/foundry/model-capabilities.json) · [API別の定義](../../../apps/api-gateway/apis/)

| 対象操作 | 候補の取得元と追加方法 |
| --- | --- |
| Responses、Codex 用モデル一覧 | 言語用 Foundry に配備し、[Responses の候補を同期](foundry-model-catalog.md#responsesの候補を同期する)する。掲載名には配備名を使う。 |
| Chat Completions、Realtime WebSocket | `model-capabilities.json` の `entries` に `modelId`、対応する `apiIds`・`operationIds`、出力上限と根拠を記載する。該当する項目の順に候補を生成する。 |
| OpenAI と Cohere の埋め込み | `model-capabilities.json` の `operationModels[API名][操作名]` に配備名を追加し、[Portal の要求設定](../../../apps/portal/lib/model-request-options.ts) に対応する次元を定義する。 |
| FLUX の画像生成・編集 | `model-capabilities.json` の `operationModels[API名][操作名]` に配備名を記載する。flex・pro それぞれの生成・編集を [4 つの公開操作](api-contracts.md#flux-2の生成編集) とし、転送先は各操作の `O.backendUrlTemplate` に固定する。 |
| OpenAI の画像生成・編集、ファイル文字起こし、Cohere Rerank、Microsoft Decision | `model-capabilities.json` の `operationModels[API名][操作名]` 配列に配備名を追加する。 |

例えば、Chat の候補は `entries` に `"apiIds": ["openai-inference-v1"]` と `"operationIds": ["chat-completions"]` を指定します。Chat の出力上限が未確認なら `"limitKind": "unverified"` と `"maxOutputTokens": null` を指定します。同じ配備の Responses 対応は Foundry が返す機能情報から判定します。

標準 API の JSON には `allowedModels` を記入しません。配備計画で使う候補一覧やモデルごとの出力上限は、APIM の実行設定や API 説明に含めません。公開済みの Chat と Responses は、候補にない配備名も同じ Foundry アカウントへ転送します。 [APIMでの呼び出しと掲載の手順](../../operations/apim.md#chatとresponsesでfoundryの配備を使う)

Portal の試用時に使うテキストの出力トークン項目名、画像の `quality`、埋め込み次元は [モデルごとの要求設定](../../../apps/portal/lib/model-request-options.ts) にまとめます。

標準の `POST /responses` と [Codex 用カタログ](../../../apps/api-gateway/policies/snippets/request/codex-models/README.md) の `GET /codex/models` は、候補が空でも同じ API で公開します。Broker は Portal と共通の候補から、要求されたクライアント版で使える配備名を `models[].slug` として返します。APIM は共通認証と利用枠を確認し、一覧の取得時に推論を実行しません。

## 操作制約（C）

| パラメタ名 | 公開サンプル値 | 意味 |
| --- | --- | --- |
| `C.kind` | 操作ごとの例 | registeredOperation/pathModel/bodyModel/textEmbeddings/rerank/statelessResponses/hostedAgentPost/a2aJsonRpc/realtimeCreate/realtimeHangup/liveCreate/pii/documentAnalysis/documentAnalysisStatus。 |
| `C.bodyFormat` | HTTP書込はjson、GET等はnone | 本文形式。native protocolはnone。 |
| `C.requestBodySizeCheck` | 未指定／`actual`、非JSONの指定操作は`declared` | 共有部品のサイズ確認方法。`actual`は申告・実サイズ、`declared`は申告サイズだけを確認する。`declared`はbinary／multipart／textに限定する。標準のSTT・転記・OpenAI 画像編集・TTSが指定し、TTSは専用SSML部品で実サイズも確認する。 |
| `C.maxRequestBytes` | 通常AIは524288000 | APIM Classicの500 MiBバッファー枠。文書は500000000、PIIは1000000。提供元の制約が先に適用される場合がある。管理対象AI以外は既定WAFの容量とも整合させる。 |
| `C.contentTypes` | 必要な操作だけ設定 | 許可するmedia type。binary/multipart/textで必須。 |
| `C.parameter` | pathModel例だけ指定 | モデル名を持つURL変数。 |
| `C.maxOutputTokens` | Realtime 作成用に能力表から取得 | 初期設定の検証に使う上限。`initialOutputTokens` を省略した場合はこの値をセッション作成時に使う。 |
| `C.initialOutputTokens` | Realtime 作成時のみ | セッション作成時の出力トークン初期値。標準は 512。 |
| `C.allowedMethods` | A2A例だけ指定 | 許可JSON-RPC method。 |
| `C.integerLimits` | {}または操作例 | JSON整数項目の制約。 |
| `C.integerLimits.<項目>.minimum` | 操作例ごとに指定 | 整数下限。 |
| `C.integerLimits.<項目>.maximum` | 操作例ごとに指定 | 整数上限。 |
| `C.integerLimits.<項目>.required` | 省略→false | 当該JSON項目の必須化。 |
| `C.arrayLimits` | {}または操作例 | 配列件数上限。 |
| `C.stringChoices` | {}または操作例 | 文字列の許可値。 |
| `C.maxResponseBytes` | 文書は524288000 | 文書の上流結果と公開応答のbyte上限。 |
| `C.apiVersion` | 文書は2024-11-30 | 文書解析と状態確認の提供元API版。 |
| `C.modelVersion` | PIIの固定評価版 | PII処理版。モデル配備版とは別。 |
| `C.allowedLanguages` | PII例はja/en | PIIの許可言語。 |
| `C.allowedWarningCodes` | [] | 許容PII warning。 |
| `C.model` | 操作ごとに指定 | Realtime・Live の固定モデル。 |
| `C.sessionTtlSeconds` | Realtime例は600 | セッション有効秒。 |
| `C.publicCallPath` | Realtime公開パス例 | 通話制御APIの公開パス。 |

`textEmbeddings` は OpenAI `POST /embeddings` と Cohere `POST /embed` に使います。Portal では配備名ごとに次元の既定値 `default`、上限 `maximum`、必要に応じて選択肢 `allowed` を設定します。APIM は要求のサイズを確認し、入力形式と次元の判定を提供元に委ねます。

`rerank` は Foundry の JSON `POST /rerank` 用です。検索文、文書の内容と件数、任意の `top_n` の適否は提供元が判定します。APIM は本文を切り詰めたり返却件数を補正したりしません。

標準 API と追加 API の共通処理では、APIM が照合した操作 ID で `operationConstraints` から制約を取得します。設定選択のための本文読取りは行いません。Chat、Responses、画像生成と FLUX 編集では、本文の `model` はそのまま上流へ送ります。配備名の必須・型・利用可否は提供元が判定します。

操作ごとに本文上限 `C.maxRequestBytes` を指定します。FLUX は公開パスによって転送先が決まり、本文の値によって切り替わることはありません。監査の `operationId` は公開操作、`targetModel` は要求で指定した配備名を表します。

GatewayのAI専用WAFは、指定9用途で本文検査を無効にし、それ以外の通常AI入力では先頭2000 KiBを検査します。いずれもPreventionを維持し、WAFでのサイズ強制は解除します。認証・管理系は既存のサイズ強制を維持します。文書は開始POSTの202受付後に署名チケット付きGETで結果を取得します。[WAFの範囲](../../testing/waf-compatibility.md#受付容量と検査範囲)・[文書解析](document-analysis.md)

接続先が異なる操作には`operations[].backendOverride`を指定できます。指定できるのは`backendService`・`backendUrl`・`backendAudience`・`backendAuthentication`・`backendHeaders`で、省略値はAPI既定を継承します。下流URLは固定の登録値だけを使います。secretを使う認証のoperation overrideは扱わず、API既定に設定します。公開prefixと下流のパス（例`/rest`）は別に管理します。

## MCP・WebSocket・本人接続

| パラメタ名 | 公開サンプル値 | 意味 |
| --- | --- | --- |
| `A.mcp.name` | PII MCP例 | RESTから生成するMCP識別名。 |
| `A.mcp.displayName` | PII MCP例 | MCP表示名。 |
| `A.mcp.path` | tools/pii-v1-mcp | 生成MCPの公開パス。 |
| `A.mcp.operationNames` | pii_redact_text | MCPで公開するREST操作。 |
| `A.mcpProxy.transport` | 方式別streamable/sse | 既存MCPのtransport。 |
| `A.mcpProxy.endpoints` | 方式別endpoint例 | 転送先endpoint配列。 |
| `A.mcpProxy.endpoints[].name` | message、旧方式はsseも | endpointの役割。 |
| `A.mcpProxy.endpoints[].uriTemplate` | 相対パス例 | 下流MCPパス。 |
| `A.websocket.defaultModel` | Realtime WebSocket の候補から選択 | 公開クエリの `model` を省略した場合の配備名。指定した配備が見送られた場合は、配備済みの候補のうち能力表で最初のものを使う。 |
| `A.websocket.queryParameters` | 固定クエリ | 上流へ渡す固定値。動的にモデルを選ぶ場合は `model` をここに指定せず、`defaultModel` を設定する。秘密や動的宛先は不可。 |
| `A.websocket.queryParameters.api-version` | 固定API版の例 | 上流API版。 |
| `A.websocket.queryParameters.model` | モデル例 | 上流モデル。 |
| `A.websocket.queryParameters.language` | 言語例 | 言語。 |
| `A.websocket.queryParameters.voice` | voice例 | 音声voice。 |
| `A.websocket.realtimeObserver.sessionTtlSeconds` | 600 | Realtime監視/制御の有効秒。 |
| `A.websocket.realtimeObserver.publicCallPath` | Realtime公開パス例 | 対応する通話制御パス。 |
| `A.credentialConnection.mode` | `personal`／`service` | 本人接続セッションか、管理者が固定したサービス接続を選ぶ。 |
| `A.credentialConnection.providerName` | Graph本人接続例 | OAuth provider名。 |
| `A.credentialConnection.connectionName` | service方式だけ設定 | providerに事前登録した固定サービス接続名。 |
| `A.credentialConnection.enabled` | 記入例はtrue | falseは利用拒否。匿名接続へ切替しない。 |

`A.mcpProxy.endpoints`はAPI正本では配列です。Azureへの送信時だけ、Streamable HTTPは`mcp`、旧SSEは`sse`（GET）と`messages`（POST）をキーにした辞書へ変換し、作成済みbackendを`backendId`で関連付けます。利用者が設定する接続先パスはこの変換で変更しません。配備の受理と、各transportの実接続・tool実行は別に確認します。
