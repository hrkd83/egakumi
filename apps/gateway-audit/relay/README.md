# 本文監査中継

App Gatewayから受けた要求をYARPでAPIMへ転送し、通常HTTPとSSEの入出力から監査コピーを生成します。転送先、TLSの証明書検証、認証ヘッダーの扱いは中継で固定します。

HTTPの監査コピーの対象は、`Content-Encoding`が未指定または`identity`のUTF-8のJSON、`application/*+json`、`text/plain`、`text/event-stream`です。本文内で認識できる資格情報はコピーから除きます。フォームの本文（`application/x-www-form-urlencoded`と`multipart/form-data`）、その他の未対応形式では本文を採取せず、終端レコードに観測範囲を記録します。

通信上の`Content-Encoding: gzip`や`br`はそのまま転送します。圧縮済みの本文は採取対象外となり、対象形式なら終端レコードと欠落通知に`unsupported_content_encoding`を記録します。保管する監査コピーは、資格情報の除去後に断片単位でgzip圧縮します。

`/auth/connections`配下の資格情報フローは入出力の本文を採取せず、HTTPステータスと照合用の識別子を記録します。業務APIが本人接続を案内する応答では、監査コピーからセッショントークン、ポーリング用の秘密、ログインURL、コールチケットを含む資格情報を除きます。

### Responses WebSocket

HTTP/1.1 の正規の `GET /models/openai/v1/responses` と WebSocket Upgrade を照合します。既定は無効で、この接続要求には中継が HTTP 426 を返し、APIM への転送を止めます。同じパスへの通常の POST と SSE、音声・文字起こしの WebSocket は従来の経路で転送します。

`RESPONSES_WEBSOCKET_ENABLED=true` のときは、対象の Upgrade を固定の APIM 宛先の `/internal/responses-ws` へ転送します。外部の `X-Core-Responses-Upgrade` ヘッダーは破棄し、選択した経路にだけ値 `1` を付けます。圧縮拡張を提示しません。音声・文字起こしを含む他の WebSocket では接続情報のみを記録します。

YARP の 101 成功後、双方向のフレームを転送しながら監査用のコピーでテキストを復元します。監査中継は推論の再送や PII の置換を行いません。ハンドシェイクの `auditId` が各推論の `connectionId` です。接続内の `turnSequence` は 0 から始まり、各推論に独立した `auditId` を発行します。ウォームアップも 1 件とし、生成中の追加入力は同じ推論に含めます。方向ごとにイベントの JSON 配列を構成し、HTTP と同様に資格情報を除去して連番付きの断片と終端を送ります。要求終端の `operationId` は `responses-ws` です。101 は接続成立を表し、PII 検査や推論の成功は後段の記録と照合します。

接続待機中に本文枠は確保しません。推論の要求・応答それぞれの終端レコードに、次の二つの状態を記録します。

| 項目 | 値と判定 |
| --- | --- |
| `turnStatus` | 上流の終端イベントを観測したら `ended`（失敗やキャンセルを含む）、その前に接続が終われば `interrupted`、解析停止で判定できなければ `unknown` |
| `captureStatus` | その方向で観測した完結メッセージを資格情報除去後にキューへ入れたら `captured`、本文未着なら `empty`、メッセージ途中で途切れたら `partial`、採取・解析・キュー投入に失敗したら `failed` |

推論の途中で接続が終わると `responses_ws_interrupted` に監査 ID と両方向の採取状態を記録します。`complete=false` を維持し、完結したメッセージの境界であれば監査用の JSON 配列を閉じます。未完の文字列に残る資格情報は書き出しません。応答終端と追加入力が交差したときは、その入力の終わりまで同じ推論に含めます。

通信の中断だけでは `audit_loss` を通知しません。監査キューの飽和、採取や Event Hubs 送信の失敗などは、中断の有無にかかわらず通知します。終端自体をキューに入れられなければ `capture_terminal_dropped` を記録します。非対応のバイナリや不正なフレームなどで境界を確定できない場合は、その接続の本文採取を中止して欠落を通知し、業務転送を維持します。[保存先の連番照合](../../../docs/operations/gateway-audit-investigation.md#responses-websocket-の判定)で後段の欠番も調べます。

接続終了時の診断ログ `responses_ws_end` には、照合用のトレース ID、接続 ID、最初に観測した Close の方向とコードの分類、転送エラー、要求の中断とホストの停止状態を記録します。方向は監査中継から見たクライアント側または APIM 側を表します。Close の自由記述や独自コードの値はログに残しません。Close を観測できなかった場合は `unobserved` と記録します。切断原因は各中継と基盤の記録を合わせて判断します。

### 社内監査用コピーの除外

監査コピーで `password`、`client_secret`、`access_token`、APIキーなど、認証用途が明確な項目の値を `[REDACTED]` に置き換えます。`token`、`signature`、`secret` などの業務にも使う項目名は、それだけでは除外しません。値がJWTやCredential Managerセッションの形式に一致する場合や、秘密鍵を含む場合は除外します。URLはAzure SASの `sig` と `sv`、OAuth応答の `code` と `state`、Credential Managerの接続用URLなど、既知の組み合わせで判定します。WebRTCのSDPでは `a=ice-pwd:` の値を除外します。

JSONでは対象外の値の意味を維持します。文字のエスケープ表現が変わる場合があります。自由記述の独自形式の秘密は残り得ます。明示されたBase64添付は引き続き除外し、上限まで読み込んでも全体を判定できない長い絶対HTTP(S) URLも保全前に除外します。第三者検査向けに追加するマスキングの要件は、接続する製品が決まった段階で定めます。

App GatewayとACAは専用の正常性プローブで中継の稼働を確認します。公開APIの転送用にApp Gatewayが入口ヘッダーを付けた要求には、中継の正常性とAPIMへの接続確認のどちらも404を返します。

画像・音声・PDF・汎用バイナリは、本文の代わりに形式と観測済みバイト数を記録します。圧縮されていない本文を最後まで観測できた場合に限り、SHA-256も終端レコードに記録します。

合成データによる回帰確認は、リポジトリのルートから実行できます。

```sh
dotnet run --project apps/gateway-audit/relay/tests/GatewayAuditRelay.Tests.csproj --configuration Release
```
