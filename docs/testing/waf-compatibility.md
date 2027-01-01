# App Gateway WAFの互換性・遮断確認

GatewayとPortalの管理対象AI経路では、OWASP 3.2のPreventionを維持します。長い会話やバイナリ入力の検査負荷を抑えるため、Gatewayの9用途に限りWAFの要求本文検査を無効にします。Portalは同じ用途でも別の入口で本文検査を継続します。

Responses での入力長と WAF 評価時間の関係は、[Codex の7経路の比較と待ち時間の内訳](codex-performance.md#待ち時間の内訳)を参照してください。

コマンドはリポジトリルートで実行し、[第01章](../setup/01-prerequisites.md#1-5-環境別のローカル領域を準備する)で設定した`DEPLOY_PARAMS_FILE`と絶対パスの`DEPLOY_LOCAL_DIRECTORY`を使います。計画・実測記録は同じ環境の領域へ保存します。

入力型と用途分類の正本は `apps/api-gateway/waf-input-contracts.json` です。`scripts/validation/waf_contracts.py` が再利用する内容型を各出現位置へ展開し、Azureへ渡す `apps/api-gateway/waf-data-exclusions.json` を生成・照合します。入力型、経路、通信方式で除外を決め、モデル名・世代・モデル候補の数では分岐しません。

profileはGatewayまたはPortalの完全パスと、下記の承認済み末尾パターンを指定します。本文検査を有効にする経路では、誤検知を避けるため、承認した項目の値や動的JSONキーだけを該当する管理規則から除外します。署名付き文書状態参照・通話終了は可変IDを含む経路に限定し、専用profileで正確なticket名の`RequestHeaderValues / Equals`を使います。集計規則949110は除外しません。

本文検査を無効にするGatewayのデータ用profileは、公開パスとMIMEの制御を維持し、本文用の`exclusions`を空にします。これにより本文用の引数除外が同名のquery引数に及ぶことも防ぎます。

## 受付容量と検査範囲

[入力契約](../../apps/api-gateway/waf-input-contracts.json)の`disabledGatewayProfiles`が無効化の対象を定めます。Speech STTとTTSが`g-speech`を共有するため、9用途を8ポリシーにまとめます。基盤のBicepとGateway個別配備で同じ定義を使用します。モデル名や環境設定による切替はありません。

| 対象 | 現行資材の制御 |
| --- | --- |
| GatewayのResponses、Chat Completions、Embeddings、Rerank、Decision、画像生成・編集、音声ファイル文字起こし、Speech STT、Speech TTS | Prevention固定、`requestBodyCheck=false`。本文・ファイルのサイズ強制は引き続き無効 |
| その他の管理対象AI経路（Realtime・LiveのHTTP入力、PII、PortalのAI入力、文書受付を含み、次行の制御用途を除く） | Prevention固定、`requestBodyCheck=true`。先頭2000 KiBまで検査し、本文・ファイルのサイズ強制は無効 |
| `g-document-status`・`g-realtime-ticket`・`p-document-status` | Prevention・本文検査とbaseの容量・サイズ強制を維持。Portal文書状態参照のアプリ側32 KiB上限も維持 |
| base・認証callback・管理系など上記以外 | 既定Prevention。configの本文検査枠・本文／ファイルサイズ強制を維持 |
| 外部管理WAF | 自動変更しない |

本文検査を無効にすると、自由文、モデル指定、ツール定義、ファイル参照を含む**本文全体**がWAFの検査対象から外れます。URI・ヘッダー・Cookieの検査、該当するContent-Typeの遮断規則、ログのマスクは維持します。APIMでの認証・操作照合・共有資源の保護と、[配備ごとのコンテンツフィルター](../operations/foundry.md#コンテンツフィルターを確認する)をそれぞれ確認します。

2000 KiBは本文検査が有効な場合の検査枠です。通常AIのAPIM受付はClassicのバッファー上限500 MiB、文書は500,000,000 bytesで、提供元の制約が小さい場合はそちらが適用されます。音声認識・音声ファイル文字起こし・画像編集では、APIMの共通部品は申告サイズだけを確認します。音声合成は専用部品で実サイズも確認します。[APIMの操作別制御](../reference/gateway/apim-policy-catalog.md)も参照してください。

## 用途別のポリシー構成

名前はGatewayが`wafpol-g-<用途>-<ID>`、Portalが`wafpol-p-<用途>-<ID>`です。`<ID>`にはparamsの`services.apimInstanceId`に保存した6文字の構築識別子を共通利用します。Bicepと個別配備は同じ名前を計算し、更新や途中再開で識別子を生成し直しません。APIのURLは変更しません。

| 用途 | Gatewayの用途名 | Portalの用途名 |
| --- | --- | --- |
| 既定のHTTP経路 | `base` | `base` |
| Microsoft認証callback | `auth` | `auth` |
| Chat Completions | `chat-completions` | `generate`（Responsesも同じ入口） |
| Responses | `responses` | 上記`generate` |
| 埋め込み | `embeddings` | `embeddings` |
| リランク | `rerank` | `rerank` |
| 意思決定 | `decision` | `decision` |
| 画像生成・編集 | `images` | `images` |
| Speech STT（音声認識）・TTS（音声合成） | `speech` | `speech`（Portalの音声入口） |
| 音声ファイル文字起こし | `transcribe` | 上記`speech` |
| Realtime | `realtime`（HTTP calls） | `realtime`（停止用handle） |
| Realtimeの署名付き制御 | `realtime-ticket`（hangup・observer） | 上記`realtime` |
| Live | `live`（HTTP sessions） | 個別のデータ欄除外なし |
| PII REST | `pii-rest` | `pii-redact` |
| PII MCP | `pii-mcp` | 上記`pii-redact` |
| 文書アップロード | `document-upload` | `document-upload` |
| 文書の状態参照 | `document-status` | `document-status` |

Gatewayの画像生成・編集は`g-images`、埋め込みは`g-embeddings`に各操作をまとめます。各ポリシーが参照する全経路に同じ本文検査設定を適用します。Portalの`p-images`・`p-embeddings`では本文検査を維持します。

App GatewayはHTTPメソッドやqueryでパスごとのWAFを切り替えません。本文検査を無効にする完全パスには別の操作を登録できません。大文字・小文字だけが違うパスも、配備前に重複として扱います。

Azure Speechの`/models/azure-speech/v1/recognize`と`/models/azure-speech/v1/synthesize`は従来どおり`g-speech`を使います。SSMLとWAVを受け付けるため、MIME許可リストの`920420`だけを無効にします。`920470`と`930100`は有効のまま、`930110`も有効に戻します。従来の`930110`の調整を補う4本の遮断規則は、文書受付で引き続き使います。

Speechの`audio/wav`と`application/ssml+xml`は配備時に照合するAPI契約です。APIMの共通検査はContent-Typeの存在・単一値・MIME部分が空でないことを確認し、種類を許可一覧と比較しません。STTでは転送先にWAV用ヘッダーを設定します。TTSでは`core-speech-ssml-guard`が実サイズを確認し、DTD・ENTITY宣言を拒否します。

### 配備名付き2操作のWAF経路

画像編集と文字起こしは、次の末尾パターンを使います。正本は`waf-input-contracts.json`の`modelOperationWafRoutes`で、PythonとBicepが同じ操作署名を読みます。API名・公開prefix・操作名・HTTPメソッド・URL template・API種類・kind・bodyFormat・parameterと既存のMIME契約が一致した場合だけ生成します。掲載候補の増減や新しい配備名はWAF経路の生成条件に含めません。

| 用途 | APIMに登録する操作 | WAFの適用パターン |
| --- | --- | --- |
| `g-images` | `POST /models/openai-images/v1/deployments/{deployment}/edits` | `/models/openai-images/v1/deployments/*` |
| `g-transcribe` | `POST /models/openai-audio/v1/deployments/{deployment}/transcriptions` | `/models/openai-audio/v1/deployments/*` |

[MicrosoftのPathPattern仕様](https://learn.microsoft.com/en-us/azure/application-gateway/url-route-overview#pathpattern)は中間wildcardを非対応とし、末尾wildcardを対応形として示しています。配下の未知suffix・深い子パス・別HTTPメソッドにも本文検査OFFが適用されます。APIMが登録済みメソッド・URLの組み合わせだけを受け付けることを認証付きで確認します。同じ親パスに操作を追加する際は、この適用範囲を再評価します。

### PII入口の除外をRESTとMCPへ分ける

App GatewayはPIIのREST、MCP、Portalそれぞれの公開パスに、用途別のWAFポリシーを関連付けます。

| WAFプロファイル | 公開パス | データ欄の除外 |
| --- | --- | --- |
| `g-pii-rest` | `/tools/pii/v1/redact` | `RequestArgValues / Equals / text`だけ |
| `g-pii-mcp` | `/tools/pii-v1-mcp/mcp` | `RequestArgValues / Equals / params.arguments.text`だけ |
| `p-pii-redact` | `/api/tools/pii`・`/api/tools/pii-mcp` | `text`とPortalセッションCookieの除外 |

Gateway側では表に示す各データ欄に限り、承認済みの管理規則の除外を適用します。Prevention、本文検査、容量制限、機密値のマスクは各入口で有効です。

新規構築後は、WAF設定の読戻しと、RESTのPII実行、MCPの初期化・ツール照会・PII実行をそれぞれ確認します。WAF通過、APIM認証、PIIマスキングの成功を区別して記録します。`RequestArgValues`は同名のquery引数にも作用し得るため、異常系と同名queryは別途確認します。ローカルのmanifest生成と構成照合で確認できるのは、設定と適用先までです。

用途名は検査するHTTP入口を表します。署名ticketを使うRealtime observer以外のRealtime／Live WebSocket入口など、個別のデータ欄除外がない経路は`base`を使います。データ欄の除外はmanifestに明記した条件から生成し、APIのMIMEや機能名によって別の除外を自動追加しません。外部管理ポリシーの指定時は、そのポリシーを再利用します。

### 入力文書URLの個別RFI除外

[入力文書URLの除外定義](../../apps/api-gateway/waf-source-url-exclusions.json)をBicepとPythonが参照します。適用先は次の組み合わせです。

| ポリシー | 完全パス | 正確な項目名 | 除外する規則 |
| --- | --- | --- | --- |
| `g-document-upload` | `/tools/documents/v1/analyze` | `urlSource` | OWASP 3.2の931130のみ |

`RequestArgValues / Equals`で項目の値を選び、規則グループは`REQUEST-931-APPLICATION-ATTACK-RFI`、個別IDは`931130`です。本文全体・Keys・Header・Cookie・他の項目へ広げず、931グループ全体や949110、GET本文の920170も無効化しません。App Gatewayの引数除外は同名query／formにも作用し、JSON本文だけには限定できません。除外はパス単位で、HTTPメソッドの操作照合はAPIMが行います。

文書受付では本文検査が有効です。Responsesの本文に含まれる`file_url`はWAFの検査対象外のため、個別除外を設定しません。[文書解析の受入](tool-gateway-tests.md#文書解析の受入)ではこれらを区別します。

## 配備後の受入

1. 対象のlistener／path ruleと関連ポリシーを読み戻します。Prevention、本文検査、マスク、個別除外と正本の経路を照合します。
2. リポジトリのルートで `python3 -B scripts/validation/waf_contracts.py --check` を実行し、入力契約から生成した除外定義と配備資材の一致を確認します。
3. 対象9用途のうち公開中の経路で`mode=Prevention`と`requestBodyCheck=false`、データ用ポリシーで本文用の除外が空であることを確認します。Speechの両操作は`g-speech`を参照し、Portal・PII・文書受付では本文検査が有効であることを照合します。再配備後も同じ条件で確認します。
4. 隔離した検証環境で合成入力を使い、正常なJSON・multipart・WAV・SSMLの通過、該当するWAFヘッダー規則の遮断、APIMの認証・操作制約による拒否を別々に確認します。SpeechでContent-Typeの欠落とTTSの禁止宣言をAPIMが拒否することも確認します。対応外の音声形式は、どの層が受け付け、どの層が拒否したかを記録します。認証callback、WebSocket Upgrade、容量境界も採用する入口で確認します。
5. App GatewayのアクセスログとWAFログを同じTransactionIdで照合します。拒否の原因規則、APIM／Portal／提供元の応答、通信失敗を区別します。匿名の401はWAF通過までの判定に使います。機能の確認には認証付きの[Model Gateway](model-gateway-tests.md)・[Tool Gateway](tool-gateway-tests.md)の試験を行います。
6. 更新前後でモデル、同時実行数、PII設定を揃え、合成した短文・長文と、長さを揃えた音声入力で比較します。単位時間あたりの正常完了数、正常完了率、`WafEvaluationTime`、初回応答と応答完了までの時間の中央値・p95を照合します。TTSは最初の音声データが届くまでの時間も測定します。WAF SKUでは[要求のバッファリング](https://learn.microsoft.com/en-us/azure/application-gateway/proxy-buffers)が残るため、本文検査の設定だけで短縮幅を判断しません。

計画と実施記録は同じ環境の保護領域へ保存します。WAFの更新・切戻しは[運用手順](../operations/platform-settings.md#gatewayのwafを更新する)を参照してください。

[本文検査とサイズ制限](https://learn.microsoft.com/en-us/azure/web-application-firewall/ag/application-gateway-waf-request-size-limits) · [Azure WAFの除外](https://learn.microsoft.com/azure/web-application-firewall/ag/application-gateway-waf-configuration) · [URI別ポリシー](https://learn.microsoft.com/azure/web-application-firewall/ag/per-site-policies)
