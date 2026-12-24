# NSGの構成と優先度

[共通確認](common.md) · [基盤設定](platform-settings.md) · [NSG設計・通信対応](../reference/architecture/network-security-design.md) · [非NSG通信](../reference/architecture/platform-communications.md)

AppGW、APIM、Private Endpoint、Windows管理VM、一時Linuxワーカー、Portal用ACA、Broker用ACA、証明書用ACA、監査中継用ACA、監査索引用ACA、通知メール送信用ACA、BastionでそれぞれNSGを使う。AzureFirewallSubnetにはNSGを関連付けない。通信の用途を名前と設計IDで記録する。
サブネットの設定キーとAzureポータル上の名前は、対応表で確認できます。 [サブネット名の対応表](../reference/configuration/parameters.md#サブネットと配置先)

- 120から: クライアント要求から発生する通信。
- 220から: この基盤の設計で追加した内部接続・保守通信。
- 320から: Azure製品の仕様上の基盤依存・管理通信。
- 同じNSG・同じ方向・同じ帯では1ずつ採番する。各帯の先頭20番号は追加用に空ける。
- 末尾のカスタム拒否は4096。Azure既定規則を再作成しない。

この分類は基本構成の設計方針であり、Azureの予約番号ではない。同期・キャッシュは内部IP宛てでも
Azure仕様上の通信として300番台へ置く。300番台の名前にはポート・プロトコルを含めない。
[NSGの評価順序](https://learn.microsoft.com/azure/virtual-network/network-security-groups-overview#security-rules)

## 正本とアドレス参照

基本構成の正本は[infra/modules/network/nsg/core-rules.json](../../infra/modules/network/nsg/core-rules.json)のversion 6で、
名称・方向・優先度・Allow/Deny・両ポート・プロトコル・アドレス参照・設計IDを定義する。本文監査の追加規則は[監査用NSGの正本](../../infra/modules/network/nsg/audit-rules.json)に定義する。
以下の表は固定集合の用途を示す。送信元ポートは全件Any。

サブネットCIDRは構築入力から、単IPは構築した資源の割当IPから、PEは構築したPE NICの全IPから
動的に設定する。単IP・PE IPは/32とし、同じサブネットの他資源へ無条件に広げない。
AppGWの公開クライアントの初期IPv4範囲は`0.0.0.0/0`固定。サービス・タグはAzureが管理する範囲であり、
そのサービスへの認証・認可を意味しない。同じタグを使う複数の用途は説明で区別する。

独立 VNet の標準構成では、BastionからWindows管理VMへのRDP受信規則を資材で配備する。既存の承認済み踏み台を使う場合は `private` を選び、その経路の送信元を `management.rdpSourceCidrs` に指定する。 [管理VMへの本人接続](management-vm-access.md)

| Bicep | 定義区間 |
| --- | --- |
| [network.bicep](../../infra/modules/network/network.bicep) | NSG、サブネット関連付け、静的基盤ルール、NSG診断 |
| [network-bindings.bicep](../../infra/modules/network/network-bindings.bicep) | AppGW／APIM／管理VM割当IP・Foundry／Document Intelligence／Key Vault全PE IP・監査のVIP／Event Hubs／Blob PE・終端拒否 |
| [portal-network.bicep](../../infra/modules/network/portal-network.bicep)と[bindings](../../infra/modules/network/portal-network-bindings.bicep) | ACA VIP・ACR全PE IP・監査用ACAの終端拒否 |
| [credential-broker-network.bicep](../../infra/modules/network/credential-broker-network.bicep) | 共有SQL全PE IP・APIMからPortal／Brokerそれぞれの内部VIPへの許可 |
| [certificate-network.bicep](../../infra/modules/certificates/certificate-network.bicep) | 証明書用ACA、公開TLS用Key Vault、証明書の状態保存BlobのPE間の許可 |
| [notification-network.bicep](../../infra/modules/network/notification-network.bicep) | 通知メール送信用ACA、ACRと送信待ちBlobのPE、送信用のFirewall規則 |

## AppGW（agw）

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-firewall-public-https-ingress` | Firewall公開IP /32 | AppGWサブネットCIDR | TCP／443 | `N-AGW-IN-01` |
| 121 | `allow-client-http-ingress` | `0.0.0.0/0` | AppGWサブネットCIDR | TCP／80 | `N-AGW-IN-02-HTTP` |
| 122 | `allow-client-https-ingress` | `0.0.0.0/0` | AppGWサブネットCIDR | TCP／443 | `N-AGW-IN-02-HTTPS` |
| 320 | `allow-gateway-manager-ingress` | `GatewayManager`タグ | Any | TCP／65200-65535 | `N-AGW-IN-04` |
| 321 | `allow-azure-load-balancer-ingress` | `AzureLoadBalancer`タグ | Any | Any／Any | `N-AGW-IN-05` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `N-AGW-IN-TERMINAL` |

### Outbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-relay-https-egress` | AppGWサブネットCIDR | 監査用ACAのVIP /32 | TCP／443 | [監査用規則の正本](../../infra/modules/network/nsg/audit-rules.json) |
| 121 | `allow-portal-https-egress` | AppGWサブネットCIDR | ACA共有VIP /32 | TCP／443 | `N-AGW-OUT-03` |
| 221 | `allow-public-tls-vault-https-egress` | AppGWサブネットCIDR | 公開TLS用Key VaultのPE全IP /32 | TCP／443 | [証明書用規則の正本](../../infra/modules/network/nsg/certificate-rules.json) |

## APIM（apim）

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-relay-https-ingress` | 監査用ACAサブネットCIDR | APIMサブネットCIDR | TCP／443 | `N-APIM-IN-AUDIT` |
| 320 | `allow-api-management-ingress` | `ApiManagement`タグ | APIMサブネットCIDR | TCP／3443 | `N-APIM-IN-03` |
| 321 | `allow-apim-ratelimits-counter-sync-ingress` | APIMサブネットCIDR | APIMサブネットCIDR | UDP／4290 | `N-APIM-IN-COUNTER` |
| 322 | `allow-apim-internal-cache-ingress` | APIMサブネットCIDR | APIMサブネットCIDR | TCP／6381-6383 | `N-APIM-IN-CACHE` |
| 323 | `allow-azure-load-balancer-ingress` | `AzureLoadBalancer`タグ | Any | TCP／6390、6391 | `N-APIM-IN-04` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `N-APIM-IN-TERMINAL` |

### Outbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-foundry-https-egress` | APIMサブネットCIDR | Foundry・Document IntelligenceのPE全IP /32 | TCP／443 | `N-APIM-OUT-01` |
| 221 | `allow-key-vault-https-egress` | APIMサブネットCIDR | APIM専用Key Vault PE全IP /32 | TCP／443 | `N-APIM-OUT-03` |
| 223 | `allow-broker-https-egress` | APIMサブネットCIDR | Broker内部VIP /32 | TCP／443 | `N-APIM-OUT-BROKER-HTTPS` |
| 320 | `allow-storage-egress` | APIMサブネットCIDR | APIM所在リージョンの`Storage`タグ | TCP／443 | `N-APIM-OUT-04` |
| 321 | `allow-sql-egress` | APIMサブネットCIDR | APIM所在リージョンの`Sql`タグ | TCP／1433 | `N-APIM-OUT-05` |
| 322 | `allow-key-vault-egress` | APIMサブネットCIDR | `AzureKeyVault`タグ | TCP／443 | `N-APIM-OUT-06` |
| 323 | `allow-monitor-egress` | APIMサブネットCIDR | `AzureMonitor`タグ | TCP／1886, 443 | `N-APIM-OUT-07` |
| 325 | `allow-entra-egress` | APIMサブネットCIDR | `AzureActiveDirectory`タグ | TCP／443 | `N-APIM-OUT-09` |
| 326 | `allow-credential-manager-egress` | APIMサブネットCIDR | `AzureConnectors`タグ | TCP／443 | `N-APIM-OUT-10` |
| 327 | `allow-internet-egress` | APIMサブネットCIDR | `Internet`タグ | TCP／80, 443 | `N-APIM-OUT-11` |
| 328 | `allow-time-sync-egress` | APIMサブネットCIDR | `Internet`タグ | UDP／123 | `N-APIM-OUT-12` |
| 329 | `allow-apim-ratelimits-counter-sync-egress` | APIMサブネットCIDR | APIMサブネットCIDR | UDP／4290 | `N-APIM-OUT-COUNTER` |
| 330 | `allow-apim-internal-cache-egress` | APIMサブネットCIDR | APIMサブネットCIDR | TCP／6381-6383 | `N-APIM-OUT-CACHE` |
| 4096 | `deny-any-egress` | Any | Any | Any／Any | `N-APIM-OUT-TERMINAL` |

### NTPとFirewallのDNS依存

APIMの[公式NTP要件](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference#internal-infrastructure-and-diagnostics)はOutbound UDP123です。NSGの`allow-time-sync-egress`はInternet宛UDP123を許可します。構築資材のFirewallは、APIM用collectionの`allow-apim-ntp`でAPIMサブネットから宛先`*`へのUDP123を許可します。送信元は構築APIMのサブネットCIDRから取得し、宛先・ポート・ルール作成は固定です。APIMの公式要件は`time.windows.com`への限定を保証していません。

VNetとFirewall上流はAzure標準DNSを使用します。FirewallのDNS Proxyを有効にするだけでは、APIMのDNS問い合わせ先はProxyへ切り替わりません。[Firewallの公式DNS仕様](https://learn.microsoft.com/en-us/azure/firewall/dns-settings#dns-proxy)では、Proxyを使わないクライアントとFirewallの名前解決結果に差が出る可能性を示しています。この差によるNTP遮断を避けるため、FirewallではNTP宛先をFQDNで限定せず、NSGのInternet宛UDP123制限と組み合わせます。

NTPの確認では、対象FirewallとAPIM送信元CIDRからのUDP123を全Actionで検索し、許可と拒否を確認します。`allow-apim-ntp`に一致するAllowは、FirewallのAPIM用UDP123規則で通信が許可されたことを示します。実際のNTP応答・時計同期は別に確認します。

## Private Endpoint（pep）

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-apim-foundry-https-ingress` | APIMサブネットCIDR | Foundry・Document IntelligenceのPE全IP /32 | TCP／443 | `B-PE-05` |
| 221 | `allow-apim-key-vault-https-ingress` | APIMサブネットCIDR | APIM専用Key Vault PE全IP /32 | TCP／443 | `B-PE-02` |
| 222 | `allow-portal-broker-key-vault-https-ingress` | Portal・BrokerサブネットCIDR | 業務用Key Vault PE全IP /32 | TCP／443 | `B-PE-03` |
| 223 | `allow-management-key-vault-https-ingress` | 管理VM private IP /32 | 業務用・APIM専用Key VaultのPE全IP /32 | TCP／443 | `B-PE-04` |
| 224 | `allow-management-foundry-https-ingress` | 管理VM private IP /32 | Foundry・Document IntelligenceのPE全IP /32 | TCP／443 | `B-PE-06` |
| 225 | `allow-management-sql-1433-ingress` | 管理VM private IP /32 | 共有SQL PE全IP /32 | TCP／1433 | `N-PE-IN-MGMT-SQL` |
| 226 | `allow-portal-broker-sql-1433-ingress` | Portal・BrokerサブネットCIDR | 共有SQL PE全IP /32 | TCP／1433 | `B-PE-07` |
| 227 | `allow-portal-broker-acr-https-ingress` | Portal・BrokerサブネットCIDR | ACR PE全IP /32 | TCP／443 | `B-PE-08` |
| 228 | `allow-build-acr-https-ingress` | buildサブネットCIDR | ACR PE全IP /32 | TCP／443 | `N-PEP-IN-BUILD-ACR` |
| 229 | `allow-management-audit-platform-blob-https-ingress` | 管理VM private IP /32 | 基盤監査Storage（`collectPlatform`）のBlob PE全IP /32 | TCP／443 | `N-PEP-IN-MGMT-AUDIT-PLATFORM-BLOB-HTTPS` |
| 230 | `allow-management-audit-foundry-blob-https-ingress` | 管理VM private IP /32 | Document IntelligenceとFoundry各用途の構成対象監査StorageのBlob PE全IP /32 | TCP／443 | `N-PEP-IN-MGMT-AUDIT-FOUNDRY-BLOB-HTTPS` |
| 231 | `allow-agw-public-tls-vault-https-ingress` | AppGWサブネットCIDR | 公開TLS用Key Vault PE全IP /32 | TCP／443 | [証明書ジョブのNSG定義](../../infra/modules/network/nsg/certificate-rules.json) |
| 232 | `allow-acme-private-https-ingress` | 証明書用ACAサブネットCIDR | 公開TLS用Key Vault、ACR、証明書状態Blobの各PE全IP /32 | TCP／443 | [証明書ジョブのNSG定義](../../infra/modules/network/nsg/certificate-rules.json) |
| 233 | `allow-build-certificate-blob-https-ingress` | buildサブネットCIDR | 証明書ジョブの結果Storage Blob PE全IP /32 | TCP／443 | [証明書ジョブのNSG定義](../../infra/modules/network/nsg/certificate-rules.json) |
| 237 | `allow-relay-event-hubs-https-ingress` | 監査用ACAサブネットCIDR | Event Hubs PE全IP /32 | TCP／443 | `N-PEP-IN-AUDIT-EVENT-HUBS` |
| 238 | `allow-index-audit-platform-blob-https-ingress` | 監査索引用ACAサブネットCIDR | 基盤監査StorageのBlob PE全IP /32 | TCP／443 | `N-PEP-IN-AUDIT-ARCHIVE` |
| 239 | `allow-relay-index-acr-https-ingress` | 監査中継・索引用ACAのサブネットCIDR | ACR PE全IP /32 | TCP／443 | `N-PEP-IN-AUDIT-ACR` |
| 240 | `allow-broker-apim-key-vault-https-ingress` | BrokerサブネットCIDR | APIM専用Key Vault PE全IP /32 | TCP／443 | [NSG規則の正本](../../infra/modules/network/nsg/core-rules.json) |
| 241 | `allow-broker-pii-https-ingress` | BrokerサブネットCIDR | Language と PII 検査記録用 Cosmos DB の PE 全IP /32 | TCP／443 | `N-PEP-BROKER-PII-HTTPS` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `B-PE-14` |

### Outbound

カスタムルールは作成しない。Azure既定規則を維持する。

## 管理VM（management）

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 210 | `allow-rdp-ingress` | `AzureBastionSubnet` のCIDR、または `management.rdpSourceCidrs` | 管理VMのプライベートIP `/32` | TCP／3389 | `N-MGMT-IN-RDP` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `B-MGMT-19` |

`allow-rdp-ingress` は選択した管理経路に合わせて作成する。新規のRDP接続は承認済みの接続元から管理VMのプライベートIPに限定する。

### Outbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 220 | `allow-key-vault-https-egress` | 管理VM private IP /32 | 業務用・APIM専用Key VaultのPE全IP /32 | TCP／443 | `B-MGMT-02` |
| 223 | `allow-foundry-https-egress` | 管理VM private IP /32 | Foundry・Document IntelligenceのPE全IP /32 | TCP／443 | `B-MGMT-21` |
| 224 | `allow-sql-1433-egress` | 管理VM private IP /32 | 共有SQL PE全IP /32 | TCP／1433 | `N-MGMT-OUT-SQL` |
| 227 | `allow-audit-platform-blob-https-egress` | 管理VM private IP /32 | 基盤監査Storage（`collectPlatform`）のBlob PE全IP /32 | TCP／443 | `N-MGMT-OUT-AUDIT-PLATFORM-BLOB-HTTPS` |
| 228 | `allow-audit-foundry-blob-https-egress` | 管理VM private IP /32 | Document IntelligenceとFoundry各用途の構成対象監査StorageのBlob PE全IP /32 | TCP／443 | `N-MGMT-OUT-AUDIT-FOUNDRY-BLOB-HTTPS` |
| 320 | `allow-azure-resource-manager-egress` | 管理VMサブネットCIDR | `AzureResourceManager`タグ | TCP／443 | `B-MGMT-06` |
| 321 | `allow-entra-egress` | 管理VMサブネットCIDR | `AzureActiveDirectory`タグ | TCP／443 | `B-MGMT-07` |
| 322 | `allow-monitor-egress` | 管理VMサブネットCIDR | `AzureMonitor`タグ | TCP／443 | `B-MGMT-08` |
| 323 | `allow-kms-egress` | 管理VMサブネットCIDR | `AzureCloud`タグ | TCP／1688 | `N-MGMT-OUT-KMS` |
| 324 | `allow-internet-egress` | 管理VMサブネットCIDR | `Internet`タグ | TCP／80, 443 | `B-MGMT-10` |
| 4096 | `deny-any-egress` | Any | Any | Any／Any | `B-MGMT-20` |

管理VMの監査Blobは対象のPrivate Endpointへ直接接続する。OS更新、Azure CLIのMSI、WindowsのEntra参加、ライセンス認証は用途別にFirewallで制御する。管理VMの時刻はAzureホストから同期し、Windows Time Serviceの同期元はゲストで確認する。 [Firewall Policy設計](../reference/architecture/firewall-policy-design.md) · [Azure Windows VMの時刻同期](https://learn.microsoft.com/en-us/azure/virtual-machines/windows/time-sync)

### ACA Dev API向けFirewall許可

App・Jobの期限付きライブ保守では、管理VMのNSGでInternet宛TCP443を許可し、Firewallの `rcg-egress`（400）／`allow-management-egress`（210）にある `allow-management-aca-dev-https` を使います。日常の保存ログ照会は `AzureMonitor` の経路を使います。 [管理VMの保守操作](management-client.md)
送信元は構築した管理サブネットのCIDR、宛先はACAと同じ構築リージョンから生成する
単一の`<region>.azurecontainerapps.dev`、プロトコルはHTTPS443です。初期常設とし、
作成フラグや追加FQDNの公開入力は設けません。TLS inspectionは無効です。

この宛先はリージョン共用のDev gatewayです。Firewallは資源パスやテナントを限定しないため、
構築したApp・Jobへの操作は、担当者本人へ作業時に付与したAzure RBACと保守クライアントの対象一覧で制限します。
[公式CLI](https://github.com/Azure/azure-cli/blob/51552fd56854d33f646a031bbbf024cf1fbc4d42/src/azure-cli/azure/cli/command_modules/containerapp/custom.py)が扱う
metadata返却先・replicaの`logStreamEndpoint`を照合し、TLS、ライブログ本文、execを個別に検証します。
規則の作成・読戻しだけで、各保守操作の成功とは判定しません。

## Azure Bastion（bastion）

`AzureBastionSubnet` の専用 NSG は [Bastion 用の規則定義](../../infra/modules/network/nsg/bastion-rules.json)で、方向ごとに優先度 `100`～`130` の許可と `4096` の拒否を設定します。サブネットにはルートテーブルを関連付けません。

| 方向 | 送信元 | 宛先 | プロトコル／宛先ポート |
| --- | --- | --- | --- |
| 受信 | Azure ポータルを開くブラウザーに承認した公開 IPv4 CIDR | Any | TCP／443 |
| 受信 | `GatewayManager`、`AzureLoadBalancer` | Any | TCP／443 |
| 双方向 | `VirtualNetwork` | `VirtualNetwork` | Any／8080、5701 |
| 送信 | Any | `VirtualNetwork` | TCP／22、3389 |
| 送信 | Any | `AzureCloud` | TCP／443 |
| 送信 | Any | `Internet` | TCP／80 |

Bastion側はAzureがサブネットへの関連付け時に検査する `VirtualNetwork` 宛TCP 22／3389を許可します。管理VM側は `AzureBastionSubnet` から対象VMのプライベートIP `/32` 宛TCP 3389だけを許可し、優先度4096の拒否を適用します。本人のEntraログイン権限は作業時間に限定します。 [Azure BastionのNSG要件](https://learn.microsoft.com/azure/bastion/bastion-nsg) · [管理VMへの接続手順](management-vm-access.md)

## Portal用ACA（portal）

Portalの業務HTTPSはAppGWとFirewallを通します。管理VMからも、許可された接続元としてPortalの公開FQDNでヘルスを確認します。管理VMから内部VIPへのTCP443・31443は両側のNSGで拒否します。 [Portalの保守確認](management-client.md#portal-の公開経路とバックエンドを確認する)

ACA→SQL PEのTCP1433とACA→Key Vault PEのHTTPS443は、
初期構成ではVNet内の直接経路を使います。ACA／APIMの既定の`0.0.0.0/0`経路より、
VNet・Private Endpointへの具体的な経路が優先されるため、Firewall規則には登録しません。
通信の許可は送信元と宛先のNSGに記録します。Firewallには現在の経路で通過する通信だけを登録し、
将来の経路変更用の許可は含めません。

Portal用のACA環境は、必要な受信と送信を明示して両方向の残りを拒否します。
同じPortalサブネット内の基盤通信は両方向で許可し、他サブネットとの接続は個別の規則で許可します。
[ACA基盤のNSG要件](https://learn.microsoft.com/en-us/azure/container-apps/firewall-integration#nsg-allow-rules)

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-firewall-https-ingress` | FirewallサブネットCIDR | PortalサブネットCIDR | TCP／443, 31443 | `B-ACA-03` |
| 320 | `allow-azure-load-balancer-ingress` | `AzureLoadBalancer`タグ | PortalサブネットCIDR | TCP／30000-32767 | `B-ACA-05` |
| 321 | `allow-aca-internal-ingress` | PortalサブネットCIDR | PortalサブネットCIDR | Any／Any | `B-ACA-INTERNAL-IN` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `N-ACA-IN-TERMINAL` |

### Outbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-agw-https-egress` | PortalサブネットCIDR | AppGW公開IP /32 | TCP／443 | `B-ACA-11` |
| 220 | `allow-key-vault-https-egress` | PortalサブネットCIDR | 業務用Key Vault PE全IP /32 | TCP／443 | `B-ACA-06` |
| 221 | `allow-sql-1433-egress` | PortalサブネットCIDR | 共有SQL PE全IP /32 | TCP／1433 | `B-ACA-07` |
| 222 | `allow-acr-https-egress` | PortalサブネットCIDR | ACR PE全IP /32 | TCP／443 | `B-ACA-08` |
| 320 | `allow-aca-internal-egress` | PortalサブネットCIDR | PortalサブネットCIDR | Any／Any | `B-ACA-02` |
| 321 | `allow-entra-egress` | PortalサブネットCIDR | `AzureActiveDirectory`タグ | TCP／443 | `B-ACA-12` |
| 322 | `allow-monitor-egress` | PortalサブネットCIDR | `AzureMonitor`タグ | TCP／443 | `B-ACA-14` |
| 323 | `allow-mcr-egress` | PortalサブネットCIDR | `MicrosoftContainerRegistry`タグ | TCP／443 | `B-ACA-15` |
| 324 | `allow-afd-first-party-egress` | PortalサブネットCIDR | `AzureFrontDoor.FirstParty`タグ | TCP／443 | `B-ACA-16` |
| 325 | `allow-firewall-routed-public-https-egress` | PortalサブネットCIDR | `Internet`タグ | TCP／443 | `B-ACA-21` |
| 4096 | `deny-any-egress` | Any | Any | Any／Any | `N-ACA-OUT-TERMINAL` |

## Broker専用ACA（`broker`）

Brokerの業務入口をAPIMのサブネットに限定する。専用環境の基盤通信と必要な送信を許可し、受信・送信とも末尾で拒否する。

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 220 | `allow-apim-https-ingress` | APIMサブネットCIDR | BrokerサブネットCIDR | TCP／443, 31443 | `N-BROKER-APIM-HTTPS-INGRESS` |
| 320 | `allow-azure-load-balancer-ingress` | `AzureLoadBalancer`タグ | BrokerサブネットCIDR | TCP／30000-32767 | `N-BROKER-AZURE-LOAD-BALANCER-INGRESS` |
| 321 | `allow-broker-internal-ingress` | BrokerサブネットCIDR | BrokerサブネットCIDR | Any／Any | `N-BROKER-ACA-INTERNAL-INGRESS` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `N-BROKER-DENY-ANY-INGRESS` |

### Outbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 220 | `allow-key-vault-https-egress` | BrokerサブネットCIDR | 業務用Key Vault PE全IP /32 | TCP／443 | `N-BROKER-KEY-VAULT-HTTPS-EGRESS` |
| 225 | `allow-apim-key-vault-https-egress` | BrokerサブネットCIDR | APIM専用Key Vault PE全IP /32 | TCP／443 | [NSG規則の正本](../../infra/modules/network/nsg/core-rules.json) |
| 226 | `allow-pii-https-egress` | BrokerサブネットCIDR | Language と PII 検査記録用 Cosmos DB の PE 全IP /32 | TCP／443 | `N-BROKER-PII-HTTPS` |
| 221 | `allow-sql-1433-egress` | BrokerサブネットCIDR | 共有SQL PE全IP /32 | TCP／1433 | `N-BROKER-SQL-1433-EGRESS` |
| 222 | `allow-acr-https-egress` | BrokerサブネットCIDR | ACR PE全IP /32 | TCP／443 | `N-BROKER-ACR-HTTPS-EGRESS` |
| 223 | `allow-arm-https-egress` | BrokerサブネットCIDR | `AzureResourceManager`タグ | TCP／443 | `N-BROKER-ARM-HTTPS-EGRESS` |
| 320 | `allow-broker-internal-egress` | BrokerサブネットCIDR | BrokerサブネットCIDR | Any／Any | `N-BROKER-ACA-INTERNAL-EGRESS` |
| 321 | `allow-entra-egress` | BrokerサブネットCIDR | `AzureActiveDirectory`タグ | TCP／443 | `N-BROKER-ENTRA-EGRESS` |
| 322 | `allow-monitor-egress` | BrokerサブネットCIDR | `AzureMonitor`タグ | TCP／443 | `N-BROKER-MONITOR-EGRESS` |
| 323 | `allow-mcr-egress` | BrokerサブネットCIDR | `MicrosoftContainerRegistry`タグ | TCP／443 | `N-BROKER-MCR-EGRESS` |
| 324 | `allow-afd-first-party-egress` | BrokerサブネットCIDR | `AzureFrontDoor.FirstParty`タグ | TCP／443 | `N-BROKER-AFD-FIRST-PARTY-EGRESS` |
| 4096 | `deny-any-egress` | Any | Any | Any／Any | `N-BROKER-DENY-ANY-EGRESS` |

## 監査索引用ACA（`index`）

索引Jobは専用の委任サブネット `AuditIndexSubnet` を使います。送信を監査BlobとACRのPrivate Endpoint、ACAの基盤通信に絞ります。APIM内部VIP、中継、Event Hubsへの通信は終端拒否の対象です。 [中継・索引・対向Private Endpointの規則](../../infra/modules/network/nsg/audit-rules.json)

## 本文監査中継用ACA（`relay`）

`AuditRelaySubnet` の受信はFirewallで検査したAPI通信とACAの基盤通信を許可する。中継からAPIMへの送信と、監査データ送信・索引作成に使うPrivate Endpointへの送信を許可する。公開HTTPS送信はUDRでFirewallへ転送し、そこで宛先を制御する。 [監査経路](../reference/audit/gateway-payload-audit-design.md#通信経路)

### Inbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-firewall-https-ingress` | FirewallサブネットCIDR | 監査用ACAサブネットCIDR | TCP／443, 31443 | `N-AUDIT-IN-FIREWALL` |
| 320 | `allow-azure-load-balancer-ingress` | `AzureLoadBalancer`タグ | 監査用ACAサブネットCIDR | TCP／30000-32767 | `N-AUDIT-IN-LOAD-BALANCER` |
| 330 | `allow-aca-internal-ingress` | 監査用ACAサブネットCIDR | 監査用ACAサブネットCIDR | Any／Any | `N-AUDIT-IN-ACA-INTERNAL` |
| 4096 | `deny-any-ingress` | Any | Any | Any／Any | `N-AUDIT-IN-TERMINAL` |

### Outbound

| 優先度 | 規則名 | 送信元 | 宛先 | プロトコル／宛先ポート | 設計ID |
| --- | --- | --- | --- | --- | --- |
| 120 | `allow-apim-https-egress` | 監査用ACAサブネットCIDR | APIM内部VIP /32 | TCP／443 | `N-AUDIT-OUT-APIM` |
| 121 | `allow-event-hubs-https-egress` | 監査用ACAサブネットCIDR | Event Hubs PE全IP /32 | TCP／443 | `N-AUDIT-OUT-EVENT-HUBS` |
| 123 | `allow-acr-https-egress` | 監査用ACAサブネットCIDR | ACR PE全IP /32 | TCP／443 | `N-AUDIT-OUT-ACR` |
| 320 | `allow-entra-egress` | 監査用ACAサブネットCIDR | `AzureActiveDirectory`タグ | TCP／443 | `N-AUDIT-OUT-ENTRA` |
| 321 | `allow-monitor-egress` | 監査用ACAサブネットCIDR | `AzureMonitor`タグ | TCP／443 | `N-AUDIT-OUT-MONITOR` |
| 322 | `allow-mcr-egress` | 監査用ACAサブネットCIDR | `MicrosoftContainerRegistry`タグ | TCP／443 | `N-AUDIT-OUT-MCR` |
| 323 | `allow-afd-first-party-egress` | 監査用ACAサブネットCIDR | `AzureFrontDoor.FirstParty`タグ | TCP／443 | `N-AUDIT-OUT-AFD` |
| 330 | `allow-aca-internal-egress` | 監査用ACAサブネットCIDR | 監査用ACAサブネットCIDR | Any／Any | `N-AUDIT-OUT-ACA-INTERNAL` |
| 340 | `allow-firewall-routed-public-https-egress` | 監査用ACAサブネットCIDR | `Internet`タグ | TCP／443 | `N-AUDIT-OUT-HTTPS` |
| 4096 | `deny-any-egress` | Any | Any | Any／Any | `N-AUDIT-OUT-TERMINAL` |

<a id="notification-sender-nsg"></a>

## 通知メール送信用ACA（`mail`）

`monitoring.notificationSettings` がある場合は、[第05章](../setup/05-build-infra.md#notification-foundation)で `network.subnetPrefixes.mail` に明示した `/27` の `NotificationSenderSubnet` に `nsg-<stem>-mail` と `rt-<stem>-mail` を関連付ける。[8-3](../setup/08-notification-delivery.md#notification-probe)でリンク済みの専用ACSへのFirewall許可を追加する。試験資源の回収後も通常の送信経路を維持する。

| 方向 | 優先度 | 規則 | 接続先と用途 |
| --- | --- | --- | --- |
| 受信 | 320、321 | `allow-aca-health-ingress`、`allow-aca-internal-ingress` | Azure Load Balancerの正常性プローブとサブネット内の基盤通信 |
| 送信 | 220 | `allow-private-https-egress` | ACRのレジストリとデータ、送信待ちBlobの各PEへのTCP 443。対向PEの受信は優先度242の `allow-mail-private-https-ingress` |
| 送信 | 320、321、322 | `allow-aca-internal-egress`、`allow-entra-egress`、`allow-monitor-egress` | サブネット内の基盤通信、Entra IDとAzure MonitorへのTCP 443 |
| 送信 | 326 | `allow-firewall-routed-https-egress` | Internet宛TCP 443をFirewallへ転送。ACA基盤の依存先と専用ACSのホスト名をFirewallで制限 |
| 受信・送信 | 4096 | `deny-any-ingress`、`deny-any-egress` | それ以外の新規接続を拒否 |

[通知用NSGの正本](../../infra/modules/network/nsg/mail-rules.json) · [実行環境のFirewall規則](../reference/architecture/firewall-policy-design.md#rcg-notification-mail) · [専用ACSへのFirewall規則](../reference/architecture/firewall-policy-design.md#rcg-notification-acs)

## 一時Linuxワーカー（`build`）

| 方向 | 優先度 | 規則 | 宛先 | プロトコル／宛先ポート |
| --- | --- | --- | --- | --- |
| 受信 | 4096 | `deny-any-ingress` | Any | Any／Any |
| 送信 | 220 | `allow-acr-https-egress` | ACR registry・dataのPE全IP | TCP／443 |
| 送信 | 229 | `allow-certificate-blob-https-egress` | 証明書結果Blob PE全IP | TCP／443 |
| 送信 | 320 | `allow-internet-egress` | `Internet`タグ | TCP／80、443 |
| 送信 | 4096 | `deny-any-egress` | Any | Any／Any |

送信元は `BuildWorkerSubnet`。公開宛先は専用UDRでFirewallへ送り、許可したLinuxパッケージとビルド依存先に限定する。既定の送信アクセスとBGP伝搬を無効にする。 [ビルド用NSG定義](../../infra/modules/network/nsg/build-rules.json) · [Firewallのビルド規則](../reference/architecture/firewall-policy-design.md#rcg-egress--allow-build-egress)

## NSGの診断

各NSGの `NetworkSecurityGroupEvent` と `NetworkSecurityGroupRuleCounter` を、この環境の Log Analytics へ送る。Firewall CA ワーカー用 NSG は Log Analytics だけに送り、その他の NSG は監査 Storage にも送る。APIMは各APIのバックエンドに対応するFoundry・Document IntelligenceのPrivate Endpointへ接続する。管理VMから監査Storageを調査するときは対象のPrivate EndpointとBlobの閲覧権限を使う。 [監査ログの設計](../reference/audit/audit-log-design.md)

## 既定規則と末尾拒否の扱い

全NSGでAzure既定のInbound 65000/65001/65500、Outbound 65000/65001/65500を維持する。
NSGはstatefulなので、受信で許可した接続の応答のための逆方向Allowは作成しない。
[既定規則と接続状態](https://learn.microsoft.com/azure/virtual-network/network-security-groups-overview)

AppGWのAzureLoadBalancer受信は、送信元タグ以外をAnyとする。APIMのAzureLoadBalancer受信は、基盤の正常性プローブ用のTCP 6390と、個別マシンの正常性監視用のTCP 6391に限定する。 [Classic APIMの必要なポート](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference#required-ports)
全NSGの受信末尾にDenyを置く。
APIM、管理VM、一時Linuxワーカー、Portal・Broker・証明書・本文監査・通知メール送信の各ACAの送信末尾にもDenyを置く。AppGWとPEの送信末尾には置かない。

標準AppGW v2はInternet向け送信包括許可を必要とするため、既定Outbound許可を維持する。
AppGWの3件の明示送信Allowは通信設計の記録でもあり、これらだけで送信範囲を限定したとは解釈しない。
Network Isolationの例外をSKU名だけで適用しない。
[AppGW NSG要件](https://learn.microsoft.com/azure/application-gateway/configuration-infrastructure#network-security-groups)・
[Network Isolation](https://learn.microsoft.com/azure/application-gateway/application-gateway-private-deployment)

ACAの公開HTTPSは、NSGの`Internet`タグ宛TCP443とFirewallの宛先制御を組み合わせる。
基盤パッケージ配布のCDNを個別サービスタグで網羅できないため、固定の`0.0.0.0/0` UDRで構築Firewallへ転送し、
Firewallの許可条件に一致しない通信はそこで拒否する。ACAサブネットの既定送信アクセスとルート表のBGP伝搬は無効にする。
基盤とNSG限定配備は、既存の関連付けと経路を検査し、Firewallを迂回できる設定を検出した場合は停止する。
ACRのログイン・専用データエンドポイントにはPrivate Endpointの全IP、共有SQLにはProxy接続のTCP1433を使う。
[ACAのFirewall要件](https://learn.microsoft.com/en-us/azure/container-apps/use-azure-firewall) · [ACRのデータエンドポイント](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-firewall-rules#allow-access-to-rest-and-data-endpoints)

PEはサービス側から新規接続を開始しない。PEサブネットのNSGポリシーは
`NetworkSecurityGroupEnabled`とし、受信Allowと末尾Denyで制御する。同サブネットへ別NICを置く場合は
そのNICの送信を別途設計する。
[PEポリシー](https://learn.microsoft.com/azure/private-link/disable-private-endpoint-network-policy)

標準DNSはVNet DHCP・Firewall上流を空配列へ固定する。Azure提供DNS、VM IMDS、Agent host channel、
DHCP、host time等を通常NSGのAllowへ置き換えない。[非NSG通信と運用条件](../reference/architecture/platform-communications.md)を参照する。

## 構築後に公開入口を絞る

初回構築とGateway・Portalの個別配備が完了したら、公開入口を制限する環境ではAzureポータルでApp GatewayサブネットのNSGを開く。受信規則 `allow-client-http-ingress` と `allow-client-https-ingress` の送信元を、環境で許可するIPv4 CIDRに変更する。許可範囲には利用者、配備runner、公開ヘルスを確認する端末の送信元を含める。プロキシやNATを経由する場合は、App Gatewayから見える外向きIPv4アドレスを使う。

基盤Firewallの公開IPからのHTTPS、`GatewayManager` と `AzureLoadBalancer` の許可を維持する。変更後は許可範囲内外からHTTPとHTTPSの応答を確認し、許可範囲内でPortalのサインインとGatewayのAPI応答を確認する。 [初回構築の受入](../setup/17-verify-deployment.md#gatewayとportalの実接続)

制限後に `azd up` または `azd provision` で共用基盤を再配備すると、現行の固定規則との差を検出して基盤配備前に停止する。再配備が必要な場合は、手動変更の扱いを運用担当者が確認する。

## 新規構築と構築の再開

新規構築は同じ固定Bicepと[正式構築手順](../setup/05-build-infra.md)を使う。
同じNSGの子ルールへの書込は、`batchSize(1)`と`dependsOn`で直列化する。
モジュールは`network → networkBindings → portalNetwork → portal → portalNetworkBindings → credentialNetwork`の
順で実行し、各モジュール内でも同じNSGを更新する子ルールに依存関係を置く。
ACAの末尾Denyは、共有SQL向けNSG許可と所有Firewall規則が完了した後に設定する。
既存NSGの親は再PUTせず、タグは専用Tags API、ルールは子リソースで更新する。
この順序と固定ルールの全条件をコンパイル済み資材で確認し、新規構築と再適用で同じ定義を使う。

構築を再開する場合、`azd up`の基盤配備前に、作成済みNSGの規則名と条件を現行の定義と照合する。各規則の照合に必要な割当IPとPrivate Endpointだけを読み取るため、後続資源の未作成は許容する。現行定義にない規則や、優先度・ポート・アドレスが異なる規則を検知した場合は、規則に変更を加えず停止する。基盤配備後は、全規則・関連付け・実IPを読み戻して一致を確認する。
