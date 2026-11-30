# 13. 初回構築の受入を確認する

前：[12. Portalを配備](12-deploy-portal.md) · [README](../../README.md)

[基盤](08-build-infra.md)、[Entra登録](09-egakumi-portal.md)、[Gateway](11-deploy-gateway.md)、[Portal](12-deploy-portal.md)の各工程で成功を確認した環境を対象にします。企業ハブを使う場合は、個別配備前に[ハブ接続と経路](10-hub-spoke.md#業務経路と出口を確認する)を照合します。配備結果と実際のAPI・認証・運用の確認を、それぞれ記録します。

## 配備結果・公開DNS・TLS

1. `azd up`による共用基盤の構築、Gateway個別配備、Portal個別配備の終了コードがそれぞれ`0`であることを確認します。今回更新された`.local/<environment>/state/`の`latest.json`、`gateway-deployment.json`、`portal-deployment.json`を、対象Subscriptionとリソースグループに照合します。アプリの記録では`status: deployed`、Portalでは`publicHealthVerified: true`も確認します。
2. `state/public-dns.json`でGateway・Portal用Aエイリアスの接続先が、`latest.json`の`outputs.gateway.publicIpId`と一致することを確認します。Gateway・Portalの公開ホストを解決し、TLS証明書のSAN・信頼チェーン・有効期限を確認します。
3. Azure Portalで対象の5つのリソースグループ、APIM・Foundry・Document Intelligence・App Gateway、選択したモデル、Portal・Brokerの状態を確認します。Portal本体への切替後に公開`/api/health`がHTTP 200を返すことと、App GatewayのPortalバックエンドが正常であることを確認します。 [FoundryとDocument Intelligenceの配置](../reference/configuration/capacity/foundry.md)

## GatewayとPortalの実接続

| 確認範囲 | 合格を判断する操作 |
| --- | --- |
| Gateway認証 | 正規の購読キーと、`Gateway.Invoke`を持つ利用者のBearerで、対象APIの実応答を確認する。無効な認証が拒否されることも確認する |
| Gateway経由のGraph | キー経路でCredential本人確認とToolsのCM接続を確認し、Bearer経路ではAPIアプリを使うOBOで実際に利用者のGraph情報を取得する |
| Portal認証 | Microsoftサインインとサインアウト、許可されていないテナントの拒否を確認する |
| PortalでのAPI試用 | 利用者のBearerでAPIを呼ぶ。ログインと試用のOAuth戻り先、同一人物の照合、ログアウト後の失効を確認する |
| 例外発行の購読キー | APIMのDeveloper Portalが無効であることを確認する。基盤管理者が検証用の限定スコープで発行したキーで外部クライアントから呼び、対象外APIと停止後の利用が拒否されることを確認する |

対象APIの通常HTTP・SSE・WebSocket・MCPは、使う方式ごとに応答を確認します。 [統合試験の手順](../testing/integration-tests.md) · [Portal認証の試験](../testing/portal-authentication-tests.md)

`stg`では許可済みIPv4 CIDRからHTTPのHTTPSリダイレクトとHTTPSの正常応答を確認し、未許可の送信元からは両方に接続できないことを確認します。新しいセッションを使い、同じ許可済みの送信元で、API・Portalの両アプリへ `Gateway.Staging.Access` を割り当てた利用者のサインインと試用が成功し、割当のない利用者が拒否されることを確認します。例外発行キーの受入も許可済みの送信元で行います。

## 初回のネットワークと本文監査の受入

| 確認範囲 | 合格条件 |
| --- | --- |
| NSG・実効ルート | Private Endpoint用NSGで証明書用の受信優先度231〜233と監査用の237〜239が併存し、同一方向の優先度が重複していない。4つのACAの受送信の末尾Deny、App Gatewayから基盤Firewallを経由する監査中継・Portal宛、監査中継からAPIMへの直接HTTPSを照合する。APIM業務HTTPSへの未許可元からの直通と、Portal用ACAからBrokerへの直接接続は拒否される。 |
| TLS検査・基盤依存 | App Gatewayの監査中継・PortalのHTTPSプローブが正常。Firewallで両経路のTLS検査・IDPS設定を確認し、正規の正常通信を照合する。Private EndpointのDNS応答と、ACRからのイメージ取得、App／Jobの起動・スケール、SQL・Foundry・Document Intelligence・Event Hubsへの必要な通信を確認する。 |
| Private EndpointとVaultの権限 | 4用途のVaultのFQDNがそれぞれ自身のPEに解決される。APIMが専用VaultからNamed Valueを取得・更新でき、業務用・公開TLS用・OBO署名用VaultからのSecret読取は拒否される。Brokerは専用Vaultの共有鍵で起動し、専用Vaultの他Secretの読取は拒否される。公開TLS Jobの初回発行とApp Gatewayへの証明書反映も確認する。 |
| 通常HTTP・長時間SSE | 代表APIで合成入力と実際に返ったJSON・SSEの内容を記録する。SSEは標準HTTPS 443の実経路で240秒超と15分の配信を確認し、終端まで完走する。途中切断は正常終了と区別できる。App Gatewayが入口証明を設定して正規の要求を通すことと、APIM側のポリシー試験で入口証明が成立しない要求を403で拒否することは個別に確認する。 |
| Event HubsからWORMへの保存 | 一時付与のStorage権限を回収した状態で、Event Hubs Captureが`plat`の`gateway-audit-payload`へAvroを書き込み、索引Jobの結果から対象Blobを特定できる。APIM・App Gatewayの相関情報と監査IDを照合し、合成のJSON・SSEの入出力、連番、終端を読み戻せる。合成の資格情報が保管内容や監視ログに残らず、対象プロファイルのLocked WORM保持設定が適用されている。 |
| 同じ環境での再開 | [基盤構築の再開手順](08-build-infra.md#本文監査の初回構築)に沿って配備し、既存のPE、Vault、APIMの参照と公開HTTPSを維持できる。既存のSecretを使う再実行で不要なSecretの版を作成しない。 |

本文と接続の保護証跡は`.local/<environment>/evidence/`へ保存します。試験本文には合成データを使います。 [ネットワークの受入条件](../testing/network-security-validation.md#実環境の受入確認) · [本文監査の受入条件](../reference/audit/gateway-payload-audit-design.md#受入条件) · [性能目標](../testing/gateway-capacity.md#azureでの受入目標)

Locked WORMは試験環境でも有効です。撤去の計画は対象プロファイルの保持期間に合わせます。 [監査Blobの保持設定](../../infra/config/capacity/storage.json)

## 監視・保守の受入

- 通知先を使う場合は初回確認とテスト通知の受信を確認します。証明書専用ACA Jobの初回発行と定期更新設定、DNS用UAMIの関連付け・DNS側RBACを確認します。 [証明書用Job](../operations/certificate-jobs.md)

確認結果は同じ環境の保護領域に保存します。運用は[更新と運用](../operations/README.md)、構築試験が終わって資源を削除する場合は[撤去手順](../operations/teardown.md#撤去する)へ進みます。
