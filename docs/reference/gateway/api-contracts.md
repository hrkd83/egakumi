# GatewayのAPI・Operation定義

初期候補38モデルとPII・Graph・文書解析を提供する**標準19 APIの登録定義**を説明する。API の経路は API 別 JSON、初期配備候補は Foundry のモデル設定、Responses の掲載候補は言語用 Foundry の実際の配備から取得する。初回は `azd up` で共通基盤を構築し、Foundry の個別配備と Entra 登録が完了してから、[第15章](../../setup/15-deploy-gateway.md#pii-relay)で PII 専用中継と Gateway を順に配備し、第16章で Portal を配備する。登録後の実通信・受入判定は2つのテスト仕様書で記録する。 [API別JSON](../../../apps/api-gateway/apis/) · [モデル能力表](../../../apps/foundry/model-capabilities.json) · [モデル設定](../../../apps/foundry/models.json) · [APIMポリシー一覧](apim-policy-catalog.md)

入口認可と本人接続の分担は[Gatewayの認証と購読キー](../identity/gateway-authentication.md)を参照する。標準19 APIの接続にはOAuthを推奨する。購読キーを提示した要求は、Bearerの併送時もAPIMの購読で検証する。

## 現在の公開定義

標準構成では、Responses と Codex 用モデル一覧の経路を配備状況にかかわらず公開する。Chat や画像生成などは Foundry の個別配備で確認したモデルに対応する操作を公開する。Responses、Chat Completions、対象の画像生成は、マスキングを省略する場合も [PII 専用中継](apim-policy-catalog.md#生成aiの入力に対するpiiマスキング)を経由する。PII・Graph・Document Analysis など独立したサービスの API は引き続き公開する。Graphの本人情報は1つのAPIで取得する。BearerはOBO、購読キーはCredential Manager本人接続を使う。文書解析はモデル配備とは別のFoundryサービスを使う。 [Foundry の配備候補と SKU 選定](../configuration/capacity/foundry.md)

| 数える対象 | 定義数 |
|---|---:|
| HTTP API | 13 |
| HTTP Operation（method＋route） | 23 |
| WebSocket API | 6 |
| API登録定義の合計 | **19** |
| 操作定義で扱う初期配備モデル | **38** |

上表はリポジトリの標準API定義の件数である。Azureに登録済みの件数とは区別する。WebSocketの`invoke`／`onHandshake`は接続時の代表操作として扱い、HTTP Operationの件数には含めない。PII生成MCPと、採用時のCM補助API2個は別計上する。

[Responses WebSocket](../architecture/responses-websocket-and-pii.md) は個別配備する内部 API を使用し、標準定義の件数には含めない。有効時は公開パス `/models/openai/v1/responses` の GET と Upgrade を監査中継が振り分ける。同じパスの POST は HTTP/SSE を使う。`store=false` を共通とし、`previous_response_id` は同一 WebSocket 接続で直前に成功した応答に限り許可する。

Live会話・リアルタイム文字起こしの3 APIは、Microsoft公式のAzure用接続先に対応する。公開前に、実環境の上流URL・MI権限・ネットワーク到達と音声イベントの受入を確認する。

## APIとOperationの分類思想

APIは引き続き、**公開契約 × 公開major version × 通信方式 × 権限の意味**で分割する。

| 階層 | 何を区別するか | 例 |
|---|---|---|
| API | 要求・応答・認証境界・通信方式としてまとまった公開契約 | OpenAI互換推論、Cohere、FLUX、Realtime WebSocket |
| Operation | HTTPメソッドとルートで表す操作 | Chat Completions、Responses、画像生成、画像編集 |
| 操作設定 | APIMが操作IDで選ぶ入力条件と転送方法 | 本文サイズの上限、FLUX の固定上流 URI |
| モデル配備 | 実行する配備名・選んだ版・SKU・容量 | `gpt-6.1-sol`、`DeepSeek-V4-Pro`、`FLUX.2-pro` |
| Product | 認証経路ごとにAPIをまとめる製品 | OAuth用の `core-entra-model-users`、手動発行の購読用の `released-apis` |

OpenAI互換のChat要求は、既存の`openai-inference-v1`へまとめる。このAPI名のOpenAIは公開プロトコルを表す。公開済みのChat／Responsesには、同じFoundryアカウントで配備済みの、その操作に対応するモデルの配備名を渡せる。Portal の Chat 候補を増やすときは、モデル能力表の `entries` に配備名と対応する操作を追加する。Responses の候補は [Foundry から同期](foundry-model-catalog.md#responsesの候補を同期する)する。APIM の API 説明には、掲載候補の一覧やモデルごとの出力上限を載せない。 [AzureのOpenAI互換v1 API](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle)

同じ転送先と入力条件を使える場合は操作を共用する。FLUX 2 のように上流のパスが異なる場合は、公開操作ごとに転送先を固定する。独立した会話セッション契約を持つLiveとRealtimeは、APIを分ける。WebSocket内のイベントは、その接続契約のメッセージとして管理する。

```mermaid
flowchart TD
    API[OpenAI互換推論 API] --> Chat[Chat Completions Operation]
    API --> Responses[Responses Operation]
    API --> Catalog[Codex 用モデル一覧]
    Catalog --> Broker[同期した Responses 候補をクライアント版に応じて返す]
    Chat --> Settings[操作IDで入力条件を選択]
    Responses --> Settings
    Settings --> Models[指定した配備名でFoundryを呼び出す]
```

## 標準API一覧

完成URLは`scheme://gateway.example.com`＋URLプレフィックス＋Operationのサフィックス。HTTPは`https`、WebSocketは`wss`を使う。表のprefixは先頭`/`付きで示すが、API定義JSONの `path`には先頭`/`を付けない。`v1`はGatewayの公開契約版であり、上流API版・モデル版は接続定義で管理する。

### HTTP API：13件・23 Operation

| # | API識別子 | URLプレフィックス | Operation：method＋サフィックス | 主な契約 |
|---|---|---|---|---|
| 1 | `openai-inference-v1` | `/models/openai/v1` | `chat-completions`：`POST /chat/completions`<br>`responses-create`：`POST /responses`<br>`codex-models`：`GET /codex/models` | ChatはDeepSeek・Mistral・Grok・Routerにも対応。[Codex 用カタログ](../../../apps/api-gateway/policies/snippets/request/codex-models/README.md) は推論要求を送らずに一覧を返す |
| 2 | `openai-embeddings-v1` | `/models/openai-embeddings/v1` | `embeddings`：`POST /embeddings` | OpenAI埋め込み2モデルを維持 |
| 3 | `cohere-inference-v1` | `/models/cohere/v1` | `cohere-embeddings`：`POST /embed`<br>`rerank`：`POST /rerank` | Embed V5 と Rerank V4.0／V5 を配備名で選ぶ |
| 4 | `openai-images-v1` | `/models/openai-images/v1` | `image-generate`：`POST /generations`<br>`image-edit`：`POST /deployments/{deployment}/edits` | GPT Imageは生成5モデル・編集3モデルに対応 |
| 5 | `blackforest-images-v1` | `/models/blackforestlabs/v1` | `flux2-flex-generate`：`POST /flux-2-flex/generations`<br>`flux2-pro-generate`：`POST /flux-2-pro/generations`<br>`flux2-flex-edit`：`POST /flux-2-flex/edits`<br>`flux2-pro-edit`：`POST /flux-2-pro/edits` | [各操作の固定転送先](#flux-2の生成編集)を使い、生成のみ `prompt` をマスク対象とする |
| 6 | `azure-speech-v1` | `/models/azure-speech/v1` | `tts`：`POST /synthesize`<br>`stt`：`POST /recognize` | SpeechのSSML読み上げ・WAV認識を維持 |
| 7 | `openai-audio-v1` | `/models/openai-audio/v1` | `audio-transcriptions`：`POST /deployments/{deployment}/transcriptions` | ファイル文字起こしに`gpt-transcribe`を使用 |
| 8 | `microsoft-decision-v1` | `/models/microsoft-decision/v1` | `systemone`：`POST /systemone` | `decision-1.1`の判断API |
| 9 | `openai-realtime-control-v1` | `/models/openai-realtime/v1` | `realtime-create`：`POST /calls`<br>`realtime-hangup`：`POST /calls/{callId}/hangup` | RealtimeのWebRTC接続準備・終了と所有者照合を維持 |
| 10 | **`openai-live-control-v1`** | **`/models/openai-live/v1`** | **`live-create`：`POST /sessions`** | **GPT-LiveのWebRTCセッション作成** |
| 11 | `pii-v1` | `/tools/pii/v1` | `pii_redact_text`：`POST /redact` | Azure LanguageのPII処理を維持 |
| 12 | `graph-profile-v1` | `/tools/graph/v1` | `graph_profile_self`：`GET /me` | 本人のGraph属性を取得。BearerはOBO、購読キーはCM |
| 13 | `document-analysis-v1` | `/tools/documents/v1` | `analyze_document`：`POST /analyze?model=...`<br>`get_document_operation`：`GET /operations/{operationId}` | PDF・画像から文字、レイアウト、表を抽出。受付後に状態と結果を取得 |

`{deployment}`・`{callId}`はURL変数。HTTPの通常応答とSSEは同じOperationの応答方式として扱う。

### WebSocket API：6件

| # | API識別子 | 接続先プレフィックス | セッション・モデル | 主な契約 |
|---|---|---|---|---|
| 1 | `openai-realtime-ws-v1` | `/models/openai-realtime/v1/ws` | Realtime通常／mini | 現行のmodelクエリー選択を維持 |
| 2 | `openai-realtime-observer-v1` | `/models/openai-realtime/v1/observer` | 所有するRealtime callのsideband | 所有者ticketとcall IDの照合を維持 |
| 3 | `azure-voice-live-ws-v1` | `/models/voice-live/v1/ws` | Azure Speech Voice Live | サービス固有の接続定義を維持 |
| 4 | `azure-voice-live-webrtc-v1` | `/models/voice-live/v1/webrtc` | Voice LiveのWebRTC制御 | 通常WSSと異なる制御用接続を維持 |
| 5 | **`openai-live-ws-v1`** | **`/models/openai-live/v1/ws`** | **`gpt-live-1`のLiveセッション** | **Live固有の開始・終了・音声イベントを扱う** |
| 6 | **`openai-transcription-ws-v1`** | **`/models/openai-transcription/v1/ws`** | **`gpt-live-transcribe`の文字起こしセッション** | **認識途中・確定テキストを返す** |

接続先はprefix自体である。APIMの`onHandshake`はこの接続時に実行され、音声・認識・終了イベントは接続後のメッセージとなる。

### Live・文字起こしAPIの完成URL

| API | method／方式 | 完成URL |
|---|---|---|
| `openai-live-control-v1` | POST | `https://gateway.example.com/models/openai-live/v1/sessions` |
| `openai-live-ws-v1` | WebSocket | `wss://gateway.example.com/models/openai-live/v1/ws` |
| `openai-transcription-ws-v1` | WebSocket | `wss://gateway.example.com/models/openai-transcription/v1/ws` |

## 初期38モデルとAPI・Operationの対応

表のモデル名は初期候補の配備名を表す。Responses への対応は言語用 Foundry の実際の配備から取得するため、この表の対象外とする。初期配備の版・SKU・容量は、環境の `state/foundry-deployment.json` で確認する。 [モデル候補一覧](foundry-model-catalog.md#初回配備する38モデル) · [配備容量の変更手順](../../operations/foundry.md#容量だけを変更する)

| # | 配備名 | API識別子 | 操作・選択方法 |
|---|---|---|---|
| 1 | `gpt-6.3-astra` | `openai-inference-v1` | Chat。出力上限は未確認 |
| 2 | `gpt-6.2-astra` | `openai-inference-v1` | Chat。出力上限は未確認 |
| 3 | `gpt-6.2-sol` | `openai-inference-v1` | Chat。出力上限は未確認 |
| 4 | `gpt-6.1-sol` | `openai-inference-v1` | Chat。既存のvision／pdfも使用 |
| 5 | `gpt-6.1-terra` | `openai-inference-v1` | Chat。出力上限は未確認 |
| 6 | `gpt-6-astra` | `openai-inference-v1` | Chat |
| 7 | `gpt-6-sol` | `openai-inference-v1` | Chat |
| 8 | `gpt-6-luna` | `openai-inference-v1` | Chat |
| 9 | `gpt-5.6-sol` | `openai-inference-v1` | Chat |
| 10 | `gpt-5.6-terra` | `openai-inference-v1` | Chat |
| 11 | `gpt-5.6-luna` | `openai-inference-v1` | Chat |
| 12 | `gpt-5.5` | `openai-inference-v1` | Chat。出力上限は未確認 |
| 13 | `DeepSeek-V4-Flash` | `openai-inference-v1` | Chatのモデル別出力項目`max_tokens` |
| 14 | `DeepSeek-V4-Pro` | `openai-inference-v1` | Chatのモデル別出力項目`max_tokens` |
| 15 | `Mistral-Large-3` | `openai-inference-v1` | Chatのモデル別出力項目`max_tokens` |
| 16 | `grok-4.7` | `openai-inference-v1` | Chatのモデル別出力項目`max_tokens` |
| 17 | `gpt-live-1` | `openai-live-control-v1`・`openai-live-ws-v1` | Liveセッション作成／接続 |
| 18 | `gpt-realtime-2.1` | `openai-realtime-control-v1`・`openai-realtime-ws-v1`・`openai-realtime-observer-v1` | WebRTC制御／WSS／sideband |
| 19 | `gpt-realtime-2.1-mini` | `openai-realtime-ws-v1` | WSSのmodelクエリー選択 |
| 20 | `gpt-live-transcribe` | `openai-transcription-ws-v1` | 認識途中／確定テキスト |
| 21 | `gpt-transcribe` | `openai-audio-v1` | ファイル文字起こし |
| 22 | `gpt-image-2.6-flare` | `openai-images-v1` | 画像生成 |
| 23 | `gpt-image-2.6-sunburst` | `openai-images-v1` | 画像生成 |
| 24 | `gpt-image-2.5-flare` | `openai-images-v1` | 画像生成／編集 |
| 25 | `gpt-image-2.5-sunburst` | `openai-images-v1` | 画像生成／編集 |
| 26 | `gpt-image-2` | `openai-images-v1` | 画像生成／編集 |
| 27 | `FLUX.2-flex` | `blackforest-images-v1` | flex用の生成・編集操作 |
| 28 | `FLUX.2-pro` | `blackforest-images-v1` | pro用の生成・編集操作 |
| 29 | `Cohere-Embed-V5-Fast` | `cohere-inference-v1` | cohere-embeddings |
| 30 | `Cohere-Embed-V5-Pro` | `cohere-inference-v1` | cohere-embeddings |
| 31 | `text-embedding-3-large` | `openai-embeddings-v1` | embeddings |
| 32 | `text-embedding-3-small` | `openai-embeddings-v1` | embeddings |
| 33 | `Cohere-rerank-v5-fast` | `cohere-inference-v1` | rerankのモデル選択 |
| 34 | `Cohere-rerank-v5-pro` | `cohere-inference-v1` | rerankのモデル選択 |
| 35 | `Cohere-rerank-v4.0-fast` | `cohere-inference-v1` | rerankのモデル選択 |
| 36 | `Cohere-rerank-v4.0-pro` | `cohere-inference-v1` | rerankのモデル選択 |
| 37 | `model-router` | `openai-inference-v1` | Chat、出力上限は提供元が決定 |
| 38 | `decision-1.1` | `microsoft-decision-v1` | systemone。提供モデル名は`Microsoft-Decision-1.1`（GA） |

操作ごとに対応候補を配備記録と照合する。音声セッションでは、対応モデルと接続方法を各 API の契約で確認する。 [操作ごとのモデル候補](api-definitions.md#操作ごとのモデル候補)

## 操作の制約と転送先

### Chat・Responsesの配備名と出力上限

APIM は操作 ID で本文上限 `maxRequestBytes` を選ぶ。設定の選択時に本文は読まない。クライアントが指定した `model` をそのまま転送し、必須・型・配備の有無は提供元が判定する。標準 API と追加 API に同じ仕組みを使う。

監査では `operationId` で呼び出した操作を、`targetModel` で要求に指定された配備名を確認する。実行結果は提供元の応答や記録と照合する。

| Operation | 対象 | Portal の出力トークン項目・上限 |
|---|---|---|
| chat-completions | OpenAIモデル | `max_completion_tokens`、確認済みモデルは 128,000。未確認のモデルは `null` |
| chat-completions | DeepSeek・Mistral・Grok | `max_tokens`、DeepSeek 384,000／Grok 500,000。Mistralは未確認 |
| chat-completions | Model Router | 振り分け先で変わるため自動値 |
| responses-create | Foundry で Responses 対応を確認した配備 | `max_output_tokens`。現行の同期処理では出力上限を取得しない |

Chat のモデルごとの出力上限と根拠は [Foundry のモデル能力表](../../../apps/foundry/model-capabilities.json) に記載する。Responses の同期対象は配備名・基底モデル名・版で、出力上限の項目は含めない。出力トークン項目名、画像の `quality`、埋め込みの次元は [Portal の要求設定](../../../apps/portal/lib/model-request-options.ts) で管理する。これらの表示・試用情報は APIM の実行設定に含めない。実際に出力できる量は入力とコンテキスト残量によっても変わる。

モデルごとに受け付ける推論設定・出力トークン項目・ストリーミング形式を操作ごとに確認する。カタログ掲載後は短い合成入力で推論も確認する。

Router は Chat から呼び出せる。Foundry で Responses 対応の配備は、ほかのモデルと同じ条件で Responses の一覧にも載る。どちらも `model` に Router の配備名を指定する。候補モデルとルーティング方針は Foundry の Router 設定で管理する。APIM は要求した配備名を監査し、実際の選択先は Foundry 側の記録や応答で確認する。[Azure Model Router](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/model-router)

### FLUX 2の生成・編集

公開パスの共通部分は `/models/blackforestlabs/v1`。クライアントは使う操作の URL と、対応する配備名を本文の `model` に指定する。APIM は[操作定義](../../../apps/api-gateway/apis/blackforest-images-v1.json)の `backendUrlTemplate` に従う。本文の `model` を変えても転送先は変わらない。

| 公開操作のサフィックス | 本文の `model` の例 | Foundry の転送先 | PII マスク対象 |
|---|---|---|---|
| `POST /flux-2-flex/generations` | `FLUX.2-flex` | `/providers/blackforestlabs/v1/flux-2-flex?api-version=preview` | `prompt` |
| `POST /flux-2-pro/generations` | `FLUX.2-pro` | `/providers/blackforestlabs/v1/flux-2-pro?api-version=preview` | `prompt` |
| `POST /flux-2-flex/edits` | `FLUX.2-flex` | `/providers/blackforestlabs/v1/flux-2-flex?api-version=preview` | 対象外 |
| `POST /flux-2-pro/edits` | `FLUX.2-pro` | `/providers/blackforestlabs/v1/flux-2-pro?api-version=preview` | 対象外 |

Foundry は生成と編集で同じ URL を使い、編集時に参照画像を受け取る。Gateway では生成・編集の公開操作を分け、PII マスクの適用と監査を操作ごとに扱う。監査の操作 ID はクライアントが選んだ経路を示す。各モデルが受け付けるパラメーターは [Azure の FLUX 仕様](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-flux) を参照する。既存の共通パスから切り替える場合は [FLUX 2 の移行手順](../../operations/apim.md#flux-2の公開パスを移行する) を確認する。

### Embedding・Rerank・画像・Decision

- OpenAI Embeddingは`input`、Cohere Embed V5は`texts`・`input_type`を使う。Cohere Embed V5 Fast／Proの既定値は2,048次元で、256、512、768、1024、1536、2048次元を選べる。 [Cohereのモデル仕様](https://docs.cohere.com/docs/cohere-embed)
- Cohere RerankのV4.0、V5のfast／proは共通の`rerank` Operationで選ぶ。既存の埋め込みモデルからCohere Embed V5へ切り替える場合は、索引内の文書と検索クエリに同じモデル・次元を使う。 [埋め込みモデルの移行](https://learn.microsoft.com/en-us/azure/search/vector-search-how-to-migrate-embedding-models)
- GPT Imageの生成は5モデルから本文の`model`で選ぶ。編集では2.5のFlareとSunburst、および`gpt-image-2`をURLの`{deployment}`で選ぶ。2.6の編集は既存の配備名付きAzureエンドポイントでの動作確認が残る。
- Decision は配備名 `decision-1.1` を指定して `systemone` 操作を呼び、`state`・型付き質問と結果の契約を維持する。

## 音声APIを分ける根拠と公開条件

| 契約 | モデル・サービス | 要求とイベントの特徴 | APIMでの分類 |
|---|---|---|---|
| ファイル文字起こし | `gpt-transcribe` | 音声ファイルをTranscriptions APIへ送る | 既存HTTP Operation |
| Realtime会話 | `gpt-realtime-2.1`系 | 会話セッション、WebRTCのcall制御、Realtimeイベント | 既存HTTP制御／WSS／Observer |
| Live会話 | `gpt-live-1` | Liveセッション、`session.start`・`session.close`などLive固有のイベント | HTTP制御＋WSS |
| リアルタイム文字起こし | `gpt-live-transcribe` | transcriptionセッションで認識途中と確定テキストを返す | WSS |
| Speech TTS／STT | Azure Speech | SSMLの読み上げ／WAVの認識 | 既存Speech APIの2 Operation |
| Voice Live | Azure Speech Voice Live | サービス固有の音声会話・WebRTC制御 | 既存の2接続契約 |

OpenAI公式では、LiveのWebRTC作成は`POST /v1/live/sessions`、WebSocketは同パスへ接続後に`session.start`でモデル等を指定する。音声ストリームの終了は`session.close`イベントとして扱う。これに合わせ、Live制御APIのHTTP Operationはセッション作成の1件とする。[LiveのWebRTC](https://developers.openai.com/api/docs/guides/voice-webrtc?api=live)、[LiveのWebSocket](https://developers.openai.com/api/docs/guides/voice-websockets?api=live)

OpenAI公式のリアルタイム文字起こしは、transcription用の接続意図を指定して接続し、`session.update`で文字起こしモデルを設定する。会話用WSSと、開始設定・返却イベントの契約を分ける。[Realtime transcription](https://developers.openai.com/api/docs/guides/realtime-transcription)、[ファイル文字起こし](https://developers.openai.com/api/docs/guides/speech-to-text)

### Azure接続定義と公開前の受入

| API | Azure側の接続先 | モデルの設定箇所 |
|---|---|---|
| Live WebRTC制御 | `POST https://<resource>.openai.azure.com/openai/v1/live/sessions` | Operationの固定配備名から`session.model`を生成 |
| Live WSS | `wss://<resource>.openai.azure.com/openai/v1/live/sessions` | クライアントの`session.start.session.model` |
| 文字起こしWSS | `wss://<resource>.openai.azure.com/openai/v1/realtime?intent=transcription` | `session.update.session.audio.input.transcription.model` |

Live WSSのURLは公開bindingの`LIVE_WS_BASE_URL`、文字起こしWSSは`TRANSCRIPTION_WS_BASE_URL`へ指定する。後者の`intent`は`websocket.queryParameters`からポリシーが固定設定するため、bindingのURLにはqueryを付けない。これらのv1接続先はAPI版queryを付けない。[Azure Live WSS](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live)、[Azure Live WebRTC](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live-webrtc)、[Azure文字起こしWSS](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio-websockets#transcribe-audio-in-real-time)

Live WebRTCの公開入力は`{sdp,instructions?,voice?}`。ポリシーが固定モデル・`delegation.type=client`・`transport.type=webrtc`を組み立て、上流の応答を`{sessionId,sdp}`へ整える。初期voiceは`marin`。本文はAPIM Classicの500 MiB枠、SDP・instructionsは型と提供元の契約を検証し、独自の小さい文字数上限は設けない。

WSSの`websocket.session.models`は、クライアントとカタログが参照するモデル契約である。APIMはhandshakeの購読キー・接続先・固定query・回数上限を検査する。接続後のmodel指定・音声frame・セッション設定は、クライアント実装と上流サービスで検査する。WSS接続時の監査は接続と主体を記録し、frame内の実モデルや音声利用量はサービス側の記録と照合する。[APIMのWebSocketポリシー境界](https://learn.microsoft.com/en-us/azure/api-management/websocket-api)

実環境ではMIのRBAC・audience、Private Endpointへの到達、Liveの`session.started`→音声／transcript→`session.closed`、文字起こしの途中／確定イベントを受入する。WebRTCメディアは端末とサービスのICE経路を確認し、WSS接続確認と別に試験する。

TTSはaudioのAzure Speech、テキストPII分析はlanguageのAzure Languageを使う。標準APIの `document-analysis-v1` は、専用のDocument Intelligenceリソースを使う。開始POSTは202を返し、同じ認証主体と署名チケットによる状態GETで処理状況・完了結果を取得する。Portalはこの照会と再開を扱う。 [文書解析の契約](document-analysis.md) · [モデルと専用サービスの区分](foundry-model-catalog.md#モデル配備とazureの専用サービス)

## 認証・Product・テナントの扱い

| 場所 | 担当する設定・検証 |
|---|---|
| 初期構築 | 購読キーヘッダー、入口経路、Realtime署名鍵等の名前付きの値とCM providerを設定 |
| API登録時の共通ポリシー | EntraのBearerまたはAPIM購読キーと購読ID、信頼した入口経路、要求ID |
| API・Operation・モデル設定 | 共通のキー／Bearer認証、操作・モデル・本文形式・サイズ・固定転送先。CMの接続セッション検査は必要なAPIで設定 |
| セッション制御 | 検証済みの呼出主体とsession／callの所有関係、ticketの署名・期限 |
| バックエンド | サービスごとのマネージドID・audience・接続先、CMの委任設定 |

API登録処理が全体ポリシーのXMLとETagを確認し、API登録の成功後に共通認可を適用する。標準のOAuthには購読不要の製品を使う。キーが必要な場合だけ管理者が[AzureポータルのAPIMで `Released APIs` の購読を作成](../../operations/access-and-keys.md)する。本人接続APIは、購読とCMセッションの所有者・接続・期限を照合する。

購読キーでGraphなどのCMを使うAPIを呼ぶ場合は、セッション未指定・期限切れ・CM再認証時にHTTP 409 `ConnectionRequired`と認証URL・完了確認用の情報を返す。基盤がMicrosoft認証・CM・SQLを担当し、呼び出しアプリはURL表示・完了確認・利用者ごとのセッション保存・元要求の1回再実行を行う。BearerによるGraph APIはOBOを使う。[本人接続の利用手順](../identity/credential-manager-login.md)

`tenantId`はAzure配置・Key Vault・RBAC・構築用認証と、GatewayおよびCMの本人認証に共通のテナントとして扱う。CMは購読ID・provider・確認済み本人・期限に結び付けた接続セッションを参照する。BFFはログイン利用者と保存セッションを対応付ける。[Entraの準備](../../setup/04-params.md#azureとentraのテナント指定)

すべてのXMLポリシーに、各処理の目的・入力・適用条件・失敗時の応答が分かる日本語コメントを付ける。

## MCPの呼び出しと本人接続

PIIから生成するMCPは、PIIのREST APIと同じくOAuthのBearerトークンで利用します。例外として `Released APIs` の購読キーも利用できます。サーバー側のMCP SDKで選択した認証情報をHTTPヘッダーへ付け、`initialize → tools/list → tools/call` を実行します。

PIIの`tools/call`は、型・必須項目・対応言語・追加項目・要求サイズを入口で検証します。不正な引数は実行せず、HTTP 400とJSON-RPCの`error.code=-32602`で返します。引数自体や本文の個人情報はエラーへ転記しません。

PIIの`maxRequestBytes=1000000`は、`text`・`language`をコンパクトJSONへ再直列化したUTF-8 byte数の上限です。JSONエスケープ等を考慮した解析前の受信枠はその6倍で、上流Language用の包みを付けた最終本文にも提供元の1,000,000 bytes上限を検査します。容量超過はHTTP 413・`PiiInputTooLarge`・`requestId`と`Cache-Control: no-store`、入力不正はHTTP 400・`PiiInvalidInput`です。MCPも`params.arguments`に同じ予算を適用します。文字列を正規化・切り詰めせず、Languageの5,120 Unicodeテキスト要素などのモデル制約は提供元で検証します。他の通常AI APIの本文上限設定はAPIM Classicのバッファー上限500 MiBに揃えます。音声認識・音声ファイルの文字起こし・OpenAI 画像編集は申告サイズだけを確認し、サイズ検査だけの全量読取りを省きます。音声合成も共有部品では申告サイズだけを確認し、専用の`core-speech-ssml-guard`が本文を一度読み、実サイズとSSML宣言を検査します。FLUX の生成・編集など、JSON 本文を読む操作では実サイズを検査します。[本文サイズ確認の方式](../gateway/apim-policy-catalog.md)を参照してください。

上記のPII入力エラー形式はAPIMまで到達した要求に適用します。壊れたJSONはApplication GatewayのWAFで先にHTTP 403となる場合があり、この場合はAPIMの`requestId`がないため、WAFの診断記録で拒否を確認します。

APIMのnative REST-backed MCPは、REST側の上流エラーを`content[].text`へ包み、HTTP 200・`isError:false`とする場合があります。クライアントはHTTP状態、JSON-RPCの`error`、`isError`だけで成功を確定せず、`structuredContent`または各`content[].text`のJSONが[PII成功スキーマ](../../../apps/api-gateway/schemas/pii.json)に一致することも検証してください。複数の結果が食い違う場合も失敗にします。Portalはこのスキーマ検証を行い、上流エラーをマスキング成功として表示しません。生成されたMCP応答ストリームを書き換える構成は採用していません。

外部MCP proxyで個人の下流認証が必要なら、`credentialConnection.mode=personal`を指定し、CM共通窓口で取得した接続セッションを追加します。MCPのtransport・セッションID・再接続規則と、Gatewayの本人接続セッションは区別します。[CM共通接続手順](../identity/credential-manager-login.md)

## API変更時の確認順

| 順序 | 対象 | 内容 |
|---|---|---|
| 1 | Azure／提供元の接続仕様 | 固定上流と音声契約を公式資料に照合。実環境のURL・権限・到達を確認 |
| 2 | `apps/api-gateway/apis/<API名>.json`・`apps/foundry/model-capabilities.json`・言語用 Foundry | API 定義で操作ごとの本文上限と転送先を確認する。候補は Chat などでは能力表、Responses では実際の配備から確認する。新規 API は定義ファイルを追加する |
| 3 | `infra/config/configuration.schema.json`・`scripts/deployment/helpers/configuration.py` | 操作の固定転送先とLive系入力・WSS設定の検査を確認 |
| 4 | `scripts/deployment/deploy_gateway.py` | 新しい接続定義の合成・検査・登録計画を生成 |
| 5 | `apps/api-gateway/api-publication.bicep`・`apps/api-gateway/policies/` | 操作ごとの転送先、Liveセッション制御、文字起こしWSSの登録・ポリシー生成を確認 |
| 6 | 接続クライアントの確認 | profileヘッダーなしのモデル選択と新しい音声イベントを扱うクライアントから受入 |
| 7 | ローカル試験・Azureでの受入 | 件数・モデル対応・権限・通常／SSE／音声の正常終端を確認し、APIMへ公開 |

`azd up`で共通基盤を準備し、第14章でFoundryモデルを配備する。Entra登録とモデル配備を確認してから、Gateway個別配備でDB・Brokerを準備し、API・Operation・バックエンド・Product・ポリシーを登録する。個別更新も同じ`deploy_gateway.py`を使う。 [Foundryモデルの個別配備](../../setup/14-deploy-foundry.md)

## 受入条件

動作の対象・手順・受入条件・結果は [動作テスト仕様書](../../testing/integration-tests.md)、資材・構築・再公開・撤去は [構築テスト仕様書](../../testing/construction-tests.md)で管理する。API・Operation・モデルの登録件数や公開成功だけを、業務APIの実通信の合格へ読み替えない。

## 補助APIの数え方

PII MCPは`pii-v1`の`pii_redact_text` から生成し、同じREST操作へ接続する。本人接続にはサインイン開始・状態照会・切断用のAPIと、ブラウザー用の起動・戻り先APIを追加する。これらの補助APIは19登録定義とは別に数える。

## 現行資材の参照先

- 初期候補38モデルの構成と、容量の決め方を確認する。 [Foundryのモデル設定](../../../apps/foundry/models.json) · [モデル一覧](foundry-model-catalog.md) · [Foundryの容量とクォータ](../configuration/capacity/foundry.md)
- 標準19 APIの配備定義：[apps/api-gateway/apis/](../../../apps/api-gateway/apis/)。1 API 1ファイルで、APIの名前とファイル名を一致させる。
- 現行の登録は `scripts/deployment/deploy_gateway.py`、設定検査は `scripts/deployment/helpers/configuration.py` を使用する。
- 公開の実装：`apps/api-gateway/api-publication.bicep`・`apps/api-gateway/policies/`。
- 本文の19 API一覧と38モデル対応表：登録内容の確認と受入試験に使用する。
- ポリシーの適用順・検査内容：[APIMポリシー一覧](apim-policy-catalog.md)。
