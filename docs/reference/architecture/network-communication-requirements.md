# 通信要件とネットワークの設計前提

[基盤仕様](platform.md) · [NSG設計](network-security-design.md) · [Firewall Policy設計](firewall-policy-design.md) · [検証と実証結果の管理](../../testing/network-security-validation.md)

本書は、現在の構築資材が必要とする業務・保守・Azure基盤通信の参照元である。同一の接続を複数のAPIが使う場合は通信を共通化し、APIごとにNSGのポートを追加しない。HTTP、SSE、WebSocket、MCPのAPI契約と公開範囲は、[API定義](../../../apps/api-gateway/apis/)と[API設計](../gateway/api-contracts.md)を参照する。

`FLOW-...`は通信要件のIDであり、Azureのルール名ではない。NSG設計の各レコードとFirewall設計の各レコードから同じIDを参照する。終端Denyと既定規則は通信そのものではなく制御方針であるため、NSG側の`POLICY-...`で記録する。通信IDの行にある「FW」は現在の構築経路でFirewallを通過する区間だけを示す。

## 設計前提と判断

| 判断 | 採用する設計 | 理由と境界 |
| --- | --- | --- |
| 初期ネットワーク | 独立VNetと用途別のサブネット・NSG・ルートテーブル | AppGW、APIM、Private Endpoint、Windows管理VM、Linuxビルドワーカー、各ACA環境、構築時に配備するBastionへNSGを関連付ける。AzureFirewallSubnetには顧客NSGを関連付けない |
| 標準管理経路 | Bastionまたは承認済みの既存踏み台から、Windows管理VMのプライベートIPへRDP 3389 | 管理VMの受信元は、配備するBastionのサブネットまたは `management.rdpSourceCidrs`。ゲストの本人ログインにはEntra認証と作業時間中のVMログイン権限を用いる。 [Bastion の NSG](../../operations/network-security-groups.md#azure-bastionbastion) |
| 固定ルール集合 | NSGとFirewallの名称・優先度・用途を資材で固定 | ルール作成の条件は資材にあり、構築した資源のアドレスを設定する |
| 公開入口 | AppGWのHTTP80とHTTPS443 | HTTPはHTTPSへのリダイレクト用。全プロファイルの初期許可元は `0.0.0.0/0`。環境ごとの制限は構築後に設定する |
| AppGWのバックエンド | 監査中継とPortalのACA入口へHTTPS443 | AppGWで再暗号化し、Firewall PremiumでTLS検査後に再暗号化する。 |
| APIMからの接続 | Foundry・Key Vault PE、BrokerのACA入口等へHTTPS443 | AppGWのバックエンド設定とは別接続。サービスのHTTPS契約と認証を維持する |
| L7入口保護 | AppGWが`X-Core-L7-Ingress`を上書きし、APIMが検査 | 入口の証明は公開文書・paramsへ記載しない。業務APIの認可には別途Bearerまたは例外発行の購読キーを使う |
| 標準DNS | VNetとFirewallの上流DNSをAzure提供DNSへ固定。Firewall DNS proxyを保持 | DNS変更入力と初期カスタムDNS用NSG規則を設けない。Azure提供DNSのNSG例外を、他のDNSや全宛先53番へ一般化しない |
| 標準時刻 | APIMの外部NTP、Windows管理VMのAzureホスト時刻連携 | APIMはNSG328でInternet宛UDP123、FirewallでAPIMサブネットからUDP123を許可。Windowsゲストの時刻同期状態と精度は受入で確認する。 [基盤の時刻連携](platform-communications.md#管理vmのazureホスト時刻とapimの外部ntp) |
| 明示Allowと既定許可 | Portal用・Broker用のACA両方向は必要通信を許可して末尾で拒否 | ACAの許可は同一サブネットの基盤通信、Azure製品基盤と用途別の経路に明示する。AppGWとPEのOutboundはAzure既定規則を使う |
| 共有SQLの接続方式 | Proxy固定、SQL PEへTCP1433で直接接続 | ACAと管理VMからSQL PEへのネットワーク許可をTCP1433に絞る。 [Proxy採用理由](sql-connectivity.md) |
| Firewallの記録範囲 | 実際にFirewallを通る通信だけをルールにする | PEへ直接接続するSQL/Key Vault等に、将来の迂回を想定したFW規則を置かない。通信要件は本書で記録する |
| 引渡し後の企業接続 | ハブ＆スポーク、中央DNS、企業NTP、許可元IPを手動で調整 | 初期構築の固定資材を企業設定の再適用手段としない。再実行は手動変更を戻し得るため、必要になった場合は別途差分と所有範囲を確認する |

設定・経路の実装元は[network.bicep](../../../infra/modules/network/network.bicep)、[network-bindings.bicep](../../../infra/modules/network/network-bindings.bicep)、[Portalの経路binding](../../../infra/modules/network/portal-network-bindings.bicep)である。[ハブ＆スポーク移行手順](../../tips/hub-spoke.md)は、初期要件と企業側変更の所有範囲を分けて読む。

業務用・APIM専用・公開TLS用の各Key VaultにPrivate Endpointを作り、同じ `privatelink.vaultcore.azure.net` ゾーンへ各Vaultのレコードを登録する。 [証明書用Jobの通信](../../operations/certificate-jobs.md)

## 主な業務経路

```mermaid
flowchart LR
    Client[利用端末] -->|HTTPS/WSS 443| GW["App Gateway<br/>AppGatewaySubnet"]
    GW -->|HTTPS/WSS 443| FW["Azure Firewall Premium / TLS検査<br/>AzureFirewallSubnet"]
    FW -->|HTTPS/WSS 443| Audit["本文監査中継 / 専用ACA<br/>AuditRelaySubnet"]
    Audit -->|HTTPS/WSS 443・直接| APIM["内部APIM<br/>ApiManagementSubnet"]
    FW -->|HTTPS443| Portal["公開Portal / Portal用ACA<br/>PortalSubnet"]
    APIM -->|HTTPS443・直接| Foundry["Foundry PE<br/>PrivateEndpointSubnet"]
    APIM -->|HTTPS443・Broker内部VIP| Broker["Broker / 専用ACA<br/>CredentialBrokerSubnet"]
    APIM -->|切替時・HTTPS/WSS 443| Relay["PII専用中継 / 内部ACA<br/>PiiMaskingSubnet"]
    Relay -->|HTTPS443・PE| PII
    Relay -->|HTTPS/WSS 443・PE| Inference["Foundry Language・Creative 推論"]
    Admin["Windows管理VM<br/>ManagementSubnet"] -->|TCP1433・直接| SQL["SQL PE<br/>PrivateEndpointSubnet"]
    Profile -->|TCP1433・直接| SQL
    Broker -->|TCP1433・直接| SQL
    Broker -->|HTTPS443・PE| PII["Language・PII 検査記録用 Cosmos DB"]
    Broker -->|HTTPS443・直接| KV["Key Vault PE<br/>PrivateEndpointSubnet"]
    Portal -->|HTTPS443・公開Gatewayへ| FW
    FW -->|HTTPS443・送信元変換後| GW
```

AppGWは監査中継とPortal用ACAの内部VIPの `/32` 宛UDRでFirewallを経由する。FirewallのApplication RuleがSNATするため、監査中継のTLS応答はFirewallのIPへVNet経路で戻る。監査中継はVNet内でAPIMの内部VIPへ、APIMはBrokerの内部VIPへ直接接続する。

APIM、管理VM、ビルドワーカー、ACAの外部向け通信は各デフォルトUDRでFirewallを経由する。ただしVNet内・PE宛などの、より具体的なシステム経路が優先される区間と、APIM管理用`ApiManagement → Internet`のUDRは別扱いである。PEサブネットにルートテーブルは関連付けず、`privateEndpointNetworkPolicies: NetworkSecurityGroupEnabled`で対向NSGを評価する。経路とNSGのどちらか一方だけで成立を判定しない。

NSGはstatefulである。許可された接続への応答に逆向きの新規Allowを追加する必要はない。APIM内同期やPortalから公開Gatewayへ送る要求は、新たな接続なので別の通信要件として扱う。

## 公開入口と業務・内部接続

「送信元 → 宛先」は接続を開始する主体を示す。ACAの80/443は環境入口のポートであり、内部のNodePortやコンテナーのtargetPortとは区別する。

| 通信ID | 送信元 → 宛先 | プロトコル・宛先ポート | 用途 | 経路・制御 |
| --- | --- | --- | --- | --- |
| <a id="flow-client-http"></a>`FLOW-CLIENT-HTTP` | 公開クライアント → AppGW | TCP80 / HTTP | HTTPS入口へのリダイレクト | AppGW Inbound NSG。初期許可元は `0.0.0.0/0`。FW非通過 |
| <a id="flow-client-https"></a>`FLOW-CLIENT-HTTPS` | 公開クライアント → AppGW | TCP443 / HTTPS、WSS | API、SSE、WebSocket、MCP、Portal | AppGW Inbound NSGとWAF。初期許可元は `0.0.0.0/0` |
| <a id="flow-firewall-public-appgw"></a>`FLOW-FIREWALL-PUBLIC-APPGW` | 構築Firewallのpublic IP → AppGW | TCP443 / HTTPS | Portalや管理VMから公開Gatewayを呼ぶ際のFirewall送信元変換 | AppGW Inbound NSGでこの基盤自身のFirewall IPを許可する。PortalのサインインとAPI呼出しではそれぞれの認可を適用する |
| <a id="flow-appgw-apim"></a>`FLOW-APPGW-APIM` | AppGW → Firewall → 本文監査中継 | TCP443 / HTTPS、WSS | API転送と監査中継のhealth probe | 監査ACA VIP宛UDRでFWへ送り、ACA FQDNでTLS検査。監査ACA Inboundの送信元はFirewallサブネット |
| `FLOW-AUDIT-APIM` | 本文監査中継 → APIM内部VIP | TCP443 / HTTPS、WSS | APIMへの固定上流、APIM標準Gateway FQDNを検証 | VNet直接。APIM業務443の受信元は中継専用の `AuditRelaySubnet` |
| `FLOW-AUDIT-EVENT-HUBS` | 本文監査中継 → 専用Event HubsのPE | TCP443 / AMQP over WebSockets | 本文イベントの送信 | PE直接、中継IDの送信権限 |
| `FLOW-AUDIT-STORAGE` | 索引Job → プラットフォーム監査BlobのPE | TCP443 / HTTPS | Capture成果物の参照、索引と状態の入出力 | PE直接、索引Job用IDのコンテナーごとの権限 |
| <a id="flow-appgw-aca"></a>`FLOW-APPGW-ACA` | AppGW → Portal用ACAの内部VIP | TCP443 / HTTPS。ACA NSGは443と31443 | Portal転送と`/api/health`のprobe | VIP宛UDRでFWへ送り、Portal FQDNでTLS検査。PortalのACA Inboundの送信元はFirewallサブネット |
| <a id="flow-appgw-kv"></a>`FLOW-APPGW-KV` | AppGW → 公開TLS用Key Vault PE | TCP443 / HTTPS | 公開リスナー証明書のPFX secretを参照 | PE直接。AppGW Outbound、PE Inbound、対象secretの読取 |
| <a id="flow-apim-foundry"></a>`FLOW-APIM-FOUNDRY` | APIM → Foundry PE群 | TCP443 / HTTPS、WSS | モデル、音声、PII、文書解析等の上流API | PE直接。APIM Outbound、PE Inbound。API認可は別条件 |
| <a id="flow-apim-broker"></a>`FLOW-APIM-BROKER` | APIM → 専用ACA内部VIPのCredential Broker | TCP443 / HTTPS。Broker NSGは443と31443 | 本人確認、CM、本人トークンのOBO交換 | VNet直接。APIM Outboundの宛先はBroker VIP、Brokerの業務InboundはAPIMサブネット |
| <a id="flow-apim-kv"></a>`FLOW-APIM-KV` | APIM → APIM専用Key Vault PE | TCP443 / HTTPS | Named Valueに対応する入口、Brokerと所有者チケットの秘密を参照 | PE直接。APIM Outbound、PE Inbound、専用VaultのRBAC。Brokerから同じVaultへは共有鍵のSecretだけを読める。APIMのサーバー証明書はAzure管理の標準証明書 |
| <a id="flow-aca-kv"></a>`FLOW-ACA-KV` | ACA App/Job → 業務用Key Vault PE | TCP443 / HTTPS | Portal、Broker等の用途別の秘密と暗号化鍵 | PE直接。ACA Outbound、PE Inbound、実行IDの対象オブジェクト権限 |
| <a id="flow-aca-sql"></a>`FLOW-ACA-SQL` | ACA App/Job → SQL PE群 | TCP1433、SQL接続時のTLS | 本人接続、Portal認証と試用、schema初期化・更新 | PE直接。ACA Outbound、PE Inbound。SQL権限は用途別の実行IDへ割り当てる |
| <a id="flow-broker-pii"></a>`FLOW-BROKER-PII` | Broker → Language と Cosmos DB の PE | TCP443 / HTTPS | 入力断片の検査、検査済み範囲の読み書き | VNet 直接。Broker の実行 ID を使い、Cosmos DB は HTTPS の Gateway モードで接続する |
| `FLOW-APIM-PII` | APIM → PII専用ACAの内部VIP | TCP443 / HTTPS、WSS | [切替対象のREST・Responses WebSocket](responses-websocket-and-pii.md) | 専用のPrivate DNSで解決する。送信先は内部VIPの `/32`、アプリの受信元はAPIMサブネットのみ |
| `FLOW-PII-FOUNDRY` | PII専用ACA → Language・CreativeのPE | TCP443 / HTTPS、WSS | Languageの検出、推論APIへの転送 | PEの全NICの実アドレスを `/32` で両端のNSGに指定する。音声系は対象外 |
| `FLOW-PII-RECEIPTS` | PII専用ACA → 検査記録用Cosmos DBのPE | TCP443 / HTTPS | 検査記録の照合と更新 | 実行IDで対象コンテナーへ接続する |
| `FLOW-PII-PLATFORM` | PII専用ACA → Vault・ACRのPE | TCP443 / HTTPS | API用・業務用Vaultから鍵を参照し、ACRからイメージを取得する | 実行IDとイメージ取得用IDを分離する。ACA基盤の外向き通信は専用の既定経路と `rcg-pii` で制限する |
| <a id="flow-aca-acr"></a>`FLOW-ACA-ACR` | ACA → 構築ACR PEの全IP | TCP443 / HTTPS | App/Jobイメージ取得 | PE直接。login/dataのPE全IPを両NSGへ設定 |
| <a id="flow-aca-appgw"></a>`FLOW-ACA-APPGW` | Portal用ACA → 構築AppGW public IP | TCP443 / HTTPS、WSS | Portalサーバーから公開Gateway APIを呼ぶ | FW経由。Portal用ACA Outbound、AppGW Inbound |

AppGWは公開TLSを終端してWAFで検査し、Firewall経由で監査中継とPortalへHTTPS 443で転送する。Firewallはその2経路で復号・検査し、それぞれのバックエンドとTLSを確立する。中継からAPIMへはVNet内で直接TLSを確立する。APIMから上流への通信およびACAの外部接続は、それぞれのルートと認証に従う。 [FirewallのTLS検査設計](firewall-policy-design.md)

AppGWのヘッダー書き換え構成には入口証明が含まれる。AppGW構成の読取権限は、配備や証明書更新時のバックエンド検証を担当する主体に絞る。受入では `Microsoft.Network/applicationGateways/read` の直接・継承割当を確認し、日常のログ調査に必要な権限は対象のLog Analyticsに付与する。 [AppGW APIの構成読取](https://learn.microsoft.com/en-us/rest/api/application-gateway/application-gateways/get?view=rest-application-gateway-2025-05-01#applicationgatewayheaderconfiguration) · [証明書更新の専用ロール](../../../infra/modules/firewall-ca/core-control-plane.bicep)

証明書用ACAの専用経路は[証明書Job](../../operations/certificate-jobs.md)、監査の送信先は[監査設計](../audit/audit-log-design.md)を参照する。

### ACA 環境内の暗号化

Portal、Credential Broker、本文監査、PII専用中継、公開 TLS 更新 Job、Firewall CA 更新 Job の全環境で `peerTrafficConfiguration.encryption.enabled` を有効にする。ACA が管理する環境専用の証明書で、Ingress プロキシからワークロードまでと、同一環境のアプリ間通信を暗号化する。各アプリはコンテナー内のポートで待ち受け、ACA の Ingress は HTTPS を使用する。 [ACA 環境内の TLS 暗号化](https://learn.microsoft.com/en-us/azure/container-apps/ingress-environment-configuration#peer-to-peer-encryption-in-the-azure-container-apps-environment)

別環境・別サービスとの接続は各経路の HTTPS、WSS、SQL の TLS を使う。アプリのアクセス権限は引き続き Entra、アプリ側の認可、NSG で制御する。ACA のポートに対する HTTP ヘルスプローブ、ローカルの管理 ID エンドポイント、Azure 提供 DNS の名前解決はプラットフォームの経路として扱う。 [ACA の正常性プローブ](https://learn.microsoft.com/en-us/azure/container-apps/health-probes)

## 管理VMからの保守接続

| 通信ID | 送信元 → 宛先 | プロトコル・宛先ポート | 用途 | 経路・制御 |
| --- | --- | --- | --- | --- |
| <a id="flow-mgmt-rdp"></a>`FLOW-MGMT-RDP` | 配備するBastionのサブネットまたは既存踏み台の承認済みCIDR → 管理VMのプライベートIP `/32` | TCP3389 / RDP | 担当者本人のWindows管理VMログイン | 管理VM Inbound 210で `/32` に限定。Entraログイン権限は作業時間に付与 |
| <a id="flow-mgmt-kv"></a>`FLOW-MGMT-KV` | 管理VM → 業務用・APIM専用Key Vault PE | TCP443 / HTTPS | Vaultの保守と許可されたメタデータの確認 | PE直接。管理VM Outbound、PE Inbound、担当者本人への期限付き権限 |
| <a id="flow-mgmt-foundry"></a>`FLOW-MGMT-FOUNDRY` | 管理VM → Foundry PE群 | TCP443 / HTTPS | Foundryデータ面の保守 | PE直接。管理VM Outbound、PE Inbound。ARM管理は別接続 |
| <a id="flow-mgmt-sql"></a>`FLOW-MGMT-SQL` | 管理VM → SQL PE群 | TCP1433、SQL接続時のTLS | 構築Gateway/PortalのDB直接保守 | PE直接。管理VM Outbound、PE Inbound。担当者本人のEntra認証、作業期間中の対象DB内の権限、対応するWindows SQLクライアントが必要 |
| <a id="flow-mgmt-apim"></a>`FLOW-MGMT-APIM` | 管理VM → 公開Gateway、APIM管理用ARM | TCP443 / HTTPS | 業務APIの保守確認とAPIMの管理 | Gatewayの業務疎通はAppGW・Firewall・中継を経由する。APIM管理操作はAzureの管理面を使う |
| <a id="flow-mgmt-portal"></a>`FLOW-MGMT-PORTAL` | 許可された保守端末 → Portal公開FQDN | TCP443 / HTTPS | 公開ヘルスとサインインの確認 | 管理VMからはFirewallのFQDN許可を経由し、公開AppGWのWAFを通る。バックエンド正常性はAzure管理面で確認 |
| <a id="flow-mgmt-audit-platform"></a>`FLOW-MGMT-AUDIT-PLATFORM` | 管理VM → 基盤監査Storage（`collectPlatform`）のBlob PE群 | TCP443 / HTTPS | APIM、Firewall、WAFなどの基盤監査Blobの閲覧 | PE直接。管理VM Outbound227、PE Inbound229。構築コンテナー単位の読取権限 |
| <a id="flow-mgmt-audit-foundry"></a>`FLOW-MGMT-AUDIT-FOUNDRY` | 管理VM → collectFoundry監査StorageのBlob PE群 | TCP443 / HTTPS | Foundry側監査Blobの閲覧 | PE直接。管理VM Outbound228、PE Inbound230。Foundry APIへの接続とは別 |
| <a id="flow-mgmt-maintenance"></a>`FLOW-MGMT-MAINTENANCE` | 管理VM → 維持管理資料専用StorageのBlob PE | TCP443 / HTTPS | 担当者本人が維持管理資料の最新世代を取得・更新 | PE直接。管理VM Outbound229、PE Inbound246。`maintenance` コンテナーでEntra本人に読み取り・更新の権限を付与 |
| <a id="flow-mgmt-aca-dev"></a>`FLOW-MGMT-ACA-DEV` | 管理VM → 構築リージョンのACA Dev gateway | TCP443 / HTTPS、WSS | 対象App・Jobの期限付きライブ取得、App exec | FW経由。NSGのInternet443とFWの単一リージョン宛FQDN規則。本人のARMトークン、対象App・Jobへの時限RBAC、対象実行の存続が必要 |

保守操作の権限とclientは[管理VMの保守操作](../../operations/management-client.md#管理vmから保守データを取得する)を参照する。NSGのTCP1433/443許可だけで、SQL保守、Blob閲覧、ACA execが認可されるわけではない。手動Jobのログ確認のためだけにDDLや初期データ更新を再実行しない。

## 一時Linuxワーカーのプライベート接続

| 通信ID | 送信元 → 宛先 | プロトコル・宛先ポート | 用途・制御 |
| --- | --- | --- | --- |
| <a id="flow-build-acr"></a>`FLOW-BUILD-ACR` | `build` → ACR registry・dataの各PE IP | TCP443 / HTTPS | イメージ配備。PE直接、ワーカー側OutboundとPE側Inboundで許可 |
| <a id="flow-build-certificate-receipt"></a>`FLOW-BUILD-CERTIFICATE-RECEIPT` | `build` → 証明書結果StorageのBlob PE | TCP443 / HTTPS | 一時ワーカーによる発行結果の取得。PE直接、専用の読取IDを使用 |

`build` は全受信を終端Denyで拒否する。ワーカーはComputeのManaged Run CommandとローカルIMDSを使用し、作業を終えると削除する。

## Azure製品の仕様上の通信

ここではサービス・タグを宛先分類に使う。タグは構築資源1件への限定ではなくAzureが管理する範囲であり、NSGのAllowと後段のFQDN規則・サービス認可を区別する。

| 通信ID | 送信元 → 宛先 | プロトコル・宛先ポート | 用途・境界 |
| --- | --- | --- | --- |
| <a id="flow-appgw-gateway-manager"></a>`FLOW-APPGW-GATEWAY-MANAGER` | GatewayManager → AppGW | TCP65200–65535 | 採用AppGW v2の基盤管理Inbound。業務リスナーと別。FW非通過 |
| <a id="flow-appgw-load-balancer"></a>`FLOW-APPGW-LOAD-BALANCER` | AzureLoadBalancer → AppGW | NSGは全プロトコル・全ポート | 基盤probe用の常設Allow。タグ内を広く許可する採用判断であり、全ポートで業務通信が発生するという意味ではない |
| <a id="flow-apim-management"></a>`FLOW-APIM-MANAGEMENT` | ApiManagement → APIM | TCP3443 | classic APIMの管理通信。管理専用UDRと復路も確認 |
| <a id="flow-apim-load-balancer"></a>`FLOW-APIM-LOAD-BALANCER` | AzureLoadBalancer → APIM | TCP6390、6391 | Classic APIMの基盤の正常性プローブと、任意の個別マシンの正常性監視。 [Classic APIMの必要なポート](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference#required-ports) |
| <a id="flow-apim-counter-sync"></a>`FLOW-APIM-COUNTER-SYNC` | APIMインスタンス間 | UDP4290 | rate-limit counter同期。APIM両方向NSG。FW非通過 |
| <a id="flow-apim-internal-cache"></a>`FLOW-APIM-INTERNAL-CACHE` | APIMインスタンス間 | TCP6381–6383 | 内部cache依存。APIM両方向NSG。FW非通過 |
| <a id="flow-apim-storage"></a>`FLOW-APIM-STORAGE` | APIM → `Storage.<APIMリージョン>` | TCP443 / HTTPS | APIMの基盤Storage。FW経由 |
| <a id="flow-apim-sql-platform"></a>`FLOW-APIM-SQL-PLATFORM` | APIM → `Sql.<APIMリージョン>` | TCP1433 | APIMの基盤SQL。FW経由 |
| <a id="flow-apim-kv-platform"></a>`FLOW-APIM-KV-PLATFORM` | APIM → AzureKeyVaultタグ | TCP443 / HTTPS | APIMの製品基盤依存。バックエンド資格情報のNamed ValueはAPIM専用VaultのSecretを使う |
| <a id="flow-apim-monitor"></a>`FLOW-APIM-MONITOR` | APIM → AzureMonitorタグ | TCP1886、443 | 監視・診断。FW経由 |
| <a id="flow-apim-entra"></a>`FLOW-APIM-ENTRA` | APIM → AzureActiveDirectoryタグ | TCP443 / HTTPS | Entra認証・ID基盤。FW経由 |
| <a id="flow-apim-credential-manager"></a>`FLOW-APIM-CREDENTIAL-MANAGER` | APIM → AzureConnectorsタグ | TCP443 / HTTPS | CMの接続基盤。FW経由。利用する本人OAuth providerは別に整理 |
| <a id="flow-apim-internet"></a>`FLOW-APIM-INTERNET` | APIM → Internetタグ | TCP80、443 | APIM NSG側の外向き許可枠。FWは下表の具体的なFQDN用途で制限。全Internet宛がFWでAllowになるわけではない |
| <a id="flow-apim-ntp"></a>`FLOW-APIM-NTP` | APIM → 外部時刻源 | UDP123 | FW経由。NSGはInternet、FW宛先は`*`。DNS回答差で時刻同期を遮断しない。内部daemonの可視性とAPIMの時刻応答を区別 |
| <a id="flow-aca-load-balancer"></a>`FLOW-ACA-LOAD-BALANCER` | AzureLoadBalancer → ACAサブネット | TCP30000–32767 | ACA基盤probe。FW非通過 |
| <a id="flow-aca-internal"></a>`FLOW-ACA-INTERNAL` | ACAサブネット内 → 同サブネット | 全プロトコル・全ポート | managed基盤の内部通信。同じACAサブネット内の両方向を明示許可する。 |
| <a id="flow-aca-arm"></a>`FLOW-ACA-ARM` | Broker用ACA → ARM | TCP443 / HTTPS | Credential Managerの操作と照合。FW経由 |
| <a id="flow-aca-entra"></a>`FLOW-ACA-ENTRA` | ACA → Entra ID基盤 | TCP443 / HTTPS | 用途別のマネージドIDを使ったPortalの認可コード交換、BrokerのOBOによるGraphアクセストークン取得。既存の`AzureActiveDirectory`サービス タグにEntraサインインとMicrosoft Graphが含まれる。 [Azureサービス タグ](https://learn.microsoft.com/en-us/azure/virtual-network/service-tags-overview) |
| <a id="flow-aca-monitor"></a>`FLOW-ACA-MONITOR` | ACA → AzureMonitorタグ | TCP443 / HTTPS | 監視・ログ送信。FW経由 |
| <a id="flow-aca-mcr"></a>`FLOW-ACA-MCR` | ACA → Microsoft Container Registry | TCP443 / HTTPS | Microsoft提供イメージ取得。FW経由。構築ACR PEとは別 |
| <a id="flow-aca-platform-packages"></a>`FLOW-ACA-PLATFORM-PACKAGES` | ACA → AzureFrontDoor.FirstPartyと基盤パッケージ配布先 | TCP443 / HTTPS | CDN経由のパッケージも含め、NSGから構築Firewallへ到達させる。Firewallの許可済みFQDNに限定する |
| <a id="flow-aca-managed-identity-upstream"></a>`FLOW-ACA-MANAGED-IDENTITY-UPSTREAM` | ACA基盤 → 管理IDの上流サービス | TCP443 / HTTPS | managed基盤側の依存先。FWの承認FQDNで扱う。AppからIDENTITY_ENDPOINTへのローカルtoken取得とは別 |
| <a id="flow-mgmt-arm"></a>`FLOW-MGMT-ARM` | 管理VM → AzureResourceManagerタグ | TCP443 / HTTPS | VM/ACA等の管理、token発行API、Azure DNSによる証明書更新。FW経由 |
| <a id="flow-mgmt-entra"></a>`FLOW-MGMT-ENTRA` | 管理VM → AzureActiveDirectoryタグ | TCP443 / HTTPS | Entraの本人認証とAzure CLI認証。FW経由 |
| <a id="flow-mgmt-monitor"></a>`FLOW-MGMT-MONITOR` | 管理VM → AzureMonitorタグ | TCP443 / HTTPS | AMA送信・保存ログ照会。FW経由。監査Blob PE閲覧とは別 |
| <a id="flow-mgmt-windows-activation"></a>`FLOW-MGMT-WINDOWS-ACTIVATION` | 管理VM → Azure Windows KMS | TCP1688 | Windowsライセンス認証。NSGはAzureCloudタグ、FWは公式KMSの名前を指定 |
| <a id="flow-mgmt-internet"></a>`FLOW-MGMT-INTERNET` | 管理VM → Internetタグ | TCP80、443 | NSG側の外向き許可枠。FWはWindows Update、EntraのWindows参加、配備ツールとソースの配布、CA検証、ACA Dev等に限定 |

APIM のレート制限カウンター同期（UDP 4290）と内部キャッシュ（TCP 6381–6383）は APIM サブネット内に限定する。Microsoft の通信要件には暗号化の有無が記載されていない。業務クライアントから APIM への HTTPS や APIM のバックエンド TLS は、それぞれ別の接続で確認する。 [Classic APIM のポート要件](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference#required-ports)

## Firewallを通る外部HTTP/HTTPSの用途分割

`AzureActiveDirectory`タグはサインインとMicrosoft Graphを含む。ACAパッケージのCDN宛はNSGの公開TCP443枠とFirewallのFQDN規則で制御する。[サービス・タグの仕様](https://learn.microsoft.com/en-us/azure/virtual-network/service-tags-overview) · [ACAのFirewall要件](https://learn.microsoft.com/en-us/azure/container-apps/use-azure-firewall)

下表の宛先群は、[Firewallの規則と通信対応](firewall-policy-design.md#ルールと通信要件の対応)でFQDN・protocol・port・collectionへ対応付ける。Network Ruleに先に一致する接続もあるため、各Application Ruleが必ずhitするという前提を置かない。

| 通信ID | 送信元 | 用途・宛先選択 | NSG側の許可枠 |
| --- | --- | --- | --- |
| <a id="flow-apim-certificate-validation"></a>`FLOW-APIM-CERTIFICATE-VALIDATION` | APIM | Azure基盤の証明書確認互換として維持する7宛先のOCSP/CRL等。7宛先すべてへの実通信発生を意味しない | APIM Internet TCP80/443 |
| <a id="flow-apim-windows-update"></a>`FLOW-APIM-WINDOWS-UPDATE` | APIM | Windows Update依存 | APIM Internet TCP80/443 |
| <a id="flow-apim-microsoft-redirect"></a>`FLOW-APIM-MICROSOFT-REDIRECT` | APIM | Microsoftの基盤redirect依存 | APIM Internet TCP80/443 |
| <a id="flow-apim-monitor-ingestion"></a>`FLOW-APIM-MONITOR-INGESTION` | APIM | Azure Public の監視用共通 FQDN への HTTPS | APIM AzureMonitor または Internet TCP443 |
| <a id="flow-apim-monitor-eventhub"></a>`FLOW-APIM-MONITOR-EVENTHUB` | APIM | Azure Monitor の標準診断用に確認した単一の Event Hubs 名前空間への HTTPS | APIM Internet TCP443 |
| <a id="flow-apim-platform-diagnostics"></a>`FLOW-APIM-PLATFORM-DIAGNOSTICS` | APIM | Azure基盤診断先 | APIM Internet TCP443 |
| <a id="flow-apim-windows-defender"></a>`FLOW-APIM-WINDOWS-DEFENDER` | APIM | Defender基盤更新・配布先 | APIM Internet TCP443 |
| <a id="flow-apim-portal-diagnostics"></a>`FLOW-APIM-PORTAL-DIAGNOSTICS` | APIM | Microsoft管理Portalの診断先 | APIM Internet TCP443 |
| <a id="flow-apim-approved-services"></a>`FLOW-APIM-APPROVED-SERVICES` | APIM | 検証済みAPI backend、本人OAuth identity endpoint等から生成した承認FQDN | APIM Internet TCP443。資源/業務設定から宛先を生成し、任意FW追加入力は使わない |
| <a id="flow-mgmt-certificate-validation"></a>`FLOW-MGMT-CERTIFICATE-VALIDATION` | 管理VM | 公開CAの7宛先へのOCSP/CRL等の証明書検証。ACME発行先は別行で管理 | 管理VM Internet TCP80/443 |
| <a id="flow-mgmt-windows-update"></a>`FLOW-MGMT-WINDOWS-UPDATE` | 管理VM | `WindowsUpdate` FQDNタグ | 管理VM Internet TCP443 |
| <a id="flow-mgmt-windows-entra"></a>`FLOW-MGMT-WINDOWS-ENTRA` | 管理VM | WindowsのEntra参加、本人ログイン、認証画面の配布先 | 管理VM Internet TCP443 |
| <a id="flow-mgmt-azure-cli-installer"></a>`FLOW-MGMT-AZURE-CLI-INSTALLER` | 管理VM | Azure CLIの公式MSI配布先 | 管理VM Internet TCP443 |
| <a id="flow-mgmt-deployment-tooling"></a>`FLOW-MGMT-DEPLOYMENT-TOOLING` | 管理 VM のプライベート IPv4 `/32` | `github.com`、`release-assets.githubusercontent.com`、`www.python.org`、`files.pythonhosted.org`、`download.visualstudio.microsoft.com`、`download.microsoft.com` | HTTPS 443。Git のクローンと更新、Git for Windows、PowerShell、Bicep、Python、承認済み `pyodbc` wheel、Visual C++ ランタイム、ODBC Driver 18 の取得 |
| <a id="flow-build-linux-packages"></a>`FLOW-BUILD-LINUX-PACKAGES` | 一時Linuxワーカー | Ubuntuと基盤パッケージ取得 | build Internet TCP80/443 |
| <a id="flow-build-image-dependencies"></a>`FLOW-BUILD-IMAGE-DEPENDENCIES` | 一時Linuxワーカー | GitHub、Node/npm、MCR、Docker、Debian、PyPIなどの配布先 | build Internet TCP443 |
| <a id="flow-mgmt-approved-services"></a>`FLOW-MGMT-APPROVED-SERVICES` | 管理VM | 構築公開Hostと資材に定義した保守・配布先のFQDN | 管理VM Internet TCP443 |

CA検証、OS更新、build、外部backendの通信は該当処理を使用する際に発生する。APIMの標準ロガーはAzure Monitorを使用する。本文イベントのEvent Hubs配送は中継が担う。 [Classic APIMのリージョン別サービスタグと任意機能](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference#regional-service-tags)

## 通常NSGルールへ置き換えない通信

以下は操作端末・サービス側の制御通信の要件である。構築時のAzure CLI認証は操作端末で行う。Windows管理VM内でのAzure CLI本人サインインは、承認済みの認証方式で適用される条件付きアクセスを満たすことを確認する。RDP経路と作業時間中のVMログイン権限は管理VMへの接続手順に従う。 [管理VMへの接続手順](../../operations/management-vm-access.md)

| 主体 → 宛先 | プロトコル・用途 | 構築VNet側の制御との関係 |
| --- | --- | --- |
| Windows操作端末/ブラウザ → Entra | HTTPS443、CLI/Portalの認証・同意 | 端末/企業NW側の制御。App/VM自身のMI取得とは別 |
| Windows操作端末 → ARM/Graph | HTTPS443、構築・読戻し・RBAC・Entra登録/所属の所定操作 | 管理VMのARM/Entra Allowを端末通信の許可と解釈しない |
| 復旧を担当する操作端末 → Boot DiagnosticsまたはAzure Computeの管理API | HTTPS443で診断表示、診断ファイルの取得、承認済み復旧処理 | 操作を担当する本人の認可と接続先を確認 |
| Azure診断基盤 → 構築監査Storage/Workspace | 診断設定によるログ・監査の保存 | provider送信と、VMからのBlob/保存ログ読取を区別 |
| CM/外部OAuth基盤/利用ブラウザ → 所定の認可・callback先 | HTTPS443、本人同意と接続の更新 | 正式API/CM契約に従う。自VNetを通る区間だけを対応NSG/FWへ紐付ける |

詳細な成立条件と公式根拠は[NSG規則にしない基盤通信](platform-communications.md)を参照する。これらも通信設計の対象であるが、架空のAllow名やポートを割り当てない。

| 記録 | 主体・処理 | 通信方式 | NSG/FWとの関係 |
| --- | --- | --- | --- |
| Azure提供DNS | AppGW/APIM/ACA/管理VM等のresolver | UDP/TCP53、Azure提供DNS | 通常NSG/UDRの基盤例外。Private DNS zone/link/PE zone groupと回答を確認。カスタムDNSに同じ例外はない |
| VM IMDS | 管理VMのAzure Monitor Agentや一時Linuxワーカー → IMDS | Metadata付きHTTP、proxy/redirect回避 | 通常Denyと専用AzurePlatformIMDS制御を区別。トークン取得後に接続するサービスは個別に制御 |
| ACA管理ID取得 | App/JobのSDK → 提供IDENTITY_ENDPOINT | 提供URLへの内部HTTP GET | IP/portをparamsやNSGへ固定しない。用途別MIと後続サービス認可を確認 |
| DHCP | Windows管理VM・一時Linuxワーカー ↔ Azure DHCP | client UDP68 / server UDP67 | 初回IP取得と更新にAzureの基盤例外を使用 |
| VM Agent/WireServer | Windows管理VM・一時Linuxワーカー → Azureホスト | TCP80/32526のhost channel | Azureプラットフォーム通信の扱いに従う。搭載Agentの版と拡張配備・実行を受入で確認 |
| Managed Run Command/拡張 | Azure Compute制御 → VM Agent/guest | ARM制御とAgentの処理 | ゲストの受信許可は不要。スクリプトが始める外部接続は別途制御 |
| Windows Securityログ → AMA | Windows管理VM内の監査収集 | Windows Event LogのチャネルとDCR | ログオン・ログオフの収集と保存ログの到着を確認 |
| <a id="flow-mgmt-host-time"></a>`FLOW-MGMT-HOST-TIME` | Azure Hyper-V時刻同期連携 → Windows管理VM | 非IPの仮想ホスト連携 | Windows Time Serviceの時刻同期状態と同期元をゲストで確認 |
| Managed Disk I/O | guest → 接続済みOS Disk | 仮想block device | guest Storage HTTPS通信ではない。backup/import/exportは別要件 |
| Boot Diagnostics | Azure Compute基盤 → managed診断保存先 | provider内部収集・保存 | 顧客VM NICを通るStorage接続に推測対応付けしない。閲覧取得のARM/Storageは実行主体で区別 |
| Private Link/provider処理 | PE応答とサービス内部のHA/backup/保守 | 許可接続へのstateful応答・provider内部処理 | 応答専用Outbound Allowやprovider内部の推測IP/portを追加しない |
| 診断・監査のprovider送信 | APIM/Firewall等 → 診断設定の保存先 | Azure診断基盤の処理 | Storage PEの読取接続とは別。顧客NSGを通るguest接続と一律に扱わない |
| Azure Firewall自身の基盤通信 | Firewallサービス・上流DNS・管理基盤 | managedサービスの依存通信 | AzureFirewallSubnetへ顧客NSGを追加しない。顧客通信の転送規則とAzureの内部管理通信を区別する |

## params/configとアドレスの依存

| 入力・出力 | 変わるもの | 変えないもの |
| --- | --- | --- |
| `network.subnetPrefixes`、VNet address space | 各サブネットの送受信範囲、構築UDR | ルールの存在・名前・priority・protocol・port |
| 構築VM/Firewall/AppGW/APIM/ACAの割当IP | VM/公開IP/VIPの対象。単一IPは`/32` | 企業外部IPの任意入力や公開client許可元入力を再導入しない |
| PEの構築出力 | Foundry、Vault、SQL、ACR、監査Blob PE NICの全IP | 最初のIPだけを採用したり、PEサブネット全体へのAllowへ広げたりしない |
| 構築リージョン・公開Host・Azure cloud | ACA Dev等のリージョン宛先、公開Host、公式cloud endpoint | 宛先を任意FW AllowedFqdnsで追加する入口を設けない |
| 検証済みAPI backend / 本人接続provider設定 | API定義のbackend/operation overrideと、`gateway.authentication.credentialLogin.providerNames`で選択したproviderの`identityEndpoint`から必要FQDNを生成 | Broker本体とRCGを省略しない。credential profileの空/非空をFW規則作成だけのフラグへ使わない |
| 証明書のproduction/staging選択 | 資材が用意したCA接続先の選択 | OCSP/CRLとACME発行の違い、公開TLS/入口保護を維持 |
| Firewall SKU、IDPS、Threat Intelligence等 | 検査機能・動作mode | 固定Allow集合の作成有無とは別。TLS inspectionが自動で有効になるとは扱わない |

構築設定の入力範囲は [環境別params](../../setup/04-params.md) と [標準config](../configuration/config-options.md) を参照する。

## 初回構築後の確認

基盤は固定の通信要件、構築資源のアドレス、標準DNSと保守のネットワーク経路を用意する。作業に必要な権限は担当者本人へ作業期間に合わせて付与・回収する。配備後は設定・実効経路を読み戻し、実際の業務接続と保守操作で到達性・認可を確認する。 [ネットワークの受入確認](../../testing/network-security-validation.md#実環境の受入確認)
