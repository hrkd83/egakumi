# Claude Messages APIの追加

[運用手順](README.md) · [APIMの運用](apim.md)

## 構築後にClaudeをGUIで追加する

language用Foundry `aif-<stem>-language`（基盤出力の `foundryLanguage`）にClaudeモデルをデプロイし、Claude Codeから公開GatewayのAnthropic Messages APIを呼びます。初期構築後の作業です。ポータルの入力値と貼り付けるポリシーは[Claude Messagesの設定例](../../apps/api-gateway/policies/portal-examples/claude-messages.md)にあります。

1. **Microsoft Foundry → モデルカタログ → Claude → デプロイ**で、購入条件、リージョン、バージョン、使用枠とPrivate Link対応を確認し、デプロイ名とFoundryリソースのエンドポイントを控えます。 [FoundryでClaudeモデルを使う](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-claude)
2. **Foundryリソース → Access control (IAM)**で、APIMのシステム割り当てマネージドIDの推論権限を確認します。**API Management → Backends → Add**で `manual-claude-messages-backend` を作成し、FoundryのHTTPSオリジンを設定します。APIMから対象ホストがFoundryのPrivate Endpointへ解決し、HTTPSで接続できることを確認します。 [FoundryのEntra認証](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/configure-entra-id) · [直接接続の設定](../../apps/api-gateway/policies/portal-examples/claude-messages.md)
3. **API Management → APIs → Add API → HTTP**でID `manual-claude-messages`、サフィックス`models/claude`を設定し、購読を必須にします。 [HTTP APIの手動作成](https://learn.microsoft.com/en-us/azure/api-management/add-api-manually)
4. **API → All operations → Inbound processing → Code editor**に[Claudeの貼り付け用XML](../../apps/api-gateway/policies/portal-examples/claude-messages.xml)を保存してから、操作ID `messages`、`POST /v1/messages`を追加します。固定の下流パスは`/anthropic/v1/messages`です。`Calculate effective policy`で入口、認証、利用枠、監査、資格情報の除去、固定転送先を確認します。SSEではAPIMの`forward-request`を応答バッファなしに設定します。`count_tokens`は利用するモデルとクライアントで対応を確認した場合に追加します。 [Claudeで使えるAPI](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/claude-models)
5. **Products**で購読必須の`manual-model-users`を作成し、キーで提供するAPIを関連付けます。本人Bearerを提供する場合は、購読不要の`manual-entra-users`に対象APIを関連付けます。トークンはGateway APIの `Gateway.Invoke` 委任scopeを使います。期限切れ、scope不足、無効キーと有効Bearerの併送、許可外操作の拒否を確認します。公開状態は開発者ポータルへの表示設定です。実際のアクセス停止にはAPIとの関連付け解除や購読の停止を使います。 [APIMの購読とアクセス制御](https://learn.microsoft.com/en-us/azure/api-management/api-management-subscriptions)
6. **Application Gateway → Rules／Path map**で、Gateway用リスナーのClaudeのパスが既存のAPI用バックエンドに解決することを確認します。App GatewayからFirewall経由で監査用ACAにHTTPS 443で接続し、中継が内部APIMへHTTPS 443で転送します。共通WAFの `Prevention` と入口ヘッダーの上書き、SSEの応答バッファ無効化を確認します。誤検知を調整するときは、対象のパス・項目・ルールを絞ります。パス別WAFを使う場合も同じ中継を経由させます。 [通信経路と本文監査](../reference/audit/gateway-payload-audit-design.md#通信経路) · [WAFの関連付け](https://learn.microsoft.com/en-us/azure/web-application-firewall/ag/policy-overview)
7. **Claude Code**では`https://<GATEWAY_HOST>/models/claude`をGatewayのベースURLにし、購読キーまたはBearerとデプロイ名を設定します。MessagesのJSONとSSEを試し、`apim-request-id`から認証主体・操作・結果を調べ、取得できたFoundryの要求IDを照合します。Claudeの利用量はFoundry側の診断で確認します。 [Claude Codeの設定例](../../apps/api-gateway/policies/portal-examples/claude-messages.md) · [標準診断と監査ログの保管](../reference/audit/audit-log-design.md) · [Claude CodeのGateway設定](https://code.claude.com/docs/en/llm-gateway)

合成のJSONとSSEで、APIMの `apim-request-id` から監査IDを照合し、要求・応答の本文が `plat` の `gateway-audit-payload` に届くことを確認します。SSEは終端まで、本文は資格情報の除去まで確認します。HTTPの `Content-Encoding: gzip` や `br` は本文の採取対象外なので、提供するクライアントの送受信形式を公開前に確認します。 [本文監査の受入条件](../reference/audit/gateway-payload-audit-design.md#受入条件)

手動追加の所有者と変更履歴を運用台帳に記録します。基盤の再配備前は、API・Product・WAF・経路の差分を確認します。手動追加したAPI／モデルも、所有APIM・Foundry・RGを削除する`azd down`では撤去対象です。
