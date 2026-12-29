# Foundryの初期配備モデル

初期配備の候補は Foundry の `common.services.modelDeployments` で管理します。新規配備には対象リージョンで提供される `GlobalStandard` の最新 GA 版を使い、容量はクォータ残量と配備可能量から決めます。 [Foundryのモデル設定](../../../apps/foundry/models.json) · [SKU・版・容量の選定](../configuration/capacity/foundry.md)

## 初回配備する38モデル

`prod`・`stg`・`dev` は次の38モデルを共通の初回配備候補とする。対象リージョンで標準 SKU の GA 版があるモデルを配備する。下記の67モデルの調査一覧は採用検討用のカタログである。 [Foundryの容量とクォータ](../configuration/capacity/foundry.md)

| 分類 | プロバイダー | 初回配備候補 | 件数 |
|---|---|---|---:|
| チャット・推論 | OpenAI | `gpt-6.3-astra`、`gpt-6.2-astra`、`gpt-6.2-sol`、`gpt-6.1-sol`、`gpt-6.1-terra`、`gpt-6-astra`、`gpt-6-sol`、`gpt-6-luna`、`gpt-5.6-sol`、`gpt-5.6-terra`、`gpt-5.6-luna`、`gpt-5.5` | 12 |
| チャット・推論 | DeepSeek | `DeepSeek-V4-Flash`、`DeepSeek-V4-Pro` | 2 |
| チャット・推論 | Mistral AI | `Mistral-Large-3` | 1 |
| チャット・推論 | xAI | `grok-4.7` | 1 |
| 判断・意思決定 | Microsoft | `Microsoft-Decision-1.1`（配備名：`decision-1.1`） | 1 |
| リアルタイム音声対話 | OpenAI | `gpt-live-1`、`gpt-realtime-2.1`、`gpt-realtime-2.1-mini` | 3 |
| 音声認識・文字起こし | OpenAI | `gpt-live-transcribe`、`gpt-transcribe` | 2 |
| 画像生成・編集 | OpenAI | `gpt-image-2.6-flare`、`gpt-image-2.6-sunburst`、`gpt-image-2.5-flare`、`gpt-image-2.5-sunburst`、`gpt-image-2` | 5 |
| 画像生成・編集 | Black Forest Labs | `FLUX.2-flex`、`FLUX.2-pro` | 2 |
| 埋め込み | Cohere | `Cohere-Embed-V5-Fast`、`Cohere-Embed-V5-Pro` | 2 |
| 埋め込み | OpenAI | `text-embedding-3-large`、`text-embedding-3-small` | 2 |
| 検索結果の再ランキング | Cohere | `Cohere-rerank-v5-fast`、`Cohere-rerank-v5-pro`、`Cohere-rerank-v4.0-fast`、`Cohere-rerank-v4.0-pro` | 4 |
| モデルルーティング | Microsoft | `model-router` | 1 |
| **合計** | | | **38** |

初期配備の GPT、画像、埋め込み、Rerank は用途内で新しい世代を先に並べる。GPT の同世代では Astra、Sol、Terra、Luna の順とする。

Foundry での新規配備時には GA 版・クォータ・配備可能量を確認する。Chat や画像生成などは、[モデル能力表](../../../apps/foundry/model-capabilities.json) にある操作ごとの候補と、対象アカウントで稼働中の配備を照合し、Gateway の公開対象と Portal の掲載対象を決める。通常の反映では Azure から配備一覧を取得し、オフライン計画では保存済みの配備記録を使う。Chat の出力上限が未確認なら、能力表で `unverified`・`null` とする。

構築後の割当は、対象サブスクリプションの承認済みクォータに合わせて画面で調整する。 [配備容量の変更手順](../../operations/foundry.md#容量だけを変更する)

### Responsesの候補を同期する

言語用 Foundry アカウントの配備を Azure Resource Manager（ARM）から取得する。`properties.provisioningState` が `Succeeded` で、`properties.capabilities.responses` が有効な配備を選び、配備名・基底モデル名・版を一覧にする。初期配備の候補に含まれない手動配備も対象になる。現行の同期処理では、出力トークン上限を取得しない。

Gateway と Portal の配備時に、同じ条件で作成した一覧を Broker と Portal に渡す。一括配備では ARM から取得した一覧を両方に使う。カタログの取得要求ごとに ARM へ問い合わせる処理はない。

モデルの配備を追加・変更・削除した後は、`python3 -I -B scripts/operations/sync_responses_catalog.py --config <path>` で差分を確認し、`--execute` を付けて両方を同期する。同期元の候補が空の場合は既定で処理を停止する。意図的に空の一覧を配る場合は、同期コマンドに `--allow-empty`、Gateway・Portal の配備コマンドには `--allow-empty-responses` を指定する。[配備と同期の手順](../../operations/foundry.md#responsesの一覧を同期する)

Portal の Responses 選択欄と、[Codex の掲載モデル](../../operations/apim.md#codexの掲載モデルを確認する) を確認する。Codex 用の一覧では、Broker がクライアント版に応じて候補を絞り、配備名を `slug` として返す。APIM は候補が空でも推論と一覧取得の経路を公開する。推論要求の配備名をそのまま転送し、その配備で操作を実行できるかは Foundry が判定する。

### モデル配備後のAPI公開

`azd up` で4つの Foundry アカウントを準備する。第14章で、提供が確認できたモデルを各アカウントに配備する。Gateway 個別配備で確認済みモデルの API を公開し、続いて Portal を個別配備する。文書解析は `di-<stem>` が提供する事前構築済みモデルを呼ぶ。 [Foundryモデルの個別配備](../../setup/14-deploy-foundry.md) · [標準API一覧](api-contracts.md) · [リソースの配置](../configuration/capacity/foundry.md)
次のモデルは、それぞれ異なる公開契約で扱う。実環境への公開時は、モデル別の要求・応答と上流到達を受入する。

| 対象 | API登録時に確認する内容 |
|---|---|
| `DeepSeek-V4-Flash`・`DeepSeek-V4-Pro`・`Mistral-Large-3`・`grok-4.7` | 対応するChat APIのパス・パラメーター・認証と、モデル別の出力制限 |
| `gpt-live-1` | Live用の接続URL・セッション・イベント形式 |
| `gpt-live-transcribe` | リアルタイム文字起こしの接続URL・イベント形式 |
| `FLUX.2-flex`・`FLUX.2-pro` | [4つの公開パス](api-contracts.md#flux-2の生成編集)と固定転送先、要求の配備名、生成時の `prompt` マスク、参照画像を使う編集 |
| `model-router` | Chat の設定、対象配備の Responses 対応状況、ルーティング先の候補と選択方針 |

[API・Operation対応表](api-contracts.md#初期38モデルとapioperationの対応)と[組み込むポリシー](apim-policy-catalog.md)を参照する。

Routerの選択先はAzure側のRouter定義で管理する。

### テキスト生成の出力トークン入力範囲

Chat・Responses の出力トークン項目は省略できる。指定した項目名と値の適否は提供元が判定する。Portal の [要求設定](../../../apps/portal/lib/model-request-options.ts) では、Chat の上限はモデル能力表を参照する。Responses では同期した配備情報に上限が含まれないため、既定の要求から `max_output_tokens` を省略する。Portal で値を指定するときの下限は Chat Completions が 1、Responses が 16。推論に使用したトークンも出力枠に含まれるため、最小値では本文の生成前に `incomplete` となる場合がある。

テキスト・画像・PDFを含む通常AI要求の受付枠は、APIM Classicの技術上限500 MiB（524,288,000 bytes）です。JSONはBase64・prompt・構造、multipartは境界・付随項目も含みます。WAFの要求本文検査は[Gatewayの指定9用途](../../testing/waf-compatibility.md#受付容量と検査範囲)で無効です。その他の通常AI入力は先頭2000 KiBまで検査します。実際に利用できる容量・枚数・寸法・品質は提供元のモデル・API・料金プランにも従います。

画像・音声・文書の入力と出力は、各バックエンドの契約とGatewayの公開条件を確認する。 [APIMの制御](apim-policy-catalog.md) · [文書解析の非同期契約](document-analysis.md)
API例が扱うパス・要求形式は[初期モデルと公開API](api-contracts.md#初期38モデルとapioperationの対応)を参照する。

## モデル配備とAzureの専用サービス

Foundryは、生成AIモデルとSpeech・Languageなどの専用サービスを利用する基盤となる。
この一覧のモデルを`services.modelDeployments`へ登録する操作と、専用サービスのAPIを使う操作を分けて考える。

| 目的 | 利用するモデル・サービス | 入力 → 出力 | 初回構成での扱い |
|---|---|---|---|
| チャット・推論 | FoundryのGPT、DeepSeek、Mistral、Grokなど | 質問・会話 → 回答 | 選択したモデルを配備する |
| 音声での対話 | Foundryの`gpt-live-1`・`gpt-realtime-2.1`系 | 音声 → 応答音声・テキスト | 選択したモデルを配備し、対応する音声APIを使う |
| OpenAIによる文字起こし | Foundryの`gpt-transcribe`・`gpt-live-transcribe` | 音声ファイル・音声ストリーム → テキスト | ファイル用とリアルタイム用のモデル・APIを使い分ける |
| 音声認識・文字起こし | Azure SpeechのSpeech to text | 音声 → テキスト | Speech APIを使う。上記のOpenAIモデルと用途が重なるため、言語・精度・遅延・料金・APIの要件で選ぶ |
| 文章の読み上げ・TTS | Azure SpeechのText to speech | テキスト・SSML → 音声 | 標準のニューラル音声を使う。音声名・言語・話速などをリクエストで指定する |
| 音声会話アプリの構成 | Azure SpeechのVoice Live | 音声 → 認識・会話処理・音声応答 | Speech側の会話サービスとして接続先・対応モデルを設定する |
| PDF・帳票・画像の読取 | Azure Document IntelligenceのRead・Layout | 文書・画像 → 文字・表・文書構造 | documentのサービスAPIから `prebuilt-read`・`prebuilt-layout` を指定する |
| テキストPII検出・マスキング | Azure Language | テキスト → 個人情報の検出・マスキング結果 | GatewayのPII APIはlanguageの組み込み機能を使う |

### TTSはAzure Speechを使う

今回の標準TTSはAzure Speechとする。標準のニューラル音声はサービスが提供しており、
`gpt-4o-mini-tts`のモデル配備を用意せずに利用できる。SSMLでは発音・話速・間などを調整できる。
独自の音声を作るCustom Voiceや、独自の音声認識モデルを学習するCustom Speechには、それぞれ追加の準備がある。
標準音声の利用とカスタムモデルの配備は区別する。

基盤の`services.speechEnabled`は、APIMのマネージドIDへSpeech呼出権限を付ける設定である。
SpeechのAPI例にはSSML読み上げとWAV認識がある。Foundryに配備する音声モデルの選択は
`services.modelDeployments`で管理する。

`gpt-live-1`というモデル名と、Azure SpeechのVoice Liveというサービス名は別の接続契約を表す。
モデル名が似ていても、接続URL・認証・イベント形式は利用するAPIの仕様を確認する。
`gpt-live-transcribe`のリアルタイム文字起こしも、音声ファイルを送るTranscriptions APIとは別に接続仕様を確認する。

### Voice Liveの会話モデル

Voice Liveの通常WSSとWebRTC制御は、[公開bindings](../../../apps/api-gateway/public-bindings.json)で`gpt-6.1-sol`を選ぶ。Voice Liveが管理するモデルを使う。 [対応モデル表](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live)

通常WSSはAPI版`2026-04-10`、WebRTC制御の`/voice-live/realtime/calls`は`2026-01-01-preview`を使う。数値の`max_response_output_tokens`は1〜4,096、モデル最大を選ぶ場合は`"inf"`を送る。モデル仕様の出力最大128,000と、この数値指定の範囲を区別する。[通常WSSの仕様](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live-api-reference-2026-04-10)、[WebRTC制御の仕様](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live-webrtc)

Voice Liveの処理地域は、接続方式とモデルを選んだ上で確認する。 [公式の地域表](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/regions?tabs=voice-live) · [音声の受入試験](../../testing/integration-tests.md)

### OCRはAzure Document Intelligenceを使う

文書読取はAzure Document Intelligenceを使う。Readは印刷文字・手書き文字の抽出、
Layoutは文字に加えて表・文書構造の抽出を扱う。サービス内の事前構築済みモデルIDを指定して利用するため、
このカタログのMistral OCRモデルをFoundryへ配備する操作とは分けて管理する。

Gatewayの標準API定義には、Document Intelligence専用リソースを使う`document-analysis-v1`を含む。
`POST /tools/documents/v1/analyze?model=<PROVIDER_MODEL_ID>`へ原本または提供元のJSON入力を送り、202受付後に状態GETで文字・ページ・表などの解析結果を取得する。モデルの利用可否は提供元が判定する。Portalの試用ではReadとLayoutを選べる。 [入力上限・権限・配備と応答仕様](document-analysis.md)
Languageは、OCRで文字を抽出した後のテキスト分析にも利用できる。

### 配備数の上限

基盤はlanguage・audio・creative・workflowのFoundryリソースを作り、初期配備候補を17件・5件・7件・9件に分ける。配備先は`common.services.modelDeployments`の各項目の`foundry`で指定する。
基盤の設定Schemaと入力検査では各Foundryを最大32件に制限する。構築前の容量検査では対象アカウントの既存配備も照合する。標準Speech音声やDocument Intelligenceの
事前構築済みモデルIDをAPIで指定することは、この`services.modelDeployments`配列への追加とは別の操作となる。
32件を使い切った場合は、モデルを追加する前に配備の入れ替えかFoundryの追加を計画する。

公式資料：

- [Foundryの上限](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits)
- [Azure Speechの概要](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/overview)
- [Text to speech](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/text-to-speech)
- [Document Intelligenceの概要](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/overview)
- [Read OCRモデル](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/prebuilt/read)
- [Azure Languageの概要](https://learn.microsoft.com/en-us/azure/ai-services/language-service/overview)
