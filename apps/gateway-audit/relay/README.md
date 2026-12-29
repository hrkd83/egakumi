# 本文監査中継

App Gatewayから受けた要求をYARPでAPIMへ転送し、通常HTTPとSSEの入出力から監査コピーを生成します。転送先、TLSの証明書検証、認証ヘッダーの扱いは中継で固定します。

監査コピーの対象は、`Content-Encoding`が未指定または`identity`のUTF-8のJSON、`application/*+json`、`text/plain`、`text/event-stream`です。本文内で認識できる資格情報はコピーから除きます。フォームの本文（`application/x-www-form-urlencoded`と`multipart/form-data`）、その他の未対応形式、WebSocketのメッセージは本文を採取せず、終端レコードに観測範囲を記録します。

通信上の`Content-Encoding: gzip`や`br`はそのまま転送します。圧縮済みの本文は採取対象外となり、対象形式なら終端レコードと欠落通知に`unsupported_content_encoding`を記録します。保管する監査コピーは、資格情報の除去後に断片単位でgzip圧縮します。

`/auth/connections`配下の資格情報フローは入出力の本文を採取せず、HTTPステータスと照合用の識別子を記録します。業務APIが本人接続を案内する応答では、監査コピーからセッショントークン、ポーリング用の秘密、ログインURL、コールチケットを含む資格情報を除きます。

### 社内監査用コピーの除外

監査コピーで `password`、`client_secret`、`access_token`、APIキーなど、認証用途が明確な項目の値を `[REDACTED]` に置き換えます。`token`、`signature`、`secret` などの業務にも使う項目名は、それだけでは除外しません。値がJWTやCredential Managerセッションの形式に一致する場合や、秘密鍵を含む場合は除外します。URLはAzure SASの `sig` と `sv`、OAuth応答の `code` と `state`、Credential Managerの接続用URLなど、既知の組み合わせで判定します。WebRTCのSDPでは `a=ice-pwd:` の値を除外します。

JSONでは対象外の値の意味を維持します。文字のエスケープ表現が変わる場合があります。自由記述の独自形式の秘密は残り得ます。明示されたBase64添付は引き続き除外し、上限まで読み込んでも全体を判定できない長い絶対HTTP(S) URLも保全前に除外します。第三者検査向けに追加するマスキングの要件は、接続する製品が決まった段階で定めます。

App GatewayとACAは専用の正常性プローブで中継の稼働を確認します。公開APIの転送用にApp Gatewayが入口ヘッダーを付けた要求には、中継の正常性とAPIMへの接続確認のどちらも404を返します。

Responses の WebSocket は[専用中継](../../responses-relay/README.md)で処理します。既定では `GET /models/openai/v1/responses` の正規 Upgrade に HTTP 426 を返し、対応する Codex が HTTP に切り替えられるようにします。明示的に有効にすると、接続開始の記録とは別に、要求ごとに JSON と SSE 形式の監査コピーを作り、既存の資格情報除去と欠落通知を適用します。外部からの内部パス指定は拒否します。通常の Responses POST、SSE、Realtime と Voice Live の経路は従来どおりです。

画像・音声・PDF・汎用バイナリは、本文の代わりに形式と観測済みバイト数を記録します。圧縮されていない本文を最後まで観測できた場合に限り、SHA-256も終端レコードに記録します。

合成データによる回帰確認は、リポジトリのルートから実行できます。

```sh
dotnet run --project apps/gateway-audit/relay/tests/GatewayAuditRelay.Tests.csproj --configuration Release
```
