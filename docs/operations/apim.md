# APIMのAPI定義とポリシーを変更する

APIMへの公開設定は、標準APIの再配備と、構築後にAzureポータルから追加する独自APIに分かれます。 [更新と配備の再開](deployment.md) · [ポリシーの適用先](../../apps/api-gateway/policies/portal-examples/scope-map.md)

## API・ポリシー・購読を変更する

- **標準API**の公開操作、転送先、入力制約を変えるときはAPI定義を更新し、Gatewayを配備します。操作ポリシーはAPI定義から生成します。 [API定義](../../apps/api-gateway/apis/) · [共通ポリシーの改修](../../DEVELOPMENT.md#apim共通ポリシーを改修する)
- **独自API**は管理者がAzureポータルでAPIと操作を登録し、Product所属・購読設定・固定の下流宛先と認証・公開パス・監査を設定します。`<base />`で共通処理を継承し、有効なポリシーを確認します。標準APIとのID重複を避け、所有者と変更点を運用台帳に残します。Gateway配備は登録対象外の独自APIを保持します。 [Claudeを追加する例](claude-messages.md)
- **標準APIの認証**はOAuthを使います。購読キーが必要な場合だけ管理者がAzureポータルのAPIMで製品 `Released APIs` を選び、購読を作成します。 [例外発行と利用上限](access-and-keys.md)

Gatewayは、Foundryにすでに配備されたモデルのID・版・形式・SKUと状態を照合し、現在のcapacityを保持します。容量やモデルを変更する場合は[Foundryの運用](foundry.md)を参照してください。

通常更新では `params.local.json` と今回の資材から API 定義・ポリシー・製品への所属を決めます。`--execute` の APIM 工程で稼働中の定義を取得し、作成・更新・撤去の件数を表示します。対象は `.local/<environment>/state/gateway-api-changes.json` で確認できます。

- **更新**　共通認証フラグメントの本文だけが変わった場合、該当する XML だけを更新します。各 API と社員向け製品の関連は保ちます。Credential Broker の接続先と基盤が管理する名前付きの値は参照先として照合します。
- **既存製品**　独自の購読必須製品に関連付けられた API は、その所属と製品側のポリシーを保持します。製品側のポリシーがある場合は共通認証を先頭で継承し、参照先を照合できることを確認します。社員用以外の購読不要製品との関連や、独自製品にも影響する撤去を検出した場合は停止します。
- **撤去**　資材から外れた API は、管理対象のポリシー、専用バックエンドと名前付きの値、リビジョンなどで所有を確認します。管理対象 API から外れた操作・ツール・スキーマも照合します。直接の購読や別の製品への所属、残すツールからの参照がある場合は、関連を確認してから再試行します。独自 API や購読、共有の接続先は削除しません。
- **競合**　変更直前に実物と ETag を確認し、反映後に対象の API・ポリシー・製品への所属を読み戻します。同時変更を検出した場合は、管理者の変更内容と今回の設定を確認し、[通常の更新手順](deployment.md#アプリ配備の途中で失敗した場合)で再試行します。

手動統合に使う確認用XMLは[レンダリングスクリプト](../../scripts/policy/render_apim_policy.py)から未作成のファイルへ出力できます。

Gatewayの配備記録にある `defaultSampleCleanup` は、未使用と判定したAPIM初期サンプルの整理結果を示します。WebSocketを提供する場合は `webSocketDiagnostics` で接続診断の設定を確認します。実際の要求と監査を[本文監査の受入](../reference/audit/request-body-audit.md#azure受入)に従って照合してください。

## 操作・MCP受付のURLクエリ観測

HTTP操作は `operations[].queryObservation`、生成MCPは `mcp.queryObservation`、外部MCPは `mcpProxy.endpoints[].queryObservation` に観測ラベルを指定します。標準の対象はLive作成 `liveCreate`、Realtime作成 `realtimeCreate`、PIIのMCP受付 `piiMcp` です。 [ラベルと生成される設定](../../apps/api-gateway/policies/fragments/request/core-query-observation/README.md)

共通認証の後にラベル、HTTPメソッド、クエリの有無、同名引数の複数値の有無を取得します。`query-guard` 監査の段階は `received`、`backend-response`、`policy-error` です。クエリの名前や値、本文、資格情報はこのイベントへ記録しません。取得不能は `unknown` として、クエリなしと区別します。

反映後は、対象操作の有効なポリシーと `core-query-observation` フラグメントを照合します。独立した合成要求で正常応答・後続ポリシーの拒否・監査の到達を確認してください。APIM本体やWAFの診断ログは別経路で点検します。 [ログの点検](platform-settings.md#監視通知先条件を更新しログを点検する)

## Document解析の入力

解析開始では、`model` の単一値と申告されたリクエストサイズを確認し、選択したモデルを固定のDocument Intelligence宛先へ渡します。文書・MIME・モデルの適否は提供元が判定します。状態取得はチケットと本人・対象・期限を照合し、APIの対応版で実行します。このAPIを変更する場合は開始と状態取得を同じAPI定義から配備し、正常系と拒否を確認してください。 [公開APIの契約](../reference/gateway/document-analysis.md) · [統合テスト](../testing/integration-tests.md)

## ChatとResponsesでFoundryの配備を使う

公開済みの `POST /models/openai/v1/chat/completions` と `POST /models/openai/v1/responses` では、本文の `model` に、操作の接続先である language 用 Foundry アカウントの配備名を指定します。APIM は操作 ID で制約を選び、配備名をそのまま転送します。例えば `gpt-6.3-astra` を使うには、その配備が接続先に存在し、使う操作に対応していることを確認します。Chat と Responses の対応はそれぞれ、合成の短い入力で応答を確かめます。

配備名の追加だけで APIM を再配備する必要はありません。Responses は [Foundry の配備を同期](foundry.md#responsesの一覧を同期する)すると Portal と Codex の候補に反映されます。Chat の掲載候補は [モデル能力表](../../apps/foundry/model-capabilities.json) と配備記録を使います。操作を新設する場合や本文上限・転送先を変える場合には、Gateway の公開設定も更新します。 [操作ごとのモデル候補](../reference/gateway/api-definitions.md#操作ごとのモデル候補) · [モデル変更後に反映する範囲](foundry.md#モデル変更後に反映する範囲)

標準 API と追加 API の共通処理では、モデル名を別名から変換しません。従来の別名に依存する呼び出し元は、Foundry にある配備名を直接送るように変更します。操作ごとの本文上限、Responses の保存指定、対象操作の PII マスクは引き続き適用します。監査の `operationId` で操作を、`targetModel` で要求した配備名を確認します。 [監査識別情報](../reference/audit/audit-identification.md) · [Responsesのツールと保存指定](../reference/gateway/apim-policy-catalog.md#responsesのツールと保存指定) · [PIIマスキング](../reference/gateway/apim-policy-catalog.md#生成aiの入力に対するpiiマスキング)

## Codexの掲載モデルを確認する

言語用 Foundry の配備で `provisioningState` が `Succeeded`、`capabilities.responses` が真の配備名を確認します。対応クライアントから認証付きで [Codex 用カタログ](../../apps/api-gateway/policies/snippets/request/codex-models/README.md) を取得し、各 `slug` がその配備名に一致することと、選択後の推論を確認します。対応していないクライアント版には空配列を返す場合があります。[Broker の動作設定](../../apps/credential-broker/README.md#codex-のモデルカタログ)がないモデルにも汎用のテキスト入力設定を使います。推論レベルやツールなどの追加機能は個別に確認します。

## HTTP API の操作設定を切り替える

APIM の配備では、[操作制約を返す部品](../../apps/api-gateway/policies/fragments/request/core-api-operation-constraint/README.md) を別 ID の `core-api-operation-constraint` で登録してから、各 HTTP API の参照を更新します。従来の `core-api-operation-settings` を直接上書きすると、切替前の API が従来の出力を取得できず、要求が 500 で失敗します。

反映後に各 HTTP API の有効なポリシーから、新しい部品が本文サイズの検査より先に呼ばれることを確認します。旧部品は、利用中の API、手動設定、切戻し用リビジョンからの参照がすべてなくなるまで残します。

## FLUX 2の公開パスを移行する

共通プレフィックスは `/models/blackforestlabs/v1` です。各クライアントは `POST` の送信先を次の表に従って変更し、本文にも選んだ経路の配備名を指定します。旧 URL からの自動転送はありません。

| 旧パス | flex の移行先 | pro の移行先 |
| --- | --- | --- |
| `/flux-2/generations` | `/flux-2-flex/generations` | `/flux-2-pro/generations` |
| `/flux-2/edits` | `/flux-2-flex/edits` | `/flux-2-pro/edits` |

1. 旧経路を使う利用先と APIM の操作・リビジョンを確認し、Gateway、WAF、Portal、各クライアントの切替時期と復旧手順を合わせます。
2. [操作と固定転送先](../reference/gateway/api-contracts.md#flux-2の生成編集)を配備計画と照合します。旧操作 `flux2-generate` と `flux2-edit` が残っている場合は、今回の撤去対象と依存先を確認し、反映後に APIM の操作一覧と有効なポリシーを読み戻します。
3. 配備済みの各経路で合成入力を使って生成・編集を確認します。生成では `prompt` のマスクを確認します。編集では `X-PII-Masking` を送ると 400 になり、省略すると編集指示も画像もマスクされません。個人情報を含まない合成入力を使います。監査では操作と要求の配備名を照合します。旧経路の公開停止と既存の認証・購読の維持も確認します。

## Chatの本文上限を検証する

以下は、隔離した検証環境で [標準の推論 API](../../apps/api-gateway/apis/openai-inference-v1.json) の本文上限を確認する手順です。`authorization.operationConstraints["chat-completions"].maxRequestBytes` を一時的に 4096 bytes に変更します。**同じ操作を使うすべての配備名に適用されます。** 通常の標準 AI 定義は 500 MiB（524,288,000 bytes）です。

### 変更前の準備

1. 同じ環境のparams・state・APIM識別子と、同時実行中の配備がないことを確認する。
2. API定義の変更前を保存し、試験用差分が対象操作の`maxRequestBytes`一箇所だけになることを確認する。他人の未確定差分を含めない。
3. `chat-completions` の検証対象として選んだ配備済みモデルと、対象APIを呼べる本人のBearerを使う。トークンを引数・通常ログへ出さない。
4. 実値・試行結果・要求ファイルは `.local/<environment>/evidence/<work-id>/` に保護保存する。

### 計画して反映する

```sh
python3 -B scripts/operations/release.py --component gateway --config "$DEPLOY_PARAMS_FILE"
```

計画と今回のソース差分を確認した後、同じ入口で実行する。

```sh
python3 -B scripts/operations/release.py --component gateway --config "$DEPLOY_PARAMS_FILE" --execute
```

Gateway配備はBroker・CM・SQL・API・WAFを照合する。計画は実Foundryの読取照合を行わず、実行ではBroker／SQL処理の後にモデル照合が行われるため、事前に人が現物とモデル設定を確認する。モデル不一致の負例を作るためにGを実行しない。目的外の差分がある場合は先に分離する。既存イメージを再利用できるかも計画・記録で確認し、API変更のたびに新しい環境を構築しない。

今回の終了コードと配備記録を確認する。古い成功JSONやhealthだけを、今回のAPI更新成功の証拠にしない。

### 正常と拒否を確認する

要求先は既存の `/models/openai/v1/chat/completions` とし、配備済みの検証モデル名を本文の `model` に指定する。対象操作の本文上限が 4096 bytes であることを事前に照合する。本文は通常の合成テキストだけを使い、画像・SQL攻撃文字列等を混ぜない。

- **正常** 有効な本人Bearerを使い、選んだ配備名で小さいJSONを1回送る。モデルの正常応答を確認する。
- **境界** 同じ正しいJSON構造で、送信するUTF-8本文全体が4096 bytesと4097 bytesになる2種類を用意する。差は`messages[].content`の合成文字列だけにする。空白・改行・JSON記号もbytesへ含める。
- 4096 bytesは本文サイズ検査を通過し、4097 bytesはAPIMの413／`REQUEST_TOO_LARGE`となることを確認する。403だけを本文上限の成功と数えない。
- 同じ操作で複数の配備名を使える場合は別の配備名でも同じ境界を確認する。ほかの操作や API の上限が変わっていないことを、定義と配備先の設定で照合する。

要求のstatus・公開エラーコード・本文のbyte数だけを必要範囲で記録する。認証ヘッダーを作業票や通常ログに保存しない。

### 元へ戻す

1. 対象操作の `maxRequestBytes` を変更前の値へ戻す。既存のほかの差分は維持する。
2. Gの計画を確認し、同じコマンドに`--execute`を付けて反映する。全体ポリシーやAPI自体を削除しない。
3. 元の上限が4097 bytes以上なら、先ほどの4097 bytesの正常JSONが本文サイズ検査を通過し、通常要求も成功することを確認する。
4. 最終のソース・配備先設定が変更前に戻ったことと、他API・既存の購読の保持を記録する。専用要求ファイル等の保持・回収も決める。

応答不明なら直ちに再配備を重ねず、実行履歴と現在設定を読む。計画・反映・確認・復旧を一組で行い、同じ変更を試験行ごとに再配備しない。
