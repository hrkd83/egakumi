# Key VaultとGraph OBOの容量

## Key Vault

公開TLS、業務用、APIMのNamed Valueに用途別のStandard Vaultを使います。Firewall 検査にはルート署名用と中間 CA 用の専用 Vault を作成します。 [Firewall CA の構成](../../architecture/firewall-ca-lifecycle.md) [Key Vaultのスロットリング対策](https://learn.microsoft.com/en-us/azure/key-vault/general/overview-throttling)

| 用途 | 容量確認 |
| --- | --- |
| 公開TLS用Vault | 証明書の発行・更新とApp Gatewayによる参照。更新、App Gateway増設、設定変更が重なる場合を確認する。 [App GatewayとKey Vault](https://learn.microsoft.com/en-us/azure/application-gateway/key-vault-certs) |
| APIM専用Vault | Named Valueに使う秘密の取得・更新。APIMの起動や設定更新の集中時に確認する |
| 業務用Vault | Portalの暗号化やBrokerの本人認証に必要な秘密の参照。更新とアプリの同時起動を確認する |

各Vaultの10秒ごとの操作数、429、p95・p99を記録します。 [Key Vaultのトランザクション上限](https://learn.microsoft.com/en-us/azure/key-vault/general/service-limits)

## Graph OBO

Credential BrokerのGraph OBOは専用ユーザー割り当てマネージドIDのフェデレーション資格情報を使用します。通常100 RPS・ストレス200 RPSの受入では、ACAのレプリカ起動時と定常時のトークン取得、Microsoft EntraのOBO交換、Graphの応答を個別に計測します。429発生率、p95・p99、期限や要求集中時の動作、条件付きアクセスの応答、失敗後の復旧を確認します。 [フェデレーション資格情報の登録](../../../setup/06-entra-api.md) · [Microsoft EntraのOBO](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow)
