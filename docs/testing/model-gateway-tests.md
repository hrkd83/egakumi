# Model Gatewayの受入試験

[Model GatewayのAPI契約](../reference/gateway/api-contracts.md)、配備済みモデル、[用途別ポリシー](../reference/gateway/apim-policy-catalog.md)と照合します。採用するカテゴリと方式について、正常応答、認証拒否、容量や未対応入力の応答を確認します。上限・形式エラーはAppGW、APIM、PII 専用中継、提供元のどこで発生したかをログで判定します。

| カテゴリ | 確認する内容 |
| --- | --- |
| テキスト生成 | Chat Completions、Responses、採用するMessages等を呼ぶ。JSONは本文と完了情報、SSEは増分の受信・正常な終了・途中切断を確認する。ツール呼び出しや画像・文書入力は採用モデルごとに確認する |
| 埋め込み | OpenAI、採用するCohereの代表入力で件数・次元・順序と、次元指定がAPI契約に合うことを確認する |
| 画像 | 生成と編集を分け、採用する配備名・本文形式・応答の画像または参照を確認する |
| STT／TTS | 採用する文字起こし・音声入力と音声生成を試す。正しい音声形式、文字起こし、合成音声、SSMLの構文拒否を確認する |
| リアルタイム | WebSocket Upgrade、イベント、音声出力、正常終了を確認する。WebRTCはセッション作成、実音声、通話停止・観測の所有者照合を確認する |
| リランク | 基準文書とノイズを含む合成文書で、順位・件数・元データとの対応を確認する |
| 意思決定 | 合成入力で使用するモデル、構造化された結果、状態の引継ぎ、API契約に沿ったエラーを確認する |

Responses の入力マスキングは、複数の検査バッチにまたがる合成履歴で最後の断片まで確認します。PII 専用中継で検査が完了しないときはモデルへ転送しません。実経路では合成入力でモデル応答と SSE の完了を確認します。 [マスキングの試験](../../apps/pii-relay/tests/test_masking.py) · [中継と再送の試験](../../apps/pii-relay/tests/test_relay.py)

## Responses の入力画像と再送

HTTP と WebSocket の両方で、マスキングの有無にかかわらず[入力画像の保持条件](../reference/gateway/apim-policy-catalog.md#responsesの入力画像)を適用することを合成入力で確認します。

- 50 枚までは画像を省略しません。合計 51 枚の入力では、最後の画像付き項目をメッセージにした場合と、ツール結果にした場合を試します。その 1 件の全画像を残し、古い添付画像と通常のツール画像だけを省略することを確認します。後ろにテキストのみの項目を追加しても保持対象は変わりません。
- WebSocket で通常画像を累計 50 枚まで送った後、直前の ID を指定して 1 枚追加します。上流へ転送する前に `previous_response_not_found` が返り、中継の終了ログに `detail=image_history_refresh` が残ることを確認します。再接続して旧 ID なしで文脈全体を再送し、画像の保持とマスク結果を照合します。次の要求では新しい応答 ID で差分を送ります。
- 専用形式の `computer_screenshot` は古くても保持します。最新の 1 件だけで 51 枚以上の場合、保護対象を含めると 50 枚に収まらない場合、生成中の `response.inject` で既送画像の削除が必要になる場合は、再送を求めず `RESPONSES_IMAGE_LIMIT_EXCEEDED` で拒否することを確認します。

## Responses が 504 で終了したとき

Azure Portal の Log Analytics で、対象の Application Gateway と Azure Firewall のリソース ID、504 のアクセスログを含む検索範囲を指定します。クエリはログ作成時刻 `AGWAccessLogs.TimeGenerated` を要求の終了時刻の近似値とし、そこから `TimeTaken` 秒を引いて開始時刻を推定します。この区間の前後2秒を含め、監査中継へ向かう TLS 検査済み接続と IDPS の破棄を照合します。結果には判定別の件数と最長の応答ヘッダー待機秒数が出ます。 [504 と Firewall の照合クエリ](../../scripts/audit/responses-firewall-504.kql)

`one-relay-flow-with-drop` は時刻、送信元の接続、App Gateway が選んだ宛先 IP とポートが一致した候補です。`ambiguous` は複数候補、`unknown-endpoint` は宛先を照合できなかったことを示します。同一要求で送信元 IP・ポートと宛先ポートが同じ許可ログは、時刻が違っても1候補にまとまります。ポートが再利用された場合の接続数は判別できません。ポート情報の欠落やログの取り込み遅延でも照合できない場合があります。再現時刻、監査中継とモデル側の処理記録も合わせて原因を判定します。

## ストリーミングと音声

SSEは最初のイベントが全応答終了前に届くかを測り、応答の要求IDをAPIMとFoundryのメタデータに照合します。音声の WebSocket・WebRTC は基盤で接続・制御の記録を照合します。業務システムは送受信した業務テキストと取得できる文字起こしを記録し、利用できる基盤の接続IDと関連付けます。試用用のPortalは業務側の記録対象から外します。 [リアルタイム音声の契約](../reference/gateway/realtime-audio.md) · [本文監査](../reference/audit/request-body-audit.md)

## 確認に使うクライアント

`coverage_client.py verify-tool-turn` は、画像で数えた在庫、本文の予約・発注数、引当可能数、出荷判断をオフラインで採点します。次の例では、画像に描いた青い印と出荷指示から作った正答を、架空の登録記録と照合します。

```sh
python3 -I -B scripts/validation/coverage_client.py verify-tool-turn
```

既存記録を使う場合は `--capture <本人専用のJSONファイル>` を指定します。JSONの `thread`、`turn`、`model`、`registration_tool` で対象を選び、`fixtures` に送信した型付き `contentItems` と期待する `expected`（`observed`、`reserved`、`ordered`）を順に入れます。`callbacks` は送信時に記録した `callId`、`tool`、`arguments`、`resultSha256`、`events` は同じスレッドの `session_meta` と対象ターンの公式イベントです。ハッシュの計算と記録例は [照合実装](../../scripts/validation/tool_registration.py) と [架空例を含むCLI](../../scripts/validation/coverage_client.py) を参照してください。

長い会話履歴を測るときは `--require-expected-image-count` を指定し、各票の `expectedImageCount` に試験計画で決めた画像枚数を記録します。本文のみの票は `0`、画像を1枚添える票は `1` です。入力を組み立てる前にこの値を決めておくと、画像が生成段階で欠落して送信記録とイベントの双方から消えた場合も検出できます。フラグを省略すると画像枚数の記録がない既存の票も採点できます。`expectedImageCount` がある票は常に枚数を照合します。登録の所見 `note` は、空白を除いて1文字以上あれば受け付けます。

業務値が同じ登録も、外側のネイティブ呼び出しID、内側のコールバックID、送信・返却した本文と画像の一致で特定します。照合専用のキーを資料本文にもモデルの回答にも含めず、測定器内だけで対応付けるため、マスキング対象の架空の連絡先を資料に残したまま採点できます。コマンドは採点結果だけを表示します。ゲートウェイで適用されたマスク範囲の確認には別途その処理段階の証跡が必要です。

ネイティブの `exec` が処理中のセルIDだけを返した場合は、直後の `wait` が同じセルを待機したことを確認します。コールバックの完了は、最初の呼び出しから最終結果が返るまでのどこでも記録され得ます。その区間で対象のコールバックが1件だけ完了し、返却された資料が画像を含めて一致した場合に採点します。応答時間を比較する場合は、測定側で `verify_tool_turn` に `response_steps` 用の空のリストを渡します。返された `phase` と応答IDを使って待機を挟んだ各応答の時間を別々に記録し、その登録は1応答あたりの性能比較から除きます。次の資料を受け取った後の登録は通常どおり比較できます。別のセルや無関係なモデル応答が間に入ると照合に失敗します。

同じ架空の在庫票を本文のみと画像付きのツール結果で渡し、PII 専用中継でマスク対象がない場合とメール部分だけをマスクする場合の転送内容を照合します。業務値と画像の保持、検出範囲の適用を確認します。Azure Language が実際に返す検出範囲は、実環境で別途確認します。[入力の抽出と置換](../../apps/pii-relay/pii_relay/masking.py)

- [統合クライアント](../../scripts/clients/integration_client.py)で採用したHTTP／SSEの方式を選ぶ。
- [音声クライアント](../../scripts/clients/voice_client.py)と[ブラウザー検証入口](../../scripts/clients/realtime_browser.py)で採用した音声の方式を確認する。
- [API経路の確認クライアント](../../scripts/validation/coverage_client.py)で監査対象の方式を選ぶ。

実行するコマンドの `--help` で対応方式と必要な入力を確認し、ファイル出力先を環境の保護領域に指定します。
