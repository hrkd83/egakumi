# Responses WebSocket 中継

[監査中継](../gateway-audit/relay/README.md)のプロセスに組み込む .NET 10 の処理です。[APIM の内部 API](../api-gateway/responses-internal/main.bicep) を通じて、既存の Entra 本人認証、回数枠、PII マスクと Foundry 接続を使います。既定は無効です。

## 接続と応答の扱い

1. HTTP/1.1 の `GET /models/openai/v1/responses` の正規 Upgrade だけを処理し、下流 1 接続に対して APIM の `/internal/responses-ws` へ上流接続を 1 本開きます。通常の POST と SSE は既存の REST ポリシーを通ります。HTTP では引き続き非 null の `previous_response_id` を拒否します。
2. [ResponsesGateway](../gateway-audit/relay/ResponsesGateway.cs) は接続時と各要求の判定時に、同じ本人の Bearer、入口証明と中継のマネージド ID による証明を APIM に渡します。APIM は三者を確認し、Foundry への接続では APIM のマネージド ID を使います。購読キーや PII 無効指定、トークン枠がある利用者は HTTP 426 で HTTP に戻します。
3. `ResponsesSession` は断片を結合し、`response.create` ごとに `IResponseGuard` を呼びます。`generate=false` のウォームアップも同じ処理を通ります。上流では `store=false` を強制し、保存済みプロンプト、永続会話、背景処理を拒否します。1 接続で生成できるのは同時に 1 件です。多重化と分岐は扱いません。
4. 差分を組み立てるのはクライアントです。同じ接続で直前に完了した応答に限り、モデル、階層、マスク後の指示やツールなどが一致すれば ID と追加入力を上流へ渡します。上流のイベントは受信順とバイト列を保ちます。割り込みは生成中の ID と照合します。失敗、切断、期限切れで状態を破棄し、中継では再送しません。
5. 画像は全量送信時に [HTTP と同じ条件](../api-gateway/policies/fragments/request/core-api-target-validation/core-api-target-validation.cs)で古いツール画像を省略します。既存の画像を引き継ぐ差分で累計 50 枚を超える場合は上流送信前に拒否します。過去の画像を中継から書き換えることはできません。実クライアントで全量再送とツールの重複防止を確認するまでは画像の多い処理は HTTP を使います。

試験の上限は 1 メッセージ 32 MiB、断片の復元と送信はそれぞれ 30 秒、無通信 5 分です。接続は本人の有効期限と 60 分の早い方で終了します。既存 HTTP の容量設定とは独立しており、配備前にメモリと並列数、長時間のツール処理に合わせて見直します。

## 要求ごとの判定と利用量

中継で照合した直前の ID は一時的に外し、`POST /internal/responses-guard` に要求を送ります。ここでは推論を実行せず、共有資源参照とツールの検査、本人の要求回数枠、PII マスクを適用します。APIM が成功を明示し、照合用の ID と処理済み JSON を返した場合だけ、直前 ID を復元して上流に渡します。HTTP での再送は行いません。

接続開始は推論の回数に含めません。ウォームアップを含め要求単位で既存の回数枠を使い、応答の使用量は `responses_ws_usage` に一度だけ記録します。入力、出力、合計、キャッシュ分の各値が不明なら null とし、切断、拒否、正常終了を分けます。金額の予約や課金の精算機能は含みません。`tokensPerMinute` または `tokenQuota` が有効な場合は、トークン計数を行える通常の HTTP 経路を使います。

## 段階的な有効化

1. 通常の公開手順で共通認証フラグメントを更新し、新しい中継イメージを機能無効のまま配備します。通常の POST、SSE、音声経路と Upgrade の 426 を確認します。
2. サービスのリソースグループで [内部 API](../api-gateway/responses-internal/main.bicep) を `connectFoundry=false` で配備します。入口証明、中継 ID のテナント・アプリ・主体、本人 Bearer、固定パス、判定専用 API の転送禁止、マスク処理を読み戻します。中継の ID は既存の監査用 ID を使います。
3. [専用 Product](../api-gateway/responses-internal/product.bicep) の所属を内部の 2 API に限定します。標準 Product の所属は変更しません。内部 API の `connectFoundry=true` を指定して接続先を更新したら、ポリシーと固定の Foundry 接続先を再照合します。
4. [監査中継の配備](../../infra/modules/audit/workloads.bicep)で `responsesGatewayAppId` に既存 Gateway の Entra API アプリ ID を渡します。対象のアプリケーション ID URI は `api://<GATEWAY_APPLICATION_ID>` です。マネージド ID が対象のトークンを取得できることを確認します。通常の配備でこの値を省略すると機能は無効に戻ります。
5. TLS 検査と IPS を維持し、ゲートウェイ経由で合成の通常生成、差分、ツール往復、マスク、監査、上限拒否、切断後の復旧を確認します。受入後、Enterprise の既存プロバイダーで `wire_api = "responses"` を維持し、`model_catalog_url` と同じ階層に `supports_websockets = true` を追加します。戻す場合は管理設定を元に戻し、中継を無効にしてから内部接続先を閉じます。

## 合成試験

リポジトリ直下から .NET 10 SDK で実行します。専用中継はメモリ上の WebSocket ペア、入口の試験はループバックの Kestrel を使います。

```sh
dotnet run --project apps/responses-relay/tests/ResponsesRelay.Tests.csproj --configuration Release
dotnet run --project apps/gateway-audit/relay/tests/GatewayAuditRelay.Tests.csproj --configuration Release
```

[Microsoft Foundry の WebSocket 仕様](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/websockets) · [OpenAI WebSocket Mode](https://developers.openai.com/api/docs/guides/websocket-mode) · [Codex の送信イベント](https://github.com/openai/codex/blob/rust-v0.178.0-alpha.5/codex-rs/codex-api/src/common.rs)
