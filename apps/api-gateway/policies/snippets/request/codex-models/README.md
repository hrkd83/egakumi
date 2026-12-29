# Codex用モデル一覧

[OpenAI推論API](../../../../apis/openai-inference-v1.json)の `codex-models` 操作を公開する場合に、[APIポリシーの生成処理](../../../../api-publication.bicep)が[XML](codex-models.xml)と[同名C#](codex-models.cs)を [REST API の inbound](../../../api-templates/rest/rest.xml) に組み込む。既存の共通認証と回数制限を適用した後に、この操作だけで応答を完結させる。

- 公開経路の合成例は `GET /models/openai/v1/codex/models?client_version=0.178.0`。実際にはCodexが送る数字3区分のバージョンを使う。未指定、複数指定、その他のクエリ、不正形式は400。通常の `/models` とパスを分け、対象のプロバイダにだけクエリを含まない完全なHTTPS URLを `model_catalog_url` として配布する。
- `send-request` の `mode="new"` で、固定の内部窓口 `/internal/codex/models` に版、内部共有キー、共通認証結果から得た利用者または購読の情報を送る。要求本文、推論用のマスク指定、受信資格情報を転送しない。モデル提供元への推論要求は発生しない。
- Broker は言語用 Foundry から同期した Responses 対応の候補を基に、クライアント版に応じて一覧を返す。APIM は `models` 配列と各要素の空でない文字列 `slug` を確認し、空配列も含めて一覧をそのまま返す。応答の形式不備や内部認証失敗は502、無応答・一時的なサービス停止は503に整える。内部応答ヘッダーや生エラーを公開しない。

[OpenAIのカタログ実装仕様](https://developers.openai.com/codex/enterprise/roll-out-a-gateway#implement-the-catalog-endpoint)と[合成データを使うポリシー試験](../../../../../../tests/gateway/policies/test_codex_models.py)を参照。Azureへの配備とDesktop上の選択欄の確認は別途必要。
